// Exercise full payloads against an in-memory image. The TCP checks use only
// the test's loopback listener, without mounting or invoking any OS helper.
#include "TransportInternal.h"
#include <arpa/inet.h>
#include <assert.h>
#include <errno.h>
#include <netinet/tcp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <unistd.h>

// Keep the real worker, parser and sockets. Bound individual server transfers
// so short markers, short payloads and write backpressure happen on every run.
static unsigned paused, partial;

static ssize_t short_recv(int fd, void *dst, size_t n, int flags) {
    if (n <= 4 && n > 1) n = 1;
    if (n > 8192) n = 8192;
    return recv(fd, dst, n, flags);
}

static ssize_t short_send(int fd, const void *src, size_t n, int flags) {
    if (n > 8192 && !paused) {
        ++paused;
        errno = EAGAIN;
        return -1;
    }
    if (n > 8192) {
        ++partial;
        n = 8192;
    }
    return send(fd, src, n, flags);
}

#define recv short_recv
#define send short_send
#include "../../Sources/LocalTransport/Server.c"
#undef recv
#undef send

enum { READ = 6, WRITE = 7, FSINFO = 19, COMMIT = 21, K256 = 256 * 1024 };

typedef struct {
    uint8_t request[SD_MAX_RPC], reply[SD_MAX_RPC];
    size_t length;
    uint8_t disk[SD_PAYLOAD + 4096];
    unsigned reads, writes, syncs, task_calls;
    bool skip_task;
    int write_error, sync_error;
} Fixture;

static int load(void *context, uint64_t off, void *dst, size_t n) {
    Fixture *f = context;
    assert(off <= sizeof f->disk && n <= sizeof f->disk - off);
    ++f->reads;
    memcpy(dst, f->disk + off, n);
    return 0;
}

static int store(void *context, uint64_t off, const void *src, size_t n,
                 void (*task)(void *), void *argument) {
    Fixture *f = context;
    assert(off <= sizeof f->disk && n <= sizeof f->disk - off);
    ++f->writes;
    if (f->write_error) return f->write_error;
    if (task) {
        ++f->task_calls;
        if (!f->skip_task) task(argument);
    }
    memcpy(f->disk + off, src, n);
    return 0;
}

static int flush(void *context) {
    Fixture *f = context;
    ++f->syncs;
    return f->sync_error;
}

static void put32(Fixture *f, uint32_t value) {
    assert(f->length + 4 <= sizeof f->request);
    value = htonl(value);
    memcpy(f->request + f->length, &value, 4);
    f->length += 4;
}

static uint32_t word(const Fixture *f, size_t i) {
    uint32_t value;
    memcpy(&value, f->reply + 4 * i, 4);
    return ntohl(value);
}

static void request(Fixture *f, const SDTransport *s, uint32_t xid, uint32_t method,
                    uint32_t offset, uint32_t count) {
    const uint32_t head[] = {xid, 0, 2, 100003, 3, method, 1, 20, 0, 0, s->uid, s->gid, 0, 0, 0, SD_HANDLE};
    f->length = 0;
    for (size_t i = 0; i < sizeof head / sizeof head[0]; ++i) put32(f, head[i]);
    memcpy(f->request + f->length, s->file, SD_HANDLE);
    f->length += SD_HANDLE;
    if (method != FSINFO) {
        put32(f, 0);
        put32(f, offset);
        put32(f, count);
    }
}

static const uint8_t *write_request(Fixture *f, const SDTransport *s, uint32_t xid,
                                    uint32_t n, uint32_t stable, uint8_t tail) {
    request(f, s, xid, WRITE, 7, n);
    put32(f, stable);
    put32(f, n);
    assert(n && n <= sizeof f->request - f->length - 3);
    uint8_t *data = f->request + f->length;
    for (uint32_t i = 0; i < n; ++i) data[i] = (uint8_t)(i ^ (i >> 8) ^ (i >> 16));
    data[n - 1] = tail;
    f->length += n;
    while (f->length % 4) f->request[f->length++] = 0;
    return data;
}

