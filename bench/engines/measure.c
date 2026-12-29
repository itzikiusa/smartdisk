// One workload, one process. Both executables link the same object file.
// All preparation, independent byte checks and reporting stay outside timing.
#include "SmartBlocksABI.h"
#include "EngineBuffers.h"
#include <CommonCrypto/CommonDigest.h>
#include <compression.h>
#include <errno.h>
#include <inttypes.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <time.h>

enum { page = 4096, chunk = 128 * 1024, max_mib = 64, max_ops = 1024 };
enum Work { seq_read, seq_write, random_read, random_write, partial_write, hot_read, hot_write };
enum Payload { compressible, duplicate, entropy, zero, file };
enum Error {
    invalid_arguments = 2, allocation = 3, input = 4, setup = 5, timer = 6,
    engine_error = 7, read_mismatch = 8, image_mismatch = 9, footprint_mismatch = 10,
    payload_mismatch = 11
};

typedef struct {
    size_t capacity, block, count, length;
    uint32_t policy;
    uint64_t seed;
    enum Work workload;
    enum Payload payload;
    bool writing, reuse;
} Config;

typedef struct {
    size_t capacity, block, *lengths;
    uint8_t *data;
} Backend;

typedef struct {
    size_t at, source;
} Operation;

typedef struct {
    size_t bytes, holes, raw, packed;
} Footprint;

static Backend storage;
static SDImageBuffers buffers;

int32_t sd_policy_available(uint32_t policy) { return sd_host_supports_policy(policy); }

int32_t sd_fetch_block(uint64_t context, uint64_t slot, uint8_t *dst, size_t capacity) {
    if (context != (uintptr_t)&storage || !dst || capacity < storage.block ||
        slot >= storage.capacity / storage.block) return -1;
    size_t n = storage.lengths[slot];
    if (n) memcpy(dst, storage.data + slot * storage.block, n);
    return (int32_t)n;
}

int32_t sd_store_block(uint64_t context, uint64_t slot, const uint8_t *src, size_t n) {
    if (context != (uintptr_t)&storage || (!src && n) || n > storage.block ||
        slot >= storage.capacity / storage.block) return 0;
    if (n) memcpy(storage.data + slot * storage.block, src, n);
    storage.lengths[slot] = n;
    return 1;
}

int32_t sd_store_original(uint64_t ctx, uint64_t slot, const uint8_t *src, size_t n) {
    return n == storage.block && sd_store_block(ctx, slot, src, n);
}

static uint64_t number(const char *text, uint64_t limit) {
    if (*text < '0' || *text > '9') exit(invalid_arguments);
    errno = 0;
    char *end;
    uint64_t value = strtoull(text, &end, 10);
    if (errno || *end || value > limit) exit(invalid_arguments);
    return value;
}

static Config parse(int argc, char **argv) {
    if (argc != 9) exit(invalid_arguments);
    Config c = {.capacity = number(argv[1], max_mib * 1024 * 1024), .block = number(argv[2], chunk),
                .policy = (uint32_t)number(argv[3], 5), .count = number(argv[4], max_ops),
                .seed = number(argv[5], UINT64_MAX), .payload = (enum Payload)number(argv[6], file),
                .workload = (enum Work)number(argv[7], hot_write), .reuse = number(argv[8], 1)};
    if (!c.count || !c.capacity || c.capacity % chunk || c.block < page || (c.block & (c.block - 1)) ||
        !sd_policy_available(c.policy))
        exit(invalid_arguments);
    switch (c.workload) {
        case seq_read: case seq_write: c.length = chunk; break;
        case random_read: case random_write: c.length = c.block; break;
        case partial_write: case hot_read: case hot_write: c.length = page; break;
    }
    c.writing = c.workload == seq_write || c.workload == random_write ||
                c.workload == partial_write || c.workload == hot_write;
    return c;
}

static void *buffer(size_t n) {
    void *p = malloc(n);
    if (!p) exit(allocation);
    // Touch pages before timing, including each read's separate destination.
    memset(p, 0xa5, n);
    return p;
}

static uint64_t next(uint64_t *state) {
    uint64_t x = (*state += UINT64_C(0x9e3779b97f4a7c15));
    x = (x ^ (x >> 30)) * UINT64_C(0xbf58476d1ce4e5b9);
    x = (x ^ (x >> 27)) * UINT64_C(0x94d049bb133111eb);
    return x ^ (x >> 31);
}

