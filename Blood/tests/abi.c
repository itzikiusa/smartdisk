// Exercise the same native interface and Apple codecs that serve mounted images.
// The backing store is disposable in-memory data, never an attached disk.
#include "../../Sources/ImageStore/EngineBuffers.h"
#ifdef SD_RUST_ENGINE
#define CHECK_TRAP() ((void)0)
#define ENGINE_NAME "Rust"
#else
#include "smartblocks.h"
#define CHECK_TRAP() assert(blood_last_trap_code() == 0)
#define ENGINE_NAME "Blood"
#endif

#include <CommonCrypto/CommonDigest.h>
#include <assert.h>
#include <compression.h>
#include <dlfcn.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

enum { slots = 8, maximum = 131072, digest_bytes = CC_SHA256_DIGEST_LENGTH };
// Numeric IDs keep this probe buildable with SDKs predating macOS 27.
static const compression_algorithm algorithms[] = {
    0, COMPRESSION_LZ4, COMPRESSION_LZFSE, COMPRESSION_LZBITMAP,
    (compression_algorithm)0xE05, (compression_algorithm)0xD05
};
static unsigned legacy_queries, new_queries;
static int force_unavailable;

int32_t sd_policy_available(uint32_t policy) {
    if (policy <= 3) { legacy_queries++; return 1; }
    if (policy > 5) return 0;
    new_queries++;
    if (force_unavailable) return 0;
    if (__builtin_available(macOS 27.0, *)) return 1;
    return 0;
}

typedef struct {
    uint8_t data[maximum];
    size_t used;
} Block;
typedef struct {
    Block block[slots];
    size_t size, gets, puts;
    int fetch_error, store_error, reject_original;
    size_t originals;
} Memory;

static Memory disk;
static uint8_t model[slots * maximum], transfer[slots * maximum], output[slots * maximum + 1];
static const uint64_t context = 42;
static uint32_t state = 1;
static unsigned injected, tampered, randomized;

// The executable interposes Apple's entry points only in this ABI test.
// Forward to libcompression, then optionally spoil a successful decode.
typedef size_t (*Codec)(uint8_t *, size_t, const uint8_t *, size_t, void *, compression_algorithm);
static Codec apple_encode, apple_decode;
enum Fault { clean, wrong_byte, short_decode, overlong_decode, failed_decode };
typedef struct {
    int active;
    unsigned encodes, decodes, inject_at;
    enum Fault fault;
    uintptr_t scratch;
    size_t forced_encoding;
} Probe;
static Probe probe;

static void track_scratch(void *scratch) {
    assert(scratch && (uintptr_t)scratch % _Alignof(max_align_t) == 0);
    if (!probe.scratch) probe.scratch = (uintptr_t)scratch;
    assert(probe.scratch == (uintptr_t)scratch);
}

size_t compression_encode_buffer(uint8_t *dst, size_t cap, const uint8_t *src, size_t n,
                                 void *scratch, compression_algorithm codec) {
    assert(!force_unavailable);
    if (probe.active) {
        track_scratch(scratch);
        probe.encodes++;
    }
    size_t encoded = apple_encode(dst, cap, src, n, scratch, codec);
    if (probe.active && probe.forced_encoding) {
        assert(cap == disk.size && probe.forced_encoding < cap);
        return probe.forced_encoding;
    }
    return encoded;
}

size_t compression_decode_buffer(uint8_t *dst, size_t cap, const uint8_t *src, size_t n,
                                 void *scratch, compression_algorithm codec) {
    assert(!force_unavailable);
    size_t decoded = apple_decode(dst, cap, src, n, scratch, codec);
    if (probe.active) {
        track_scratch(scratch);
        assert(cap == disk.size + 1 && decoded == disk.size);
        if (++probe.decodes == probe.inject_at) {
            injected++;
            switch (probe.fault) {
                case wrong_byte: dst[decoded - 1] ^= 1; break;
                case short_decode: return decoded - 1;
                case overlong_decode: return decoded + 1;
                case failed_decode: return 0;
                case clean: break;
            }
        }
    }
    return decoded;
}

