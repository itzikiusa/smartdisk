#include "TransportInternal.h"
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

// Allow a maximum-size record in 4 KiB fragments, including its RPC header.
// Count even empty fragments so the worker can always reject an endless chain.
enum { CLIENTS = 12, MAX_FRAGMENTS = (SD_MAX_RPC + 4095) / 4096 };

typedef struct {
    uint8_t input[SD_MAX_RPC], output[4 + SD_MAX_RPC];
    uint32_t marker;
    size_t marker_bytes, received, fragment_end, sent, response;
    unsigned fragments;
    bool last, verified;
    uint64_t joined, active;
} Client;

static int configure(int fd, bool nonblocking) {
    int one = 1;
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) == -1 ||
        setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof one) != 0) return -1;
    return nonblocking ? fcntl(fd, F_SETFL, O_NONBLOCK) : 0;
}

static bool retryable(void) {
    return errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK;
}

static bool transmit(int fd, Client *c) {
    ssize_t n = send(fd, c->output + c->sent, c->response - c->sent, 0);
    if (n < 0) return retryable();
    if (!n) return false;
    c->sent += (size_t)n;
    if (c->sent == c->response) c->sent = c->response = 0;
    return true;
}

// At most one in-flight record per connection. Never block the callback worker
// on an incomplete fragment or a client that has stopped consuming replies.
static bool receive_record(SDTransport *s, int fd, Client *c) {
    if (c->marker_bytes < 4) {
        ssize_t n = recv(fd, (uint8_t *)&c->marker + c->marker_bytes, 4 - c->marker_bytes, 0);
        if (n < 0) return retryable();
        if (!n) return false;
        c->marker_bytes += (size_t)n;
        if (c->marker_bytes != 4) return true;
        uint32_t marker = ntohl(c->marker);
        c->last = (marker >> 31) != 0;
        size_t bytes = marker & UINT32_C(0x7fffffff);
        if (++c->fragments > MAX_FRAGMENTS || bytes > SD_MAX_RPC - c->received) return false;
        c->fragment_end = c->received + bytes;
    }
    if (c->received < c->fragment_end) {
        ssize_t n = recv(fd, c->input + c->received, c->fragment_end - c->received, 0);
        if (n < 0) return retryable();
        if (!n) return false;
        c->received += (size_t)n;
        if (c->received < c->fragment_end) return true;
    }
    c->marker_bytes = 0;
    if (!c->last) return true;
    size_t length = sd_rpc(s, c->input, c->received, c->output + 4, &c->verified);
    if (!length) return false;
    c->received = c->fragments = 0;
    uint32_t marker = htonl(UINT32_C(0x80000000) | (uint32_t)length);
    memcpy(c->output, &marker, 4);
    c->response = length + 4;
    return transmit(fd, c);
}

static void drop_client(struct pollfd *fds, Client **clients, int i) {
    if (!clients[i]) return;
    close(fds[i].fd);
    fds[i].fd = -1;
    free(clients[i]);
    clients[i] = NULL;
}

// Local processes that merely connect or send RPC NULL probes cannot occupy
// every slot indefinitely. Prefer clients that demonstrated a real file handle.
static int client_slot(Client *const *clients) {
    int oldest = -1;
    for (int i = 0; i < CLIENTS; ++i) {
        if (!clients[i]) return i;
        if (clients[i]->verified) continue;
        if (oldest < 0 || clients[i]->joined < clients[oldest]->joined) oldest = i;
    }
    return oldest;
}

static int accept_client(SDTransport *s, struct pollfd *fds, Client **clients) {
    struct sockaddr_in peer = {0};
    socklen_t len = sizeof peer;
    int fd = accept(s->listener, (struct sockaddr *)&peer, &len);
    if (fd == -1) return retryable() || errno == ECONNABORTED ? 0 : errno;
    int i = client_slot(clients);
    if (i < 0 || peer.sin_family != AF_INET || peer.sin_addr.s_addr != htonl(INADDR_LOOPBACK) ||
        configure(fd, true) == -1) {
        close(fd);
        return 0;
    }
    int one = 1, capacity = 512 * 1024;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
    setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &capacity, sizeof capacity);
    setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &capacity, sizeof capacity);
    drop_client(fds, clients, i);
    clients[i] = calloc(1, sizeof(Client));
    if (!clients[i]) { close(fd); return ENOMEM; }
    clients[i]->active = clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW);
    clients[i]->joined = clients[i]->active;
    fds[i] = (struct pollfd){ .fd = fd, .events = POLLIN };
    return 0;
}