static size_t execute(Fixture *f, SDTransport *s) {
    bool verified = false;
    size_t n = sd_rpc(s, f->request, f->length, f->reply, &verified);
    assert(verified && n >= 24 && !memcmp(f->reply, f->request, 4));
    assert(word(f, 1) == 1 && word(f, 2) == 0);
    return n;
}

static void check_size(Fixture *f, SDTransport *s, uint32_t n) {
    memset(f->disk, 0x55, sizeof f->disk);
    unsigned tasks = f->task_calls;
    const uint8_t *payload = write_request(f, s, n, n, 1, 0xee);
    assert(execute(f, s) == 24 + SD_WRITE_REPLY && !word(f, 6));
    assert(f->task_calls == tasks + (n >= K256));
    assert(word(f, 36) == n && word(f, 37) == 2);
    assert(!memcmp(f->disk + 7, payload, n) && f->disk[6] == 0x55 && f->disk[7 + n] == 0x55);
    request(f, s, n + SD_PAYLOAD, READ, 7, n);
    size_t padded = (n + 3u) & ~3u;
    assert(execute(f, s) == 128 + padded && !word(f, 6));
    assert(word(f, 29) == n && !word(f, 30) && word(f, 31) == n);
    assert(!memcmp(f->reply + 128, f->disk + 7, n));
    for (size_t i = n; i < padded; ++i) assert(!f->reply[128 + i]);
}

static void limits(Fixture *f, SDTransport *s) {
    request(f, s, 1, FSINFO, 0, 0);
    assert(execute(f, s) == 164 && !word(f, 6));
    for (size_t i = 29; i <= 32; i += 3) {
        assert(word(f, i) == SD_PAYLOAD && word(f, i + 1) == SD_PAYLOAD);
        assert(word(f, i + 2) == 4096);
    }
    if (SD_PAYLOAD > K256) {
        check_size(f, s, K256 - 1);
        check_size(f, s, K256);
        check_size(f, s, K256 + 1);
    }
    check_size(f, s, SD_PAYLOAD - 1);
    check_size(f, s, SD_PAYLOAD);
    request(f, s, 2, READ, 4096, UINT32_MAX);
    assert(execute(f, s) == 128 + SD_PAYLOAD && !word(f, 6));
    assert(word(f, 29) == SD_PAYLOAD && word(f, 30) == 1 && word(f, 31) == SD_PAYLOAD);
    assert(!memcmp(f->reply + 128, f->disk + 4096, SD_PAYLOAD));

    unsigned writes = f->writes, syncs = f->syncs;
    write_request(f, s, 3, SD_PAYLOAD + 1, 2, 3);
    assert(execute(f, s) == 24 && word(f, 5) == 4);
    write_request(f, s, 4, SD_PAYLOAD, 2, 4);
    --f->length;
    assert(execute(f, s) == 24 && word(f, 5) == 4);
    write_request(f, s, 5, SD_PAYLOAD, 2, 5);
    put32(f, 0);
    assert(execute(f, s) == 24 && word(f, 5) == 4);
    assert(f->writes == writes && f->syncs == syncs);
}

static void failures(Fixture *f, SDTransport *s) {
    unsigned writes = f->writes, syncs = f->syncs;
    for (unsigned i = 0; i < 2; ++i) {
        f->write_error = i ? 0 : ENOSPC;
        f->sync_error = i ? EIO : 0;
        write_request(f, s, 10 + i, SD_PAYLOAD, 2, 10 + i);
        size_t n = execute(f, s);
        // The caller owns this memory immediately, including on early errors.
        memset(f->request, 0xa5, sizeof f->request);
        assert(n == 144 && word(f, 6) == (i ? 5u : 28u));
        ++writes;
        syncs += i;
        assert(f->writes == writes && f->syncs == syncs);
        f->write_error = f->sync_error = 0;
        write_request(f, s, 10 + i, SD_PAYLOAD, 2, 10 + i);
        assert(execute(f, s) == 24 + SD_WRITE_REPLY && !word(f, 6));
        ++writes;
        ++syncs;
        assert(f->writes == writes && f->syncs == syncs);
    }
}

