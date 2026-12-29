// Compress independent full blocks concurrently on large-block volumes. SQLite,
// block identity, rollback, error reporting and all barriers stay on the
// calling thread. Nothing can be acknowledged before every lane completes.
#include "Internal.h"
#include <CommonCrypto/CommonDigest.h>
#include <dispatch/dispatch.h>
#include <stdatomic.h>
#include <string.h>

typedef struct {
    SDCallback callback;
    SDImageBuffers *buffers;
    const uint8_t *input;
    SDHash digest;
    size_t length;
    uint32_t policy;
    uint64_t sample;
    int32_t candidate;
    bool received, ok, fallback, reused, corrupt;
} Encoder;

int32_t sd_store_block(uint64_t context, uint64_t slot, const uint8_t *data, size_t length) {
    SDCallback *target = (SDCallback *)(uintptr_t)context;
    if (!target) return 0;
    if (target->kind == SD_STORE)
        return sdi_save_block((SDImageStore *)target, slot, data, length, NULL);
    if (target->kind != SD_ENCODER) return 0;

    // A lane encodes a one-block image. The ABI may return only the unchanged
    // input, the caller's packed buffer or a hole. Never retain engine pointers.
    Encoder *job = (Encoder *)target;
    size_t size = job->buffers->block_bytes;
    if (slot || job->received || length > size) return 0;
    if (length && data != (length == size ? job->input : job->buffers->packed)) return 0;
    if (length && !CC_SHA256(data, (CC_LONG)length, job->digest.bytes)) return 0;
    job->received = true;
    job->length = length;
    return 1;
}

int32_t sd_store_original(uint64_t context, uint64_t slot, const uint8_t *data, size_t length) {
    SDCallback *target = (SDCallback *)(uintptr_t)context;
    if (!target || !data) return 0;
    if (target->kind == SD_ENCODER) {
        Encoder *job = (Encoder *)target;
        if (length != job->buffers->block_bytes || data != job->input) return 0;
        job->fallback = true;
    } else if (target->kind == SD_STORE) {
        SDImageStore *s = (SDImageStore *)target;
        if (length != s->config.block_size) return 0;
        s->counters.encoding_fallbacks++;
    } else return 0;
    return sd_store_block(context, slot, data, length);
}

// Bound each batch to one transport request. An unaligned request can
// touch one extra slot. Scratch for the two partial inputs follows the
// packed outputs. No input is ever modified in place.
enum { BATCH_BYTES = 1024 * 1024, BATCH_MAX = BATCH_BYTES / 32768 + 1, HINT_SLOTS = 131072 };

typedef struct {
    SDImageStore *store;
    size_t count;
    atomic_size_t next;
    void (*task)(void *);
    void *argument;
    Encoder jobs[BATCH_MAX];
} Batch;

// A cheap sample only suggests where to look. Collisions, overwritten slots
// and rolled-back writes are expected. No bytes or digests are cached here.
static uint64_t sample_block(const uint8_t *src, size_t size) {
    uint64_t value = 0;
    for (size_t i = 0; i < size; i += 512) {
        uint64_t part;
        memcpy(&part, src + i, sizeof part);
        value = (value ^ part) * 0x9e3779b97f4a7c15ULL;
    }
    return value ^ (value >> 32);
}

static void encode_one(SDImageBuffers *buffers, Encoder *job, uint8_t *payload) {
    if (job->candidate > 0) {
        // Check the stored and decoded hashes, then compare *every* byte.
        int match = sdi_compare_record(buffers, job->policy, payload, job->candidate,
                                       job->digest, job->input);
        if (match < 0) { job->corrupt = true; return; }
        if (match) {
            job->length = (size_t)job->candidate;
            job->reused = job->ok = true;
            return;
        }
    }
    SDImageBuffers output = *buffers;
    output.packed = payload;
    size_t size = output.block_bytes;
    job->buffers = &output;
    job->ok = sd_buffered_write(&output, (uintptr_t)job, size, size, 0,
                                job->input, size, job->policy) == 1 && job->received;
    job->buffers = NULL;
}

// Each worker owns a codec workspace and claims the next available block.
// Any independent transport checksum consumes one of these same lanes.
static void encode_worker(void *context, size_t lane) {
    Batch *batch = context;
    SDImageStore *s = batch->store;
    SDImageBuffers *buffers = lane ? &s->parallel[lane - 1] : &s->buffers;
    for (;;) {
        size_t i = atomic_fetch_add_explicit(&batch->next, 1, memory_order_relaxed);
        if (batch->task) {
            if (!i) { batch->task(batch->argument); continue; }
            i--;
        }
        if (i >= batch->count) break;
        encode_one(buffers, &batch->jobs[i], s->payloads + i * buffers->block_bytes);
    }
}