static void *run(void *arg) {
    SDTransport *s = arg;
    pthread_setname_np("SmartDisk image transport");
    struct pollfd fds[CLIENTS + 2] = {0};
    Client *clients[CLIENTS] = {0};
    for (int i = 0; i < CLIENTS; ++i) fds[i].fd = -1;
    fds[CLIENTS] = (struct pollfd){ .fd = s->listener, .events = POLLIN };
    fds[CLIENTS + 1] = (struct pollfd){ .fd = s->wake[1], .events = POLLIN };
    long retry_ms = 1;
    bool listener_failed = false;
    uint64_t retry_accept = 0;
    while (!atomic_load(&s->stopping)) {
        if (retry_accept && clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW) >= retry_accept) {
            fds[CLIENTS].fd = s->listener;
            retry_accept = 0;
        }
        int ready = poll(fds, CLIENTS + 2, retry_accept ? 50 : 30000);
        if (ready < 0) {
            if (errno == EINTR) continue;
            // Resource pressure can temporarily prevent poll from allocating
            // state. Retain the live clients and keep checking the stop flag.
            if (retry_ms == 64 || (errno != EAGAIN && errno != ENOMEM && errno != ENOBUFS)) {
                atomic_store(&s->healthy, false);
            }
            struct timespec backoff = { .tv_nsec = retry_ms * 1000000 };
            nanosleep(&backoff, NULL);
            if (retry_ms < 64) retry_ms *= 2;
            continue;
        }
        retry_ms = 1;
        if (fds[CLIENTS + 1].revents) break;
        if (fds[CLIENTS].revents & (POLLHUP | POLLNVAL)) {
            // Keep already authenticated clients running even if the listener fails.
            fds[CLIENTS].fd = -1;
            listener_failed = true;
        }
        atomic_store(&s->healthy, !listener_failed);
        uint64_t now = clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW);
        for (int i = 0; i < CLIENTS; ++i) {
            Client *client = clients[i];
            if (!client) continue;
            struct pollfd *f = &fds[i];
            bool alive = !(f->revents & (POLLHUP | POLLERR | POLLNVAL)) &&
                         (client->verified || now - client->joined < 30 * UINT64_C(1000000000));
            if (alive && (f->events & f->revents)) {
                client->active = now;
                alive = client->response ? transmit(f->fd, client) : receive_record(s, f->fd, client);
                f->events = client->response ? POLLOUT : POLLIN;
            } else if ((!client->verified || client->marker_bytes || client->fragments || client->response) &&
                       now - client->active > 30 * UINT64_C(1000000000)) {
                alive = false;
            }
            if (!alive) drop_client(fds, clients, i);
        }
        if (!listener_failed && (fds[CLIENTS].revents & (POLLIN | POLLERR))) {
            if (accept_client(s, fds, clients) || (fds[CLIENTS].revents & POLLERR)) {
                // Throttle new accepts under descriptor or buffer pressure
                // without making existing disk reads wait for the retry.
                fds[CLIENTS].fd = -1;
                retry_accept = clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW) + 50000000;
            }
        }
    }
    atomic_store(&s->healthy, false);
    for (int i = 0; i < CLIENTS; ++i) drop_client(fds, clients, i);
    return NULL;
}

static void release(SDTransport *s) {
    if (s->listener >= 0) close(s->listener);
    if (s->wake[0] >= 0) close(s->wake[0]);
    if (s->wake[1] >= 0) close(s->wake[1]);
    free(s);
}

int sd_transport_healthy(const SDTransport *s) {
    return s && atomic_load(&s->healthy);
}

uint16_t sd_transport_port(const SDTransport *s) { return s ? s->port : 0; }

SDTransport *sd_transport_start(uint64_t size, void *context, SDRead read, SDWrite write, SDSync sync) {
    if (!size || size > INT64_MAX || !read || !write || !sync) { errno = EINVAL; return NULL; }
    SDTransport *s = calloc(1, sizeof *s);
    if (!s) return NULL;
    s->size = size;
    s->uid = geteuid();
    s->gid = getegid();
    s->read = read;
    s->write = write;
    s->sync = sync;
    s->context = context;
    s->wake[0] = s->wake[1] = -1;
    atomic_init(&s->accepting_mount, false);
    atomic_init(&s->issued_handle, false);
    atomic_init(&s->serving_image, false);
    atomic_init(&s->healthy, true);
    atomic_init(&s->stopping, false);
    arc4random_buf(s->root, SD_HANDLE);
    arc4random_buf(s->file, SD_HANDLE);
    arc4random_buf(s->verifier, sizeof s->verifier);
    uint8_t token[SD_SECRET];
    arc4random_buf(token, sizeof token);
    s->export_path[0] = '/';
    for (size_t i = 0; i < sizeof token; ++i)
        snprintf(s->export_path + 1 + 2 * i, 3, "%02x", token[i]);
    clock_gettime(CLOCK_REALTIME, &s->created);
    s->changed = s->modified = s->created;
    s->listener = socket(AF_INET, SOCK_STREAM, 0);
    struct sockaddr_in addr = {
        .sin_len = sizeof addr, .sin_family = AF_INET, .sin_addr.s_addr = htonl(INADDR_LOOPBACK)
    };
    socklen_t len = sizeof addr;
    if (s->listener < 0 || configure(s->listener, true) ||
        bind(s->listener, (struct sockaddr *)&addr, sizeof addr) || listen(s->listener, CLIENTS) ||
        getsockname(s->listener, (struct sockaddr *)&addr, &len) ||
        socketpair(AF_UNIX, SOCK_STREAM, 0, s->wake) ||
        configure(s->wake[0], false) || configure(s->wake[1], false)) {
        int err = errno;
        release(s);
        errno = err;
        return NULL;
    }
    s->port = ntohs(addr.sin_port);
    int err = pthread_create(&s->worker, NULL, run, s);
    if (err) { release(s); errno = err; return NULL; }
    return s;
}

int sd_transport_stop(SDTransport *s) {
    if (!s) return EINVAL;
    if (s->mounted) return EBUSY;
    atomic_store(&s->stopping, true);
    shutdown(s->wake[0], SHUT_RDWR);
    int code = pthread_join(s->worker, NULL);
    if (!code) release(s);
    return code;
}