static void replay(Fixture *f, SDTransport *s) {
    unsigned writes = f->writes, syncs = f->syncs;
    unsigned tasks = f->task_calls;
    uint8_t saved[24 + SD_WRITE_REPLY];
    write_request(f, s, 20, SD_PAYLOAD, 2, 1);
    assert(execute(f, s) == sizeof saved && !word(f, 6));
    memcpy(saved, f->reply, sizeof saved);
    // Reuse the same XID, first changing only the final byte, then only stability.
    write_request(f, s, 20, SD_PAYLOAD, 2, 2);
    assert(execute(f, s) == sizeof saved && !word(f, 6) && f->disk[6 + SD_PAYLOAD] == 2);
    write_request(f, s, 20, SD_PAYLOAD, 0, 2);
    assert(execute(f, s) == sizeof saved && !word(f, 6) && !word(f, 37));
    assert(f->task_calls == tasks + 1);
    // A writer without a spare lane skips the task. The RPC worker must
    // still finish the digest before remembering this successful request.
    f->skip_task = true;
    write_request(f, s, 21, SD_PAYLOAD, 0, 3);
    assert(execute(f, s) == sizeof saved && !word(f, 6));
    f->skip_task = false;
    assert(execute(f, s) == sizeof saved && !word(f, 6));
    assert(f->task_calls == tasks + 2);
    assert(f->writes == writes + 4 && f->syncs == syncs + 2);

    write_request(f, s, 20, SD_PAYLOAD, 0, 2);
    assert(execute(f, s) == sizeof saved && !word(f, 6) && !word(f, 37));
    write_request(f, s, 20, SD_PAYLOAD, 2, 1);
    f->sync_error = EIO;
    assert(execute(f, s) == 144 && word(f, 6) == 5);
    f->sync_error = 0;
    assert(execute(f, s) == sizeof saved && !memcmp(saved, f->reply, sizeof saved));
    assert(f->disk[6 + SD_PAYLOAD] == 3 && f->writes == writes + 4 && f->syncs == syncs + 4);
    assert(f->task_calls == tasks + 2);
    request(f, s, 22, COMMIT, 0, 0);
    assert(execute(f, s) == 152 && !word(f, 6) && f->syncs == syncs + 5);
}

static int peer(const SDTransport *s) {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    assert(fd >= 0);
    int one = 1;
    struct timeval timeout = {.tv_sec = 10};
    assert(!setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof one));
    assert(!setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof timeout));
    assert(!setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof timeout));
    assert(!setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one));
    struct sockaddr_in addr = {
        .sin_len = sizeof addr, .sin_family = AF_INET, .sin_port = htons(sd_transport_port(s)),
        .sin_addr.s_addr = htonl(INADDR_LOOPBACK)
    };
    assert(!connect(fd, (struct sockaddr *)&addr, sizeof addr));
    return fd;
}

static void send_bytes(int fd, const void *data, size_t n) {
    const uint8_t *bytes = data;
    while (n) {
        ssize_t sent = send(fd, bytes, n, 0);
        if (sent < 0 && errno == EINTR) continue;
        assert(sent > 0);
        bytes += sent;
        n -= (size_t)sent;
    }
}

static void read_bytes(int fd, void *data, size_t n) {
    uint8_t *bytes = data;
    while (n) {
        ssize_t got = recv(fd, bytes, n, 0);
        if (got < 0 && errno == EINTR) continue;
        assert(got > 0);
        bytes += got;
        n -= (size_t)got;
    }
}

static void send_record(int fd, const Fixture *f, unsigned fragments) {
    assert(fragments && fragments <= f->length);
    size_t pos = 0;
    while (fragments) {
        uint32_t n = (uint32_t)((f->length - pos) / fragments);
        uint32_t marker = htonl(n | (fragments == 1 ? UINT32_C(0x80000000) : 0));
        send_bytes(fd, &marker, sizeof marker);
        send_bytes(fd, f->request + pos, n);
        pos += n;
        --fragments;
    }
}

static void expect_marker(int fd, uint32_t length) {
    uint32_t marker;
    read_bytes(fd, &marker, sizeof marker);
    assert(ntohl(marker) == (UINT32_C(0x80000000) | length));
}

