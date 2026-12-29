// Substitute only OS boundary calls in this translation unit. No mount helper
// is executed, and the unmount stub can never detach an actual filesystem.
#include "TransportInternal.h"
#include <assert.h>
#include <errno.h>
#include <poll.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

static SDTransport *server;
static enum { ABSENT, OWN, WRONG_HOST, MOVED, DUPLICATE, OTHER_VOLUME, OTHER_ID, UNKNOWN } table;
static bool helper_failed, busy, fail_after_unmount;
static int unmounts;

static int snapshot(struct statfs **result, int flags) {
    assert(flags == MNT_NOWAIT);
    if (table == UNKNOWN) { errno = ENOMEM; return 0; }
    struct statfs *entries = calloc(2, sizeof *entries);
    assert(entries);
    *result = entries;
    if (table == ABSENT) {
        strcpy(entries[0].f_mntonname, "/");
        return 1;
    }
    strcpy(entries[0].f_fstypename, table == OTHER_VOLUME ? "apfs" : "nfs");
    strcpy(entries[0].f_mntonname, table == MOVED ? "/another-location" : server->directory);
    snprintf(entries[0].f_mntfromname, sizeof entries[0].f_mntfromname, "%s:%s",
             table == WRONG_HOST ? "127.0.0.2" : "127.0.0.1", server->export_path);
    entries[0].f_fsid.val[0] = table == OTHER_ID ? 123 : 456;
    if (table == DUPLICATE) { entries[1] = entries[0]; return 2; }
    return 1;
}

static int detach(const char *path, int flags) {
    assert(!strcmp(path, server->directory) && flags == 0 && table == OWN);
    ++unmounts;
    if (busy) { errno = EBUSY; return -1; }
    table = fail_after_unmount ? UNKNOWN : ABSENT;
    return 0;
}

static unsigned option(const char *options, const char *name) {
    const char *value = strstr(options, name);
    assert(value);
    value += strlen(name);
    char *end;
    unsigned long n = strtoul(value, &end, 10);
    assert(end != value && (*end == ',' || !*end) && n <= UINT_MAX);
    return (unsigned)n;
}

static int spawn_helper(pid_t *pid, const char *path, const posix_spawn_file_actions_t *files,
                        const posix_spawnattr_t *attributes, char *const args[], char *const env[]) {
    (void)files;
    (void)attributes;
    (void)env;
    assert(!strcmp(path, "/sbin/mount_nfs") && !strstr(args[2], "soft"));
    assert(!strstr(args[2], ",rwsize="));
    unsigned read_size = option(args[2], ",rsize=");
    unsigned write_size = option(args[2], ",wsize=");
    unsigned ahead = option(args[2], ",readahead=");
    assert(read_size == 512 * 1024 && read_size <= SD_PAYLOAD && ahead == 1);
    assert(write_size == SD_PAYLOAD && write_size == 1024 * 1024);
    assert(atomic_exchange(&server->accepting_mount, false));
    atomic_store(&server->issued_handle, true);
    *pid = 100;
    return 0;
}

static pid_t wait_for_helper(pid_t pid, int *status, int flags) {
    assert(pid == 100 && !flags);
    *status = helper_failed ? 1 << 8 : 0;
    return pid;
}

static pthread_mutex_t mutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t called = PTHREAD_COND_INITIALIZER;
static int poll_count, fault;

static int injected_poll(struct pollfd *fds, nfds_t n, int timeout) {
    pthread_mutex_lock(&mutex);
    int round = ++poll_count;
    pthread_cond_signal(&called);
    pthread_mutex_unlock(&mutex);
    if (fault && round <= 3) { errno = fault; return -1; }
    return poll(fds, n, timeout);
}

#define getmntinfo_r_np snapshot
#define posix_spawn spawn_helper
#define waitpid wait_for_helper
#define unmount detach
#define poll injected_poll
#include "../../Sources/LocalTransport/Mount.c"
#include "../../Sources/LocalTransport/Server.c"
#undef getmntinfo_r_np
#undef posix_spawn
#undef waitpid
#undef unmount
#undef poll