static uint32_t next(void) {
    state ^= state << 13;
    state ^= state >> 17;
    state ^= state << 5;
    return state;
}

int32_t sd_fetch_block(uint64_t ctx, uint64_t slot, uint8_t *dst, size_t size) {
    assert(ctx == context && slot < slots && size == disk.size && dst);
    disk.gets++;
    if (disk.fetch_error) return disk.fetch_error;
    Block *block = &disk.block[slot];
    memcpy(dst, block->data, block->used);
    return (int32_t)block->used;
}

int32_t sd_store_block(uint64_t ctx, uint64_t slot, const uint8_t *src, size_t count) {
    assert(ctx == context && slot < slots && count <= disk.size);
    disk.puts++;
    if (disk.store_error) return 0;
    Block *block = &disk.block[slot];
    if (count) memcpy(block->data, src, count);
    block->used = count;
    return 1;
}

int32_t sd_store_original(uint64_t ctx, uint64_t slot, const uint8_t *src, size_t count) {
    assert(ctx == context && slot < slots && src && count == disk.size);
    disk.originals++;
    if (disk.reject_original) return 0;
    return sd_store_block(ctx, slot, src, count);
}

static void ok(int32_t rc) {
    CHECK_TRAP();
    assert(rc == 1);
}

static void rejected(int32_t rc) {
    CHECK_TRAP();
    assert(rc == 0);
}

static SDImageBuffers buffers;
static int reuse;

static int32_t engine_read(uint64_t ctx, uint64_t capacity, uint64_t size, uint64_t at,
                           uint8_t *dst, size_t length, uint32_t policy) {
    if (reuse) return sd_buffered_read(&buffers, ctx, capacity, size, at, dst, length, policy);
    return sd_image_read(ctx, capacity, size, at, dst, length, policy);
}

static int32_t engine_write(uint64_t ctx, uint64_t capacity, uint64_t size, uint64_t at,
                            const uint8_t *src, size_t length, uint32_t policy) {
    if (reuse) return sd_buffered_write(&buffers, ctx, capacity, size, at, src, length, policy);
    return sd_image_write(ctx, capacity, size, at, src, length, policy);
}

// Always exercise pre-27 behavior, including on current macOS. Call the
// exported functions directly so rejection cannot come from host wrappers.
static void unavailable_guard(void) {
    const size_t size = 4096;
    disk.size = size;
    SDImageBuffers b = {0};
    assert(!sd_buffers_create(&b, size, 1));
    force_unavailable = 1;
    for (uint32_t policy = 4; policy <= 5; policy++) {
        unsigned queries = new_queries;
        output[0] = 0xcc;
        rejected(sd_image_read(context, size, size, 0, output, 1, policy));
        rejected(sd_image_write(context, size, size, 0, transfer, 1, policy));
        rejected(sd_image_read_reuse(context, size, size, 0, output, 1, policy,
                                      b.workspace, b.workspace_bytes, b.packed, size, b.plain, size + 1));
        rejected(sd_image_write_reuse(context, size, size, 0, transfer, 1, policy,
                                       b.workspace, b.workspace_bytes, b.packed, size, b.plain, size + 1,
                                       b.check, size + 1));
        rejected(sd_image_read(context, size, size, size, NULL, 0, policy));
        rejected(sd_image_write(context, size, size, size, NULL, 0, policy));
        assert(new_queries == queries + 6);
        assert(output[0] == 0xcc && !disk.gets && !disk.puts);
    }
    force_unavailable = 0;
    sd_buffers_destroy(&b);
}

static void compare(uint32_t policy, size_t at, size_t length) {
    memset(output, 0xCC, length + 1);
    ok(engine_read(context, slots * disk.size, disk.size, at, output, length, policy));
    assert(!memcmp(model + at, output, length));
    assert(output[length] == 0xCC);
}

