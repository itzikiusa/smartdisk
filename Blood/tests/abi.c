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

#include <assert.h>
#include <compression.h>
#include <dlfcn.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

enum { slots = 8, maximum = 131072 };
typedef struct {
    uint8_t data[maximum];
    size_t used;
} Block;
typedef struct {
    Block block[slots];
    size_t size, gets, puts;
    int fetch_error, store_error;
} Memory;

static Memory disk;
static uint8_t model[slots * maximum], transfer[slots * maximum], output[slots * maximum + 1];
static const uint64_t context = 42;
static uint32_t state = 1;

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
} Probe;
static Probe probe;

static void track_scratch(void *scratch) {
    assert(scratch && (uintptr_t)scratch % _Alignof(max_align_t) == 0);
    if (!probe.scratch) probe.scratch = (uintptr_t)scratch;
    assert(probe.scratch == (uintptr_t)scratch);
}

size_t compression_encode_buffer(uint8_t *dst, size_t cap, const uint8_t *src, size_t n,
                                 void *scratch, compression_algorithm codec) {
    if (probe.active) {
        track_scratch(scratch);
        probe.encodes++;
    }
    return apple_encode(dst, cap, src, n, scratch, codec);
}

size_t compression_decode_buffer(uint8_t *dst, size_t cap, const uint8_t *src, size_t n,
                                 void *scratch, compression_algorithm codec) {
    size_t decoded = apple_decode(dst, cap, src, n, scratch, codec);
    if (probe.active) {
        track_scratch(scratch);
        assert(cap == disk.size + 1 && decoded == disk.size);
        if (++probe.decodes == probe.inject_at) {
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

static void compare(uint32_t policy, size_t at, size_t length) {
    memset(output, 0xCC, length + 1);
    ok(engine_read(context, slots * disk.size, disk.size, at, output, length, policy));
    assert(!memcmp(model + at, output, length));
    assert(output[length] == 0xCC);
}

static void update(uint32_t policy, size_t at, size_t length) {
    ok(engine_write(context, slots * disk.size, disk.size, at, transfer, length, policy));
    memcpy(model + at, transfer, length);
    compare(policy, at, length);
}

static void roundtrip_guard(uint32_t policy) {
    size_t size = disk.size, capacity = size * slots;
    probe = (Probe){.active = 1};
    ok(engine_write(context, capacity, size, 0, transfer, 2 * size, policy));
    assert(probe.encodes == 2 && probe.decodes == 2);
    probe = (Probe){.active = 1};
    compare(policy, 0, 2 * size);
    assert(probe.encodes == 0 && probe.decodes == 2);

    // A partial write decodes the old content first. Corrupt only the
    // subsequent verification decode and require zero storage callbacks.
    size_t before = disk.puts;
    memset(transfer, 'z', size);
    for (int partial = 0; partial < 2; partial++) {
        for (enum Fault fault = wrong_byte; fault <= failed_decode; fault++) {
            probe = (Probe){.active = 1, .inject_at = 1u + partial, .fault = fault};
            rejected(engine_write(context, capacity, size, 0, transfer, partial ? 1 : size, policy));
            assert(probe.encodes == 1 && probe.decodes == probe.inject_at);
            assert(disk.puts == before);
            probe.active = 0;
            compare(policy, 0, size);
        }
    }
}

static void exercise(size_t size, uint32_t policy) {
    memset(&disk, 0, sizeof disk);
    disk.size = size;
    size_t capacity = slots * size;
    memset(model, 0, capacity);
    compare(policy, 0, capacity);
    memset(transfer, 'a', capacity);
    const compression_algorithm algorithms[] = { 0, COMPRESSION_LZ4, COMPRESSION_LZFSE, COMPRESSION_LZBITMAP };
    size_t before = disk.gets;
    update(policy, 0, capacity);
    assert(disk.gets == before + slots); // only compare() should fetch
    assert(disk.block[0].used > 0);
    assert(policy ? disk.block[0].used < size : disk.block[0].used == size);

    // Verify stored format independently against the public Apple codec.
    if (policy) {
        assert(compression_decode_buffer(output, size + 1, disk.block[0].data, disk.block[0].used,
                                         NULL, algorithms[policy]) == size);
        assert(!memcmp(output, transfer, size));
        roundtrip_guard(policy);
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
    for (size_t iteration = 0; iteration < 80; iteration++) {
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
    rejected(engine_read(context, capacity, size, 0, output, 1, 4));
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
    if (policy) {
        memset(transfer, 'v', size + 1);
        disk.block[0].used = compression_encode_buffer(disk.block[0].data, size, transfer,
                                                       size + 1, NULL, algorithms[policy]);
        assert(disk.block[0].used && disk.block[0].used < size);
        rejected(engine_read(context, capacity, size, 0, output, 1, policy));
    }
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
    for (uint32_t policy = 0; policy <= 3; policy++) {
        pthread_t tid;
        assert(pthread_create(&tid, NULL, worker, &policy) == 0);
        assert(pthread_join(tid, NULL) == 0);
    }
    puts(ENGINE_NAME " C ABI tests passed (4 policies, 6 block sizes, 3840 randomized writes, 288 injected codec errors).");
    return 0;
}
