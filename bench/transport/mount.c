#include "LocalTransport.h"
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <unistd.h>
#include <time.h>

typedef struct {
    int fd;
    unsigned reads, writes, syncs;
} Backend;

static int load(void *ctx, uint64_t off, void *buf, size_t len) {
    Backend *b = ctx;
    b->reads++;
    ssize_t got = pread(b->fd, buf, len, (off_t)off);
    return got == (ssize_t)len ? 0 : got < 0 ? errno : EIO;
}

static int store(void *ctx, uint64_t off, const void *buf, size_t len,
                 void (*task)(void *), void *argument) {
    if (task) task(argument);
    Backend *b = ctx;
    b->writes++;
    ssize_t put = pwrite(b->fd, buf, len, (off_t)off);
    return put == (ssize_t)len ? 0 : put < 0 ? errno : EIO;
}

static int synchronize(void *ctx) {
    Backend *b = ctx;
    b->syncs++;
    return fsync(b->fd) == 0 ? 0 : errno;
}

#define CHECK(condition) do { if (!(condition)) { fprintf(stderr, "%d: %s: %s\n", __LINE__, #condition, strerror(errno)); goto done; } } while (0)

// This measures NFS plus the local file-backed callback. No APFS image or
// compression is in this path. Read after a fresh mount to miss the NFS cache.
static int sequence(int fd, int writing, const unsigned char *pattern, unsigned char *scratch) {
    const size_t n = 128 * 1024;
    const size_t count = 448;
    uint64_t start = clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW);
    for (size_t i = 0; i < count; ++i) {
        off_t off = 1024 * 1024 + i * n;
        if (writing) {
            if (pwrite(fd, pattern, n, off) != (ssize_t)n) return 1;
        } else if (pread(fd, scratch, n, off) != (ssize_t)n || memcmp(pattern, scratch, n)) return 1;
    }
    if (writing && fsync(fd)) return 1;
    double seconds = (clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW) - start) / 1.0e9;
    printf("Transport only, 56 MiB %s: %.1f MiB/s (%.3fs)\n",
           writing ? "write + fsync" : "read + compare", 56.0 / seconds, seconds);
    return 0;
}

int main(void) {
    int result = 1, fd = -1, err;
    char base[] = "/private/tmp/smartdisk-net.XXXXXXXX";
    char mount_dir[PATH_MAX], backing[PATH_MAX], path[PATH_MAX];
    if (!mkdtemp(base)) { perror("mkdtemp"); return 1; }
    snprintf(mount_dir, sizeof mount_dir, "%s/private", base);
    snprintf(backing, sizeof backing, "%s/backing", base);
    snprintf(path, sizeof path, "%s/private/disk.raw", base);
    const off_t size = 64 * 1024 * 1024;
    const off_t offset = 128 * 1024 - 11;
    unsigned char pattern[270021], scratch[sizeof pattern];
    arc4random_buf(pattern, sizeof pattern);
    SDTransport *s = NULL;
    Backend b = {.fd = -1};
    CHECK(mkdir(mount_dir, 0700) == 0);
    b.fd = open(backing, O_RDWR | O_CREAT | O_EXCL, 0600);
    CHECK(b.fd >= 0 && ftruncate(b.fd, size) == 0);
    CHECK(pwrite(b.fd, pattern, sizeof pattern, 0) == sizeof pattern);
    for (int attempt = 0; attempt != 2; ++attempt) {
        s = sd_transport_start(size, &b, load, store, synchronize);
        CHECK(s);
        err = sd_transport_mount(s, mount_dir);
        if (err) { fprintf(stderr, "mount failed: %s at %s\n", strerror(err), mount_dir); goto done; }
        CHECK(sd_transport_stop(s) == EBUSY);
        fd = open(path, O_RDWR | O_CLOEXEC);
        CHECK(fd >= 0);
        struct stat st;
        CHECK(fstat(fd, &st) == 0 && st.st_size == size && S_ISREG(st.st_mode));
        CHECK(flock(fd, LOCK_EX | LOCK_NB) == 0);
        if (!attempt) {
            CHECK(pread(fd, scratch, sizeof scratch, 0) == sizeof scratch);
            CHECK(!memcmp(scratch, pattern, sizeof pattern));
            CHECK(pwrite(fd, pattern, sizeof pattern, offset) == sizeof pattern);
            CHECK(fsync(fd) == 0);
            CHECK(pread(b.fd, scratch, sizeof scratch, offset) == sizeof scratch);
            CHECK(!memcmp(scratch, pattern, sizeof pattern));
        }
        CHECK(pread(fd, scratch, sizeof scratch, offset) == sizeof scratch);
        CHECK(!memcmp(scratch, pattern, sizeof pattern));
        CHECK(pread(fd, scratch, sizeof scratch, size - 123) == 123);
        if (getenv("SD_TRANSPORT_BENCH")) CHECK(sequence(fd, !attempt, pattern, scratch) == 0);
        CHECK(flock(fd, LOCK_UN) == 0);
        CHECK(close(fd) == 0);
        fd = -1;
        CHECK(sd_transport_unmount(s) == 0);
        CHECK(sd_transport_mount(s, mount_dir) == EALREADY);
        CHECK(sd_transport_stop(s) == 0);
        s = NULL;
    }
    CHECK(b.writes && b.reads && b.syncs);
    printf("PASS user mount · lock · unaligned multi-block read/write · fsync · remount · EOF. Reads %u writes %u barriers %u\n",
           b.reads, b.writes, b.syncs);
    result = 0;
done:
    if (fd >= 0) close(fd);
    if (s) {
        err = sd_transport_unmount(s);
        if (err) fprintf(stderr, "unmount: %s\n", strerror(err));
        if (sd_transport_stop(s) != 0) {
            fprintf(stderr, "private test mount remains at %s\n", mount_dir);
            return 1;
        }
    }
    if (b.fd >= 0) close(b.fd);
    unlink(backing);
    if (rmdir(mount_dir) || rmdir(base)) {
        fprintf(stderr, "check private test directory %s: %s\n", base, strerror(errno));
        return 1;
    }
    return result;
}
