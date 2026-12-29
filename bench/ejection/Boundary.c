// The real service runs once per fixture. Model the OS and image store calls
// at their C ABI boundary. An unsafe teardown or unplanned retry fails the
// test immediately, including builds compiled with assertions disabled.
#include "VolumeSupport.h"
#include "ImageStore.h"
#include "LocalTransport.h"
#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static struct SDImageStore { SDImageCounters counters; bool open; } store;
static struct SDTransport { bool running, mounted; } transport;
static bool attached, injected;
static int step;

static void require(bool condition) {
    if (!condition) _exit(92);
}

static void record(const char *event) {
    FILE *f = fopen("events", "a");
    require(f && fprintf(f, "%s\n", event) > 0 && fclose(f) == 0);
}

static bool scenario(const char *key) {
    return !strcmp(getenv("SMARTDISK_TEST_CASE"), key);
}

static bool once(const char *key) {
    if (injected || !scenario(key)) return false;
    injected = true;
    return true;
}

static int fault(int error, bool fatal) {
    if (fatal) store.counters.fatal_error = error;
    if (error != EBUSY) {
        store.counters.errors++;
        store.counters.last_error = error;
    }
    return error;
}

// Replace the blocking input with a finite script. The production service
// writes and closes the actual descriptors, including its startup pipe.
int sd_accept_command(int listener, char *request) {
    require(listener >= 0 && sd_recovery_state() == 1 && store.open);
    if (!step) {
        if (scenario("latched") || scenario("busy-disk")) fault(EIO, true);
        if (scenario("latched-busy")) fault(EBUSY, true);
        if (scenario("write-error")) {
            fault(ENOSPC, false);
            store.counters.first_error = ENOSPC;
            store.counters.first_operation = 2;
            store.counters.first_stage = 4;
            store.counters.first_offset = 9893314560ULL;
            store.counters.first_length = 1048576;
        }
    }
    const char *script = getenv("SMARTDISK_TEST_STEPS");
    char action = script[step];
    require(action == 's' || action == 'e' || action == 'x' || action == '!' || action == 'c');
    *request = action == 's' ? 1 : action == 'c' ? 2 : 3;
    if (action == 'x') {
        require(attached && transport.mounted);
        attached = false;
        record("external");
    }
    if (action == '!') {
        ++step;
        return -2; // the real accept loop's graceful shutdown path
    }
    char path[32];
    snprintf(path, sizeof path, "reply-%d", step++);
    int fd = open(path, O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW, 0600);
    require(fd >= 0);
    return fd;
}

int sd_mount_kind(const char *path) {
    const char *name = strrchr(path, '/');
    require(name != NULL);
    if (!strcmp(name, "/.transport")) return transport.mounted ? 1 : 0;
    require(!strcmp(name, "/Volume"));
    return attached ? 2 : 0;
}

int test_disk(int mounting) {
    require(transport.running && transport.mounted && attached != !!mounting);
    record(mounting ? "attach" : "eject");
    if (!mounting && once("busy-disk")) return EBUSY;
    attached = !!mounting;
    return mounting && scenario("partial-attach") ? EIO : 0;
}

int sd_flush_volume(const char *path) {
    require(sd_mount_kind(path) == 2 && transport.mounted && store.open);
    record("flush");
    if (once("fatal-flush")) return fault(EIO, true);
    if (once("retry-flush")) return EIO;
    return 0;
}

int original_sd_mark_clean(void);
int sd_mark_clean(void) {
    require(!attached && !transport.running && !store.open);
    record("clean");
    return scenario("marker-error") ? EIO : original_sd_mark_clean();
}

SDTransport *sd_transport_start(uint64_t size, void *ctx, SDRead read, SDWrite write, SDSync sync) {
    require(ctx == &store && store.open && !transport.running && size && read && write && sync);
    transport.running = true;
    return &transport;
}

int sd_transport_healthy(const SDTransport *server) {
    require(server == &transport && transport.running);
    return 1;
}

int sd_transport_mount(SDTransport *server, const char *path) {
    require(sd_transport_healthy(server) && !transport.mounted && sd_mount_kind(path) == 0);
    transport.mounted = true;
    return 0;
}

int sd_transport_unmount(SDTransport *server) {
    require(sd_transport_healthy(server) && !attached && transport.mounted);
    record("unmount");
    if (once("busy-transport")) return EBUSY;
    transport.mounted = false;
    return 0;
}

int sd_transport_stop(SDTransport *server) {
    require(sd_transport_healthy(server) && !attached && !transport.mounted);
    record("stop");
    transport.running = false;
    return 0;
}

const char *sdi_engine(void) { return "fixture"; }
const char *sdi_revision(void) { return "ejection"; }

int sdi_describe(const char *path, SDImageConfig *config) {
    *config = (SDImageConfig){.capacity = 1ULL << 30, .block_size = 65536, .policy = 3,
                              .shared = 1, .profile = 2};
    return 0;
}

int sdi_open(const char *path, SDImageStore **out) {
    require(!store.open && sd_recovery_state() == 1);
    store.open = true;
    *out = &store;
    return 0;
}

SDImageCounters sdi_counters(SDImageStore *image) {
    require(image == &store && store.open);
    return store.counters;
}

int sdi_checkpoint(SDImageStore *image) {
    require(image == &store && store.open && attached == transport.running);
    record(attached ? "checkpoint" : "final");
    if (store.counters.fatal_error) return store.counters.fatal_error;
    if (attached && once("fatal-checkpoint")) return fault(EIO, true);
    if (attached && once("busy-checkpoint")) return EBUSY;
    if (!attached && once("busy-final")) return EBUSY;
    if (!attached && once("final-error")) return fault(EIO, false);
    return 0;
}

int sdi_close(SDImageStore *image) {
    require(image == &store && store.open && !attached && !transport.running);
    record("close");
    store.open = false;
    if (scenario("close-error") || scenario("signal-error")) return EIO;
    return store.counters.fatal_error;
}

// The probe must not consume image data or run another offline operation.
int sdi_read(void *s, uint64_t off, void *buf, size_t len) { _exit(93); }
int sdi_write(void *s, uint64_t off, const void *buf, size_t len) { _exit(93); }
int sdi_write_with_task(void *s, uint64_t off, const void *buf, size_t len,
                        void (*task)(void *), void *argument) { _exit(93); }
int sdi_sync(void *s) { _exit(93); }
int sdi_create(const char *s, SDImageConfig c, SDImageStore **out) { _exit(93); }
int sdi_import_seed(SDImageStore *s, const char *path) { _exit(93); }
int sdi_export(SDImageStore *s, const char *path) { _exit(93); }
int sdi_verify(SDImageStore *s) { _exit(93); }
int sdi_sharing(SDImageStore *s, SDISharing *result) { _exit(93); }
int sdi_compact(SDImageStore *s) { _exit(93); }