// Independently reconstruct the SmartDisk/3 size decision and trailer.
static void check_record(uint32_t policy, size_t slot) {
    size_t size = disk.size;
    const Block *record = &disk.block[slot];
    const uint8_t *plain = model + slot * size;
    if (plain[0] == 0 && !memcmp(plain, plain + 1, size - 1)) {
        assert(record->used == 0);
        return;
    }
    size_t n = policy ? apple_encode(output, size, plain, size, NULL, algorithms[policy]) : 0;
    if (!n || n + digest_bytes >= size) {
        assert(record->used == size && !memcmp(record->data, plain, size));
        return;
    }
    assert(record->used == n + digest_bytes);
    assert(apple_decode(output, size + 1, record->data, n, NULL, algorithms[policy]) == size);
    assert(!memcmp(output, plain, size));
    uint8_t digest[digest_bytes];
    assert(CC_SHA256(plain, (CC_LONG)size, digest) == digest);
    assert(!memcmp(record->data + n, digest, digest_bytes));
}

static void update(uint32_t policy, size_t at, size_t length) {
    memcpy(model + at, transfer, length);
    ok(engine_write(context, slots * disk.size, disk.size, at, transfer, length, policy));
    assert(!memcmp(model + at, transfer, length));
    compare(policy, at, length);
    for (size_t slot = at / disk.size; length && slot * disk.size < at + length; slot++)
        check_record(policy, slot);
}

static void roundtrip_guard(uint32_t policy) {
    size_t size = disk.size, capacity = size * slots;
    probe = (Probe){.active = 1};
    ok(engine_write(context, capacity, size, 0, transfer, 2 * size, policy));
    assert(probe.encodes == 2 && probe.decodes == 2);
    probe = (Probe){.active = 1};
    compare(policy, 0, 2 * size);
    assert(probe.encodes == 0 && probe.decodes == 2);

    size_t before = disk.puts;
    memset(transfer, 'z', size);
    // The injected byte error is in the last byte. A one-byte read or
    // overwrite at the start must still verify the complete old block.
    for (enum Fault fault = wrong_byte; fault <= failed_decode; fault++) {
        probe = (Probe){.active = 1, .inject_at = 1, .fault = fault};
        output[0] = 0xcc;
        rejected(engine_read(context, capacity, size, 0, output, 1, policy));
        assert(output[0] == 0xcc && probe.decodes == 1 && !probe.encodes);
        probe = (Probe){.active = 1, .inject_at = 1, .fault = fault};
        rejected(engine_write(context, capacity, size, 0, transfer, 1, policy));
        assert(probe.decodes == 1 && !probe.encodes && disk.puts == before);
        probe.active = 0;
        compare(policy, 0, size);
    }
    // A damaged stored value must never reach the compression fallback.
    assert(!disk.originals);
    // Corrupt the verification decode of a *new* candidate. Accept only
    // the original bytes, including both edges of a merged partial block.
    Block saved = disk.block[0];
    for (int partial = 0; partial < 2; partial++) {
        for (enum Fault fault = wrong_byte; fault <= failed_decode; fault++) {
            size_t originals = disk.originals, offset = partial ? size / 2 : 0;
            disk.reject_original = 1;
            probe = (Probe){.active = 1, .inject_at = 1u + partial, .fault = fault};
            rejected(engine_write(context, capacity, size, offset, transfer, partial ? 1 : size, policy));
            assert(probe.encodes == 1 && probe.decodes == probe.inject_at);
            assert(disk.puts == before && disk.originals == originals + 1);
            probe.active = 0;
            compare(policy, 0, size);

            disk.reject_original = 0;
            probe = (Probe){.active = 1, .inject_at = 1u + partial, .fault = fault};
            ok(engine_write(context, capacity, size, offset, transfer, partial ? 1 : size, policy));
            assert(probe.encodes == 1 && probe.decodes == probe.inject_at);
            assert(disk.originals == originals + 2 && disk.puts == before + 1);
            before++;
            probe.active = 0;
            memcpy(model + offset, transfer, partial ? 1 : size);
            assert(disk.block[0].used == size && !memcmp(disk.block[0].data, model, size));
            compare(policy, 0, size);
            disk.block[0] = saved;
            memset(model, 'a', size);
            compare(policy, 0, size);
        }
    }
}

