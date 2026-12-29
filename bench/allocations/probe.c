// Identical byte operations for each archive. Each case starts a new process.
// The in-memory callback store, request data and oracle use static storage.
#include "EngineBuffers.h"
#include "hooks.h"
#include <CommonCrypto/CommonDigest.h>
#include <assert.h>
#include <inttypes.h>
#include <stdio.h>
#include <string.h>
#include <sys/resource.h>

enum { MAXIMUM = 131072, SLOTS = 4 };
static uint8_t blocks[SLOTS][MAXIMUM], input[MAXIMUM], out[MAXIMUM], oracle[SLOTS * MAXIMUM];
static size_t lengths[SLOTS];
static SDImageBuffers buffers;

int32_t sd_policy_available(uint32_t policy) { return sd_host_supports_policy(policy); }

int32_t sd_fetch_block(uint64_t ctx, uint64_t slot, uint8_t *dst, size_t n) {
    assert(ctx == 42 && slot < SLOTS && lengths[slot] <= n);
    memcpy(dst, blocks[slot], lengths[slot]);
    return (int32_t)lengths[slot];
}

int32_t sd_store_block(uint64_t ctx, uint64_t slot, const uint8_t *src, size_t n) {
    assert(ctx == 42 && slot < SLOTS && n <= MAXIMUM);
    if (n) memcpy(blocks[slot], src, n);
    lengths[slot] = n;
    return 1;
}

int32_t sd_store_original(uint64_t ctx, uint64_t slot, const uint8_t *src, size_t n) {
    return sd_store_block(ctx, slot, src, n);
}

static void operation(int reuse, int mode, size_t size, uint32_t policy, unsigned i) {
    size_t capacity = SLOTS * size;
    size_t offset = (i % (SLOTS - 1)) * size;
    size_t length = size;
    if (mode == 2) {
        offset += size - 127;
        length = 4096;
    }
    if (mode == 0 || mode == 3) {
        int ok = reuse ? sd_buffered_read(&buffers, 42, capacity, size, offset, out, length, policy)
                       : sd_image_read(42, capacity, size, offset, out, length, policy);
        assert(ok == 1 && !memcmp(out, oracle + offset, length));
    } else {
        input[(i * 13u) % length] = (uint8_t)(i + 1);
        int ok = reuse ? sd_buffered_write(&buffers, 42, capacity, size, offset, input, length, policy)
                       : sd_image_write(42, capacity, size, offset, input, length, policy);
        assert(ok == 1);
        memcpy(oracle + offset, input, length);
    }
}

static void show(const char *phase, unsigned n, Counts counts) {
    struct rusage ru;
    assert(getrusage(RUSAGE_SELF, &ru) == 0);
    uint64_t calls = counts.mallocs + counts.callocs + counts.reallocs + counts.aligned;
    printf("{\"phase\":\"%s\",\"operations\":%u,\"heap_calls\":%" PRIu64 ",\"requested_bytes\":%" PRIu64
           ",\"free_calls\":%" PRIu64 ",\"mmap_calls\":%" PRIu64 ",\"mapped_bytes\":%" PRIu64
           ",\"munmap_calls\":%" PRIu64 ",\"peak_rss_bytes\":%ld}\n", phase, n, calls,
           counts.requested, counts.frees, counts.maps, counts.mapped, counts.unmaps, ru.ru_maxrss);
}

int main(int argc, char **argv) {
    if (argc != 6) return 2;
    const int reuse = atoi(argv[1]), mode = atoi(argv[2]);
    const size_t size = (size_t)atoi(argv[3]);
    const uint32_t policy = (uint32_t)atoi(argv[4]);
    const unsigned count = (unsigned)atoi(argv[5]);
    assert(mode >= 0 && mode <= 3 && size >= 4096 && size <= MAXIMUM && sd_policy_available(policy));
    calibrate();
    // Start with full raw blocks so the read case includes the copy, with
    // no preparatory engine invocation that could hide runtime startup.
    memset(input, 'A', size);
    for (size_t s = 0; s < SLOTS; s++) {
        memset(blocks[s], '0' + (int)s, size);
        memcpy(oracle + s * size, blocks[s], size);
        lengths[s] = size;
        if (mode == 3) {
            // Form the compressed record independently, outside the measured
            // region, without initializing either language's runtime.
            assert(policy);
            size_t n = compression_encode_buffer(blocks[s], size, oracle + s * size, size, NULL, sd_apple_codec(policy));
            assert(n > 0 && n + CC_SHA256_DIGEST_LENGTH < size);
            CC_SHA256(oracle + s * size, (CC_LONG)size, blocks[s] + n);
            lengths[s] = n + CC_SHA256_DIGEST_LENGTH;
        }
    }
    start_counting();
    if (reuse) assert(sd_buffers_create(&buffers, size, policy) == 0);
    Counts setup = stop_counting();
    assert(!reuse || (setup.callocs == 1 && setup.requested > 3 * size));
    show("setup", 1, setup);
    start_counting();
    operation(reuse, mode, size, policy, 0);
    show("first", 1, stop_counting());
    for (unsigned i = 1; i <= 16; i++) operation(reuse, mode, size, policy, i);
    start_counting();
    for (unsigned i = 0; i < count; i++) operation(reuse, mode, size, policy, i + 17);
    show("warm", count, stop_counting());

    for (size_t s = 0; s < SLOTS; s++) {
        int ok = reuse ? sd_buffered_read(&buffers, 42, SLOTS * size, size, s * size, out, size, policy)
                       : sd_image_read(42, SLOTS * size, size, s * size, out, size, policy);
        assert(ok == 1 && !memcmp(out, oracle + s * size, size));
    }
    if (reuse) sd_buffers_destroy(&buffers);
    return 0;
}