static void fill_input(Config c, uint8_t *src) {
    uint64_t state = c.seed;
    switch (c.payload) {
        case file:
            if (fread(src, 1, c.capacity, stdin) != c.capacity || ferror(stdin)) exit(input);
            break;
        case zero:
            memset(src, 0, c.capacity);
            break;
        case entropy:
        case duplicate: {
            size_t n = c.payload == entropy ? c.capacity : page;
            for (size_t i = 0; i < n; i += sizeof(uint64_t)) {
                uint64_t word = next(&state);
                memcpy(src+i, &word, sizeof word);
            }
            for (size_t i = n; i < c.capacity; i += page) memcpy(src+i, src, page);
            break;
        }
        case compressible:
            // Fixed-width structured records with varying fields.
            for (size_t i = 0; i < c.capacity; i += 128) {
                memset(src+i, ' ', 128);
                int len = snprintf((char *)src+i, 128,
                    "build/component-%03zu/cache/object-%08zu.o flags=-O3 target=arm64-apple-darwin value=%08" PRIx32,
                    (i / 128) % 127, i / 128, (uint32_t)next(&state));
                if (len < 0 || len >= 127) exit(setup);
                src[i+len] = ' ';
                src[i+127] = '\n';
            }
            break;
    }
}

static void schedule(Config c, Operation *ops) {
    // Separate stream keeps the accesses independent of input generation.
    uint64_t state = c.seed ^ UINT64_C(0x97c28ed87337536c);
    size_t blocks = c.capacity / c.block, chunks = c.capacity / chunk;
    for (size_t i = 0; i < c.count; i++) {
        size_t at = 0, source = 0;
        switch (c.workload) {
            case seq_read: case seq_write:
                at = (i % chunks) * chunk;
                source = ((i + 1 + i / chunks) % chunks) * chunk;
                break;
            case random_read: case random_write:
                at = (next(&state) % blocks) * c.block;
                source = (next(&state) % blocks) * c.block;
                break;
            case partial_write:
                // Alternate a page crossing two slots and a page inside one.
                if (blocks > 1 && (i % 2 == 0 || c.block == page)) {
                    size_t boundary = (1 + next(&state) % (blocks - 1)) * c.block;
                    at = boundary - 1 - next(&state) % (page - 1);
                } else {
                    at = (next(&state) % blocks) * c.block;
                    at += 1 + next(&state) % (c.block - page - 1);
                }
                source = (next(&state) % (c.capacity / page)) * page;
                break;
            case hot_read: case hot_write:
                at = (next(&state) % (chunk / page)) * page;
                source = (next(&state) % (c.capacity / page)) * page;
                break;
        }
        if (at > c.capacity - c.length || source > c.capacity - c.length) exit(setup);
        ops[i] = (Operation){at, source};
    }
}

static inline int32_t write_image(const Config *c, size_t at, const uint8_t *src, size_t n) {
    uint64_t context = (uintptr_t)&storage;
    if (c->reuse) return sd_buffered_write(&buffers, context, c->capacity, c->block, at, src, n, c->policy);
    return sd_image_write(context, c->capacity, c->block, at, src, n, c->policy);
}

static inline int32_t read_image(const Config *c, size_t at, uint8_t *dst, size_t n) {
    uint64_t context = (uintptr_t)&storage;
    if (c->reuse) return sd_buffered_read(&buffers, context, c->capacity, c->block, at, dst, n, c->policy);
    return sd_image_read(context, c->capacity, c->block, at, dst, n, c->policy);
}

static void populate(const Config *c, const uint8_t *src) {
    for (size_t at = 0; at < c->capacity; at += chunk) {
        if (write_image(c, at, src+at, chunk) != 1) exit(setup);
    }
}

static inline int32_t issue(const Config *c, const Operation *ops, size_t i,
                            const uint8_t *src, uint8_t *out) {
    if (c->writing) return write_image(c, ops[i].at, src + ops[i].source, c->length);
    return read_image(c, ops[i].at, out + i*c->length, c->length);
}