static int encode_batch(SDImageStore *s, uint64_t off, const uint8_t *src, size_t length,
                        void (*task)(void *), void *argument) {
    const size_t size = s->config.block_size, start = off % size;
    const size_t count = (start + length + size - 1) / size;
    if (!length || length > BATCH_BYTES || count > BATCH_MAX) return 0;
    Batch batch = {.store = s, .count = count, .task = task, .argument = argument};
    atomic_init(&batch.next, 0);
    size_t used = 0;
    for (size_t i = 0; i < count; i++) {
        size_t begin = i ? 0 : start;
        size_t n = size - begin;
        if (n > length - used) n = length - used;
        Encoder *job = &batch.jobs[i];
        job->callback.kind = SD_ENCODER;
        job->policy = s->config.policy;
        job->input = src + used;
        if (n != size) {
            uint8_t *staged = s->payloads + BATCH_BYTES + (i ? 2 : 1) * size;
            if (sd_buffered_read(&s->buffers, (uintptr_t)s, s->config.capacity, size,
                                 off - start + i * size, staged, size, job->policy) != 1)
                return 0;
            memcpy(staged + begin, job->input, n);
            job->input = staged;
        }
        used += n;
        if (s->hints) {
            job->sample = sample_block(job->input, size);
            SDReuseHint hint = s->hints[job->sample % HINT_SLOTS];
            if (job->sample && hint.sample == job->sample) {
                job->candidate = sdi_fetch_record(s, hint.slot, s->payloads + i * size, size, &job->digest);
                if (job->candidate < 0) return 0;
                if (job->candidate) s->counters.reuse_checks++;
            }
        }
    }
    size_t lanes = count + (task != NULL);
    if (lanes > SD_LANES) lanes = SD_LANES;
    dispatch_apply_f(lanes, DISPATCH_APPLY_AUTO, &batch, encode_worker);
    for (size_t i = 0; i < count; i++) {
        s->counters.encoding_fallbacks += batch.jobs[i].fallback;
        s->counters.reused_blocks += batch.jobs[i].reused;
    }
    for (size_t i = 0; i < count; i++) {
        const Encoder *job = &batch.jobs[i];
        if (job->corrupt) {
            s->callback_error = sdi_failure(s, SDI_INTEGRITY, EILSEQ);
            return 0;
        }
        uint64_t slot = off / size + i;
        const uint8_t *payload = job->length == size ? job->input : s->payloads + i * size;
        if (!job->ok || !sdi_save_block(s, slot, payload, job->length, &job->digest)) return 0;
        if (job->sample && job->length)
            s->hints[job->sample % HINT_SLOTS] = (SDReuseHint){job->sample, slot};
    }
    return 1;
}

static int serial(SDImageStore *s, uint64_t off, const uint8_t *src, size_t length) {
    return sd_buffered_write(&s->buffers, (uintptr_t)s, s->config.capacity, s->config.block_size,
                             off, src, length, s->config.policy);
}

int sdi_encode_request(SDImageStore *s, uint64_t off, const uint8_t *src, size_t length,
                       void (*task)(void *), void *argument) {
    size_t size = s->config.block_size;
    if (!s->config.policy || size < 32768 || length < 2 * size)
        return serial(s, off, src, length);
    // The Rust ABI borrows initialized slices, including the unused tail.
    if (!s->payloads) s->payloads = calloc(1, BATCH_BYTES + 3 * size);
    if (!s->payloads) return serial(s, off, src, length);
    if (s->config.shared && !s->hints) s->hints = calloc(HINT_SLOTS, sizeof *s->hints);
    for (size_t i = 0; i < SD_LANES - 1; i++) {
        SDImageBuffers *b = &s->parallel[i];
        if (!b->workspace && sd_buffers_create(b, size, s->config.policy))
            return serial(s, off, src, length);
    }
    while (length >= 2 * size) {
        size_t n = length > BATCH_BYTES ? BATCH_BYTES - off % size : length;
        if (!encode_batch(s, off, src, n, task, argument)) return 0;
        task = NULL;
        off += n;
        src += n;
        length -= n;
    }
    return length ? serial(s, off, src, length) : 1;
}