static void reject_record(uint32_t policy) {
    size_t size = disk.size, capacity = slots * size, before = disk.puts;
    memset(output, 0xcc, size + 1);
    rejected(engine_read(context, capacity, size, 0, output, size, policy));
    for (size_t i = 0; i <= size; i++) assert(output[i] == 0xcc);
    rejected(engine_write(context, capacity, size, 0, transfer, 1, policy));
    assert(disk.puts == before);
}

static void record_guard(uint32_t policy) {
    Block *record = &disk.block[0];
    const size_t size = disk.size;
    assert(record->used > digest_bytes && record->used < size);
    const size_t n = record->used - digest_bytes;
    for (size_t i = 0; i < digest_bytes; i++) {
        record->data[n+i] ^= 1;
        tampered++;
        reject_record(policy);
        record->data[n+i] ^= 1;
    }
    // A missing trailer or a digest without an encoded prefix is invalid.
    record->used = n;
    reject_record(policy);
    record->used = digest_bytes;
    reject_record(policy);
    record->used = n + digest_bytes;
    compare(policy, 0, size);
}

static void length_guard(uint32_t policy) {
    Block *record = &disk.block[0];
    size_t size = disk.size;
    memset(transfer, 'v', size + 1);
    for (size_t length = size - 1; length <= size + 1; length += 2) {
        size_t n = apple_encode(record->data, size, transfer, length, NULL, algorithms[policy]);
        assert(n && n + digest_bytes < size);
        // Even an oversized stream with a checksum matching its first
        // block must be rejected. The spare byte exposes the excess.
        assert(CC_SHA256(transfer, (CC_LONG)size, record->data + n));
        record->used = n + digest_bytes;
        reject_record(policy);
    }

    // A compressed stream that ties or loses after the trailer must be
    // stored as unmodified raw bytes. Neither case needs a decode.
    for (size_t extra = 0; extra <= 1; extra++) {
        probe = (Probe){.active = 1, .forced_encoding = size - digest_bytes + extra};
        ok(engine_write(context, slots * size, size, 0, transfer, size, policy));
        assert(probe.encodes == 1 && !probe.decodes);
        assert(record->used == size && !memcmp(record->data, transfer, size));
        probe.active = 0;
    }
}

