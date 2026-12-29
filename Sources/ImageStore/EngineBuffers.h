#ifndef SMARTDISK_ENGINE_BUFFERS_H
#define SMARTDISK_ENGINE_BUFFERS_H

#include "SmartBlocksABI.h"
#include <compression.h>
#include <errno.h>
#include <stdlib.h>

// The last two buffer codecs were introduced on macOS 27. Keep the IDs
// separate from the SDK constants so older SDKs can compile the host.
static inline int32_t sd_host_supports_policy(uint32_t policy) {
    if (policy <= 3) return 1;
    if (policy > 5) return 0;
#ifndef SD_TEST_LEGACY_CODECS
    if (__builtin_available(macOS 27.0, *)) return 1;
#endif
    return 0;
}

static inline compression_algorithm sd_apple_codec(uint32_t policy) {
    static const compression_algorithm codecs[] = {
        0, COMPRESSION_LZ4, COMPRESSION_LZFSE, COMPRESSION_LZBITMAP,
        (compression_algorithm)0xE05, (compression_algorithm)0xD05
    };
    return sd_host_supports_policy(policy) ? codecs[policy] : 0;
}

// One allocation per active lane. The caller serializes reuse. None of the
// borrowed slices can alias each other or the request's input/output buffer.
typedef struct {
    uint8_t *workspace, *packed, *plain, *check;
    size_t workspace_bytes, block_bytes;
} SDImageBuffers;

static inline int sd_buffers_create(SDImageBuffers *b, size_t size, uint32_t policy) {
    if (!b || size < 4096 || size > 131072 || (size & (size - 1)) || !sd_host_supports_policy(policy)) return EINVAL;
    size_t need = policy ? 32 : 16;
    if (policy) {
        compression_algorithm algorithm = sd_apple_codec(policy);
        size_t x = compression_encode_scratch_buffer_size(algorithm);
        size_t y = compression_decode_scratch_buffer_size(algorithm);
        if (need < x) need = x;
        if (need < y) need = y;
    }
    if (need > SIZE_MAX - (3 * size + 48)) return EOVERFLOW;
    size_t aligned = (need + 15) & ~(size_t)15;
    uint8_t *memory = calloc(1, aligned + 3 * size + 32);
    if (!memory) return ENOMEM;
    *b = (SDImageBuffers){
        .workspace = memory, .workspace_bytes = aligned, .block_bytes = size,
        .packed = memory + aligned, .plain = memory + aligned + size,
        .check = memory + aligned + 2 * size + 16
    };
    return 0;
}

static inline void sd_buffers_destroy(SDImageBuffers *b) {
    free(b->workspace);
    *b = (SDImageBuffers){0};
}

static inline int32_t sd_buffered_read(SDImageBuffers *b, uint64_t context, uint64_t capacity,
        uint64_t size, uint64_t off, uint8_t *dst, size_t length, uint32_t policy) {
    if (!b || !b->workspace || b->block_bytes != size) return 0;
    return sd_image_read_reuse(context, capacity, size, off, dst, length, policy,
                               b->workspace, b->workspace_bytes, b->packed, size, b->plain, size + 1);
}

static inline int32_t sd_buffered_write(SDImageBuffers *b, uint64_t context, uint64_t capacity,
        uint64_t size, uint64_t off, const uint8_t *src, size_t length, uint32_t policy) {
    if (!b || !b->workspace || b->block_bytes != size) return 0;
    return sd_image_write_reuse(context, capacity, size, off, src, length, policy,
                                b->workspace, b->workspace_bytes, b->packed, size,
                                b->plain, size + 1, b->check, size + 1);
}

#endif