static int load(void *ctx, uint64_t off, void *data, size_t len) {
    (void)ctx; (void)off; (void)data; (void)len;
    return EIO;
}
static int store(void *ctx, uint64_t off, const void *data, size_t len,
                 void (*task)(void *), void *argument) {
    (void)task; (void)argument;
    (void)ctx; (void)off; (void)data; (void)len;
    return EIO;
}
static int flush(void *ctx) { (void)ctx; return 0; }

static void start_server(int error) {
    poll_count = 0;
    fault = error;
    server = sd_transport_start(1024, NULL, load, store, flush);
    assert(server);
    struct timespec deadline;
    clock_gettime(CLOCK_REALTIME, &deadline);
    deadline.tv_sec += 5;
    pthread_mutex_lock(&mutex);
    while (poll_count < (fault ? 4 : 1))
        assert(pthread_cond_timedwait(&called, &mutex, &deadline) == 0);
    pthread_mutex_unlock(&mutex);
}

static void check_slots(void) {
    Client *clients[CLIENTS] = {0};
    assert(client_slot(clients) == 0);
    for (int i = 0; i < CLIENTS; ++i) {
        clients[i] = calloc(1, sizeof(Client));
        assert(clients[i]);
        clients[i]->joined = (uint64_t)i;
        clients[i]->verified = true;
    }
    assert(client_slot(clients) == -1);
    clients[5]->verified = clients[8]->verified = false;
    assert(client_slot(clients) == 5);
    for (int i = 0; i < CLIENTS; ++i) free(clients[i]);
}

int main(void) {
    char directory[] = "/private/tmp/smartdisk-lifecycle.XXXXXXXX";
    assert(mkdtemp(directory));
    assert(!sd_transport_healthy(NULL));
    check_slots();

    start_server(EAGAIN);
    assert(sd_transport_healthy(server));
    table = UNKNOWN;
    assert(sd_transport_mount(server, directory) == ENOMEM);
    assert(!atomic_load(&server->serving_image));
    assert(sd_transport_stop(server) == EBUSY);
    assert(sd_transport_unmount(server) == ENOMEM);
    assert(atomic_load(&server->issued_handle));
    table = WRONG_HOST;
    assert(sd_transport_unmount(server) == EBUSY);
    table = MOVED;
    assert(sd_transport_unmount(server) == EBUSY);
    table = DUPLICATE;
    assert(sd_transport_unmount(server) == EBUSY);
    table = OTHER_VOLUME;
    assert(sd_transport_unmount(server) == EBUSY);
    assert(!unmounts && sd_transport_stop(server) == EBUSY);
    table = OWN;
    busy = true;
    assert(sd_transport_unmount(server) == EBUSY && unmounts == 1);
    assert(sd_transport_stop(server) == EBUSY);
    table = OTHER_ID;
    assert(sd_transport_unmount(server) == EBUSY && unmounts == 1);
    table = OWN;
    busy = false;
    fail_after_unmount = true;
    assert(sd_transport_unmount(server) == ENOMEM && unmounts == 2);
    assert(sd_transport_stop(server) == EBUSY && atomic_load(&server->issued_handle));
    table = ABSENT;
    assert(!sd_transport_unmount(server) && !atomic_load(&server->issued_handle));
    assert(!sd_transport_stop(server));

    start_server(ENOMEM);
    assert(sd_transport_healthy(server));
    table = OWN;
    helper_failed = true;
    fail_after_unmount = false;
    assert(sd_transport_mount(server, directory) == EIO);
    assert(sd_transport_stop(server) == EBUSY && !atomic_load(&server->serving_image));
    assert(!sd_transport_unmount(server) && unmounts == 3);
    assert(!sd_transport_stop(server));

    start_server(EFAULT);
    assert(!sd_transport_healthy(server));
    assert(sd_transport_mount(server, directory) == EIO);
    assert(!sd_transport_stop(server));

    start_server(0);
    table = OWN;
    helper_failed = false;
    assert(!sd_transport_mount(server, directory) && atomic_load(&server->serving_image));
    table = ABSENT; // externally detached
    assert(!sd_transport_unmount(server) && unmounts == 3 && !atomic_load(&server->serving_image));
    assert(!sd_transport_stop(server));
    assert(!rmdir(directory));
    puts("PASS failed helper, uncertain mount table, identity conflicts, busy unmount, poll recovery and worker status");
}
