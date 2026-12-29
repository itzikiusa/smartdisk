/* Run only from the fixture's directory. One flushed line per checkpoint.
 * Keep the mapping and descriptor open while the driver measures the store. */
#include <CommonCrypto/CommonDigest.h>
#include <fcntl.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

enum { samples = 4096, stride = 16384, chunk = 1024 * 1024 };
typedef unsigned char digest[CC_SHA256_DIGEST_LENGTH];

static uint64_t now_ns(void) {
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC_RAW, &t)) exit(2);
    return (uint64_t)t.tv_sec * 1000000000 + t.tv_nsec;
}

static uint64_t us(struct timeval t) {
    return (uint64_t)t.tv_sec * 1000000 + t.tv_usec;
}

struct start {
    struct rusage cpu;
    uint64_t ns;
};

static struct start begin(void) {
    struct start s;
    if (getrusage(RUSAGE_SELF, &s.cpu)) exit(2);
    s.ns = now_ns();
    return s;
}

static int compare(const void *a, const void *b) {
    uint64_t left = *(const uint64_t *)a, right = *(const uint64_t *)b;
    return (left > right) - (left < right);
}

static void checkpoint(const char *name, struct start s, size_t size,
                       const unsigned char *hash, uint64_t *latencies, int last) {
    uint64_t elapsed = now_ns() - s.ns;
    struct rusage cpu;
    if (getrusage(RUSAGE_SELF, &cpu)) exit(2);
    uint64_t p50 = 0, p95 = 0;
    if (latencies) {
        qsort(latencies, samples, sizeof(*latencies), compare);
        p50 = latencies[samples / 2 - 1];
        p95 = latencies[(samples * 95 + 99) / 100 - 1];
    }
    printf("%s %zu %" PRIu64 " %" PRIu64 " %" PRIu64 " %" PRIu64 " %" PRIu64 " %" PRIu64 " ",
           name, size, elapsed, us(cpu.ru_utime) - us(s.cpu.ru_utime),
           us(cpu.ru_stime) - us(s.cpu.ru_stime), (uint64_t)cpu.ru_maxrss, p50, p95);
    if (hash) {
        for (size_t i = 0; i < CC_SHA256_DIGEST_LENGTH; ++i) printf("%02x", (unsigned)hash[i]);
    } else {
        putchar('-');
    }
    putchar('\n');
    if (fflush(stdout) || (!last && getchar() != '\n')) exit(3);
}

/* Time a single volatile byte load per 16 KiB region. The same LCG and
 * byte positions are independently reconstructed on the source in Python. */
static void probe(const char *name, const volatile unsigned char *data, size_t size) {
    uint64_t latencies[samples];
    unsigned char values[samples];
    digest hash;
    uint32_t state = 1729;
    size_t regions = (size + stride - 1) / stride;
    struct start s = begin();
    for (size_t i = 0; i < samples; ++i) {
        state = state * 1664525u + 1013904223u;
        size_t base = (state % regions) * stride;
        size_t width = size - base < stride ? size - base : stride;
        size_t offset = base + ((state >> 16) % width);
        uint64_t t = now_ns();
        values[i] = data[offset];
        latencies[i] = now_ns() - t;
    }
    if (!CC_SHA256(values, samples, hash)) exit(4);
    checkpoint(name, s, size, hash, latencies, 0);
}

static void sequential(const char *name, const unsigned char *data, size_t size) {
    digest hash;
    CC_SHA256_CTX ctx;
    struct start s = begin();
    if (!CC_SHA256_Init(&ctx)) exit(4);
    for (size_t offset = 0; offset < size; offset += chunk) {
        size_t length = size - offset < chunk ? size - offset : chunk;
        if (!CC_SHA256_Update(&ctx, data + offset, (CC_LONG)length)) exit(4);
    }
    if (!CC_SHA256_Final(hash, &ctx)) exit(4);
    checkpoint(name, s, size, hash, NULL, 0);
}

int main(int argc, char **argv) {
    int scan_only = argc == 2 && !strcmp(argv[1], "--scan-only");
    if (argc != 1 && !scan_only) return 1;
    struct start s = begin();
    int fd = open("payload", O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    struct stat st;
    if (fd < 0 || fstat(fd, &st) || !S_ISREG(st.st_mode) || st.st_nlink != 1 ||
        (st.st_mode & 0111) || st.st_size <= 0 || st.st_size > (INT64_C(4) << 30)) return 5;
    size_t size = (size_t)st.st_size;
    void *map = mmap(NULL, size, PROT_READ, MAP_PRIVATE, fd, 0);
    if (map == MAP_FAILED) return 6;
    checkpoint("mapped", s, size, NULL, NULL, 0);
    if (!scan_only) probe("random", map, size);
    sequential("full", map, size);
    if (!scan_only) {
        sequential("repeat", map, size);
        probe("random_repeat", map, size);
    }
    s = begin();
    if (munmap(map, size) || close(fd)) return 7;
    checkpoint("closed", s, size, NULL, NULL, 1);
    return 0;
}