static void expect_reply(int fd, Fixture *f, uint32_t length, uint32_t xid) {
    assert(length <= sizeof f->reply);
    read_bytes(fd, f->reply, length);
    assert(word(f, 0) == xid && word(f, 1) == 1 && !word(f, 2) && !word(f, 5) && !word(f, 6));
}

static void reject_marker(SDTransport *s, unsigned preceding, uint32_t length) {
    // The final fragment advertises a body that must be rejected immediately.
    int fd = peer(s);
    uint32_t markers[MAX_FRAGMENTS + 1] = {0};
    assert(preceding <= MAX_FRAGMENTS);
    markers[preceding] = htonl(UINT32_C(0x80000000) | length);
    send_bytes(fd, markers, (preceding + 1) * sizeof *markers);
    uint8_t byte;
    ssize_t n;
    do { n = recv(fd, &byte, 1, 0); } while (n < 0 && errno == EINTR);
    assert(n == 0 || (n < 0 && errno == ECONNRESET));
    close(fd);
}

static void tcp(Fixture *f) {
    // Only the worker accesses the backing bytes and counters until stop.
    memset(f, 0, sizeof *f);
    SDTransport *s = sd_transport_start(sizeof f->disk, f, load, store, flush);
    assert(s);
    atomic_store(&s->issued_handle, true);
    atomic_store(&s->serving_image, true);
    int first = peer(s);
    write_request(f, s, 30, SD_PAYLOAD, 2, 0x11);
    assert(MAX_FRAGMENTS >= (f->length + 4095) / 4096);
    send_record(first, f, MAX_FRAGMENTS);
    expect_marker(first, 24 + SD_WRITE_REPLY);
    close(first); // Lose the result after execution, before reading its body.

    int second = peer(s);
    const uint8_t *data = write_request(f, s, 31, SD_PAYLOAD, 2, 0x22);
    uint8_t *expected = malloc(SD_PAYLOAD);
    assert(expected);
    memcpy(expected, data, SD_PAYLOAD);
    send_record(second, f, 1);
    expect_marker(second, 24 + SD_WRITE_REPLY);
    expect_reply(second, f, 24 + SD_WRITE_REPLY, 31);
    write_request(f, s, 30, SD_PAYLOAD, 2, 0x11);
    send_record(second, f, 3);
    expect_marker(second, 24 + SD_WRITE_REPLY);
    expect_reply(second, f, 24 + SD_WRITE_REPLY, 30);
    request(f, s, 32, READ, 7, SD_PAYLOAD);
    send_record(second, f, 2);
    expect_marker(second, 128 + SD_PAYLOAD);

    // Delay reading the large reply until another client completes an RPC.
    int other = peer(s);
    request(f, s, 33, FSINFO, 0, 0);
    send_record(other, f, 1);
    expect_marker(other, 164);
    expect_reply(other, f, 164, 33);
    close(other);
    expect_reply(second, f, 128 + SD_PAYLOAD, 32);
    assert(word(f, 29) == SD_PAYLOAD && word(f, 31) == SD_PAYLOAD);
    assert(!memcmp(f->reply + 128, expected, SD_PAYLOAD));
    free(expected);
    close(second);

    reject_marker(s, 0, SD_MAX_RPC + 1);
    reject_marker(s, MAX_FRAGMENTS, 4);
    assert(sd_transport_healthy(s) && !sd_transport_stop(s));
    assert(paused && partial && f->writes == 2 && f->reads == 1 && f->syncs == 3);
}

int main(void) {
    Fixture *f = calloc(1, sizeof *f);
    SDTransport *s = calloc(1, sizeof *s);
    assert(f && s);
    s->size = sizeof f->disk;
    s->uid = 501;
    s->context = f;
    s->read = load;
    s->write = store;
    s->sync = flush;
    memset(s->file, 9, SD_HANDLE);
    atomic_init(&s->issued_handle, true);
    atomic_init(&s->serving_image, true);
    limits(f, s);
    failures(f, s);
    replay(f, s);
    free(s);
    tcp(f);
    free(f);
    printf("PASS %u KiB payload bounds, failed writes, replay, fragmented TCP and delayed reads\n",
           (unsigned)SD_PAYLOAD / 1024);
}
