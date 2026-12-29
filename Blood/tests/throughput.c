// In-memory codec microbenchmark. The host here supplies only memcpy callbacks.
// No measurements in this executable include SQLite, the transport, APFS or I/O.
#include "smartblocks.h"
#include <CommonCrypto/CommonDigest.h>
#include <assert.h>
#include <compression.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

enum { max_bytes = 4 * 1024 * 1024, chunk = 128 * 1024, page = 4096, edits = 64, samples = 3 };
static uint8_t input[max_bytes], saved[max_bytes], output[max_bytes];
static size_t lengths[max_bytes / page], capacity, block;
static const uint64_t context = 1;

// Standalone host callback required by the archive. Keep this historical
// benchmark's original four-policy matrix stable across operating systems.
int32_t sd_policy_available(uint32_t policy) {
    if (policy <= 3) return 1;
    if (policy > 5) return 0;
    if (__builtin_available(macOS 27.0, *)) return 1;
    return 0;
}

int32_t sd_fetch_block(uint64_t ctx, uint64_t slot, uint8_t *dst, size_t max) {
    assert(ctx == context && slot < capacity / block && max == block);
    memcpy(dst, saved + slot * block, lengths[slot]);
    return (int32_t)lengths[slot];
}

int32_t sd_store_block(uint64_t ctx, uint64_t slot, const uint8_t *src, size_t count) {
    assert(ctx == context && slot < capacity / block && count <= block);
    if (count) memcpy(saved + slot * block, src, count);
    lengths[slot] = count;
    return 1;
}

int32_t sd_store_original(uint64_t ctx, uint64_t slot, const uint8_t *src, size_t n) {
    return n == block && sd_store_block(ctx, slot, src, n);
}

static double seconds(void) {
    struct timespec t;
    assert(clock_gettime(CLOCK_MONOTONIC, &t) == 0);
    return t.tv_sec + t.tv_nsec * 1e-9;
}

static void write_all(uint32_t policy) {
    for (size_t at = 0; at < capacity; at += chunk) {
        assert(sd_image_write(context, capacity, block, at, input + at, chunk, policy) == 1);
    }
}

static void read_all(uint32_t policy) {
    for (size_t at = 0; at < capacity; at += chunk) {
        assert(sd_image_read(context, capacity, block, at, output + at, chunk, policy) == 1);
    }
}

static size_t page_at(size_t i) {
    return ((i * 107 + 17) % (capacity / page)) * page;
}

// Validate the final SmartDisk/3 payload footprint outside timed loops.
static size_t verify_records(uint32_t policy, size_t *digest_bytes) {
    const compression_algorithm algorithms[] = {0, COMPRESSION_LZ4, COMPRESSION_LZFSE, COMPRESSION_LZBITMAP};
    size_t bytes = 0;
    *digest_bytes = 0;
    for (size_t at = 0; at < capacity; at += block) {
        size_t count = lengths[at / block];
        bytes += count;
        if (!count) {
            assert(!input[at] && !memcmp(input + at, input + at + 1, block - 1));
        } else if (count == block) {
            assert(!memcmp(input + at, saved + at, block));
        } else {
            uint8_t digest[CC_SHA256_DIGEST_LENGTH];
            assert(policy && count > sizeof digest && count < block);
            size_t n = count - sizeof digest;
            assert(compression_decode_buffer(output, block + 1, saved + at, n, NULL, algorithms[policy]) == block);
            assert(!memcmp(input + at, output, block));
            assert(CC_SHA256(input + at, (CC_LONG)block, digest));
            assert(!memcmp(saved + at + n, digest, sizeof digest));
            *digest_bytes += sizeof digest;
        }
    }
    return bytes;
}

static void run(uint32_t policy) {
    const char *names[] = {"raw", "lz4", "lzfse", "lzbitmap"};
    write_all(policy);
    read_all(policy);
    assert(!memcmp(input, output, capacity));
    size_t digest_bytes;
    size_t bytes = verify_records(policy, &digest_bytes);
    for (int round = 0; round < samples; round++) {
        double start = seconds();
        write_all(policy);
        double written = seconds();
        read_all(policy);
        double read = seconds();
        assert(!memcmp(input, output, capacity));

        double changing = seconds();
        for (size_t i = 0; i < edits; i++) {
            size_t at = page_at(i);
            input[at] ^= 1;
            assert(sd_image_write(context, capacity, block, at, input + at, page, policy) == 1);
        }
        double changed = seconds();
        read_all(policy);
        assert(!memcmp(input, output, capacity));
        for (size_t i = 0; i < edits; i++) input[page_at(i)] ^= 1;

        printf("{\"codec\":\"%s\",\"block_bytes\":%zu,\"round\":%d,\"source_bytes\":%zu,"
               "\"payload_bytes\":%zu,\"digest_bytes\":%zu,\"write_MB_s\":%.2f,\"read_MB_s\":%.2f,\"edit_4KiB_us\":%.3f}\n",
               names[policy], block, round + 1, capacity, bytes, digest_bytes, capacity / (written - start) / 1e6,
               capacity / (read - written) / 1e6, (changed - changing) * 1e6 / edits);
    }
}

int main(int argc, char **argv) {
    if (argc != 2) return 2;
    FILE *file = fopen(argv[1], "rb");
    if (!file) { perror("Input"); return 1; }
    capacity = fread(input, 1, max_bytes, file);
    if (ferror(file)) { perror("Reading input"); fclose(file); return 1; }
    fclose(file);
    capacity -= capacity % chunk;
    if (capacity == 0) { fputs("Provide a sample file of at least 128 KiB.\n", stderr); return 2; }
    for (block = page; block <= chunk; block *= 2) {
        for (uint32_t policy = 0; policy <= 3; policy++) run(policy);
    }
}