static void exercise(size_t size, uint32_t policy) {
    unsigned old_queries = legacy_queries;
    memset(&disk, 0, sizeof disk);
    disk.size = size;
    size_t capacity = slots * size;
    memset(model, 0, capacity);
    compare(policy, 0, capacity);
    memset(transfer, 'a', capacity);
    size_t before = disk.gets;
    update(policy, 0, capacity);
    assert(disk.gets == before + slots); // only compare() should fetch
    assert(disk.block[0].used > 0);
    assert(policy ? disk.block[0].used < size : disk.block[0].used == size);

    if (policy) {
        roundtrip_guard(policy);
        record_guard(policy);
    }

    // Unaligned update spanning preserved prefix, full interior and preserved suffix.
    memset(transfer, 'b', size + 15);
    update(policy, size - 1, size + 15);
    compare(policy, 0, capacity);
    for (size_t i = 0; i < size; i++) transfer[i] = (uint8_t)next();
    update(policy, 0, size);
    assert(disk.block[0].used == size); // no expansion of incompressible blocks
    memset(transfer, 0, capacity);
    update(policy, 0, capacity);
    for (size_t i = 0; i < slots; i++) assert(disk.block[i].used == 0);
    transfer[0] = 1;
    update(policy, capacity - 1, 1);
    compare(policy, 0, capacity);
    transfer[0] = 0;
    update(policy, capacity - 1, 1);
    assert(disk.block[slots - 1].used == 0);

    // Check overlapping reads and writes against an independent byte array.
    const size_t edits = 80;
    for (size_t iteration = 0; iteration < edits; iteration++) {
        randomized++;
        size_t at = next() % capacity;
        size_t length = next() % (2 * size + 1);
        if (length > capacity - at) length = capacity - at;
        if (iteration % 3 == 0) {
            for (size_t i = 0; i < length; i++) transfer[i] = (uint8_t)next();
        } else {
            memset(transfer, iteration % 3 == 1 ? 0 : (int)iteration, length);
        }
        update(policy, at, length);
        compare(policy, 0, capacity);
    }
    size_t gets = disk.gets, puts = disk.puts;
    ok(engine_read(context, capacity, size, capacity, NULL, 0, policy));
    ok(engine_write(context, capacity, size, capacity, NULL, 0, policy));
    rejected(engine_write(context, capacity, size, capacity, transfer, 1, policy));
    rejected(engine_read(context, capacity, size, UINT64_MAX, output, 1, policy));
    rejected(engine_read(context, capacity, size, 0, output, 1, 6));
    rejected(engine_write(context, capacity, size, 0, transfer, 1, UINT32_MAX));
    rejected(engine_write(context, capacity, 0, 0, transfer, 1, policy));
    assert(disk.gets == gets && disk.puts == puts);
    disk.fetch_error = -1;
    rejected(engine_read(context, capacity, size, 0, output, 1, policy));
    rejected(engine_write(context, capacity, size, 0, transfer, 1, policy));
    assert(disk.puts == puts);
    disk.fetch_error = (int)size + 1;
    rejected(engine_read(context, capacity, size, 0, output, 1, policy));
    disk.fetch_error = 0;
    disk.store_error = 1;
    rejected(engine_write(context, capacity, size, 0, transfer, size, policy));
    disk.store_error = 0;
    disk.block[0].used = 1;
    rejected(engine_read(context, capacity, size, 0, output, 1, policy));
    if (policy) length_guard(policy);
    assert(legacy_queries == old_queries);
}

// The transport invokes the exported runtime from a native worker thread.
// Run sequentially under each policy to check thread exit and re-entry too.
static void *worker(void *ptr) {
    uint32_t policy = *(const uint32_t *)ptr;
    for (size_t size = 4096; size <= maximum; size *= 2) {
        // Give each allocation strategy exactly the same seeded edits.
        uint32_t seed = state;
        reuse = 0;
        exercise(size, policy);
        state = seed;
        assert(!sd_buffers_create(&buffers, size, policy));
        reuse = 1;
        exercise(size, policy);
        rejected(sd_image_read_reuse(context, size, size, 0, output, 1, policy, buffers.workspace, 1,
                                     buffers.packed, size, buffers.plain, size + 1));
        rejected(sd_image_write_reuse(context, size, size, 0, transfer, 1, policy, buffers.workspace,
                                      buffers.workspace_bytes, buffers.packed, size, buffers.plain,
                                      size + 1, buffers.check, size));
        sd_buffers_destroy(&buffers);
    }
    return NULL;
}

int main(void) {
    apple_encode = (Codec)dlsym(RTLD_NEXT, "compression_encode_buffer");
    apple_decode = (Codec)dlsym(RTLD_NEXT, "compression_decode_buffer");
    assert(apple_encode && apple_decode);
    assert(apple_encode != compression_encode_buffer && apple_decode != compression_decode_buffer);
    unavailable_guard();
    unsigned policies = 0;
    for (uint32_t policy = 0; policy <= 5; policy++) {
        if (policy >= 4 && !sd_policy_available(policy)) continue;
        policies++;
        pthread_t tid;
        assert(pthread_create(&tid, NULL, worker, &policy) == 0);
        assert(pthread_join(tid, NULL) == 0);
    }
    // Keep the original four-policy coverage independently enforced.
    assert(policies == 4 || policies == 6);
    assert(randomized == policies * 6u * 2u * 80u);
    assert(injected == (policies - 1) * 6u * 2u * 24u);
    assert(tampered == (policies - 1) * 6u * 2u * 32u);
    printf(ENGINE_NAME " C ABI tests passed (%u policies, 6 block sizes, %u randomized writes, "
           "%u injected decoder errors, %u digest tamper cases).\n", policies, randomized, injected, tampered);
    return 0;
}