static Footprint verify(Config c, const uint8_t *expected, const uint8_t *out, const Operation *ops) {
    if (!c.writing) {
        for (size_t i = 0; i < c.count; i++)
            if (memcmp(out + i*c.length, expected + ops[i].at, c.length)) exit(read_mismatch);
    }
    uint8_t *scratch = buffer(chunk + 1);
    for (size_t at = 0; at < c.capacity; at += chunk) {
        if (read_image(&c, at, scratch, chunk) != 1 ||
            memcmp(scratch, expected + at, chunk)) exit(image_mismatch);
    }

    // Independently reproduce the size decision using Apple's public API.
    // Also check the callback bytes directly, independently of engine reads.
    const compression_algorithm codec = sd_apple_codec(c.policy);
    Footprint fp = {0};
    for (size_t at = 0; at < c.capacity; at += c.block) {
        size_t n = storage.lengths[at / c.block], wanted = c.block;
        const uint8_t *plain = expected + at, *saved = storage.data + at;
        if (!plain[0] && !memcmp(plain, plain+1, c.block-1)) wanted = 0;
        else if (c.policy) {
            size_t size = compression_encode_buffer(scratch, c.block, plain, c.block, NULL, codec);
            if (size && size + CC_SHA256_DIGEST_LENGTH < c.block) wanted = size + CC_SHA256_DIGEST_LENGTH;
        }
        if (n != wanted) exit(footprint_mismatch);
        fp.bytes += n;
        if (!n) fp.holes++;
        else if (n == c.block) {
            if (memcmp(plain, saved, n)) exit(payload_mismatch);
            fp.raw++;
        } else {
            uint8_t hash[CC_SHA256_DIGEST_LENGTH];
            CC_SHA256(plain, (CC_LONG)c.block, hash);
            if (!c.policy || n <= sizeof hash || memcmp(hash, saved + n - sizeof hash, sizeof hash) ||
                compression_decode_buffer(scratch, c.block+1, saved, n - sizeof hash, NULL, codec) != c.block ||
                memcmp(scratch, plain, c.block)) exit(payload_mismatch);
            fp.packed++;
        }
    }
    free(scratch);
    return fp;
}

static int compare_ns(const void *lhs, const void *rhs) {
    uint64_t a = *(const uint64_t *)lhs, b = *(const uint64_t *)rhs;
    return (a > b) - (a < b);
}

static int64_t micros(struct timeval t) {
    return (int64_t)t.tv_sec * 1000000 + t.tv_usec;
}

int main(int argc, char **argv) {
    Config c = parse(argc, argv);
    storage = (Backend){.capacity = c.capacity, .block = c.block, .data = buffer(c.capacity),
                        .lengths = calloc(c.capacity / c.block, sizeof(size_t))};
    if (!storage.lengths) exit(allocation);
    if (c.reuse && sd_buffers_create(&buffers, c.block, c.policy)) exit(allocation);
    uint8_t *src = buffer(c.capacity), *expected = buffer(c.capacity);
    uint8_t *out = c.writing ? NULL : buffer(c.count * c.length);
    Operation *ops = buffer(c.count * sizeof *ops);
    uint64_t *ns = buffer(c.count * sizeof *ns);
    fill_input(c, src);
    schedule(c, ops);
    memcpy(expected, src, c.capacity);
    if (c.writing)
        for (size_t i = 0; i < c.count; i++) memcpy(expected + ops[i].at, src + ops[i].source, c.length);

    populate(&c, src);
    for (size_t i = 0; i < c.count && i < 8; i++)
        if (issue(&c, ops, i, src, out) != 1) exit(setup);
    if (c.writing) populate(&c, src);
    else memset(out, 0xa5, c.count * c.length);

    struct rusage begin, end;
    if (getrusage(RUSAGE_SELF, &begin)) exit(timer);
    uint64_t start = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    for (size_t i = 0; i < c.count; i++) {
        uint64_t t0 = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
        int32_t result = issue(&c, ops, i, src, out);
        uint64_t t1 = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
        if (result != 1) exit(engine_error);
        ns[i] = t1 - t0;
    }
    uint64_t elapsed = clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - start;
    if (getrusage(RUSAGE_SELF, &end) || !elapsed) exit(timer);

    Footprint fp = verify(c, expected, out, ops);
    qsort(ns, c.count, sizeof *ns, compare_ns);
    double median = (ns[(c.count-1)/2] + ns[c.count/2]) / 2.0;
    uint64_t p95 = ns[(95*c.count + 99)/100 - 1];
    printf("{\"request_bytes\":%zu,\"encoded_bytes\":%zu,\"holes\":%zu,\"raw\":%zu,\"packed\":%zu,"
           "\"wall_ns\":%" PRIu64 ",\"user_us\":%" PRId64 ",\"sys_us\":%" PRId64 ","
           "\"peak_rss_bytes\":%ld,\"p50_ns\":%.1f,\"p95_ns\":%" PRIu64 "}\n",
           c.length, fp.bytes, fp.holes, fp.raw, fp.packed, elapsed,
           micros(end.ru_utime) - micros(begin.ru_utime), micros(end.ru_stime) - micros(begin.ru_stime),
           end.ru_maxrss, median, p95);
    if (c.reuse) sd_buffers_destroy(&buffers);
    free(ns);
    free(ops);
    free(out);
    free(expected);
    free(src);
    free(storage.data);
    free(storage.lengths);
    return 0;
}
