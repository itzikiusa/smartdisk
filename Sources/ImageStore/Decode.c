// The store owner copies sealed records in slot order. Only validation
// and decoding run concurrently. The enclosing read waits for every lane.
#include "Internal.h"
#include <CommonCrypto/CommonDigest.h>
#include <dispatch/dispatch.h>
#include <string.h>

typedef struct {
    SDCallback callback;
    SDImageBuffers *buffers;
    const uint8_t *record;
    SDHash expected;
    int32_t encoded;
    size_t begin, count;
    uint8_t *output;
    uint32_t policy;
    bool received, verified, ok;
} Decoder;

int32_t sd_fetch_block(uint64_t context, uint64_t slot, uint8_t *dst, size_t capacity) {
    SDCallback *target = (SDCallback *)(uintptr_t)context;
    if (!target) return -1;
    if (target->kind == SD_STORE)
        return sdi_fetch_record((SDImageStore *)target, slot, dst, capacity, NULL);
    if (target->kind != SD_DECODER) return -1;

    // A lane exposes exactly one block, with its actual disk slot already
    // checked against its seal. This callback cannot load a second record.
    Decoder *job = (Decoder *)target;
    if (!job->verified || job->received || slot || !dst || job->encoded < 0 ||
        (size_t)job->encoded > capacity) return -1;
    if (job->encoded) memcpy(dst, job->record, (size_t)job->encoded);
    job->received = true;
    return job->encoded;
}

static void decode_one(void *context, size_t i) {
    Decoder *job = (Decoder *)context + i;
    SDImageBuffers *b = job->buffers;
    if (job->encoded) {
        uint8_t actual[CC_SHA256_DIGEST_LENGTH];
        if (!CC_SHA256(job->record, (CC_LONG)job->encoded, actual) ||
            memcmp(actual, job->expected.bytes, sizeof(actual))) return;
    }
    job->verified = true;
    // The normal engine path checks the full decoded block before copying
    // the requested portion. Each job owns a disjoint output range.
    job->ok = sd_buffered_read(b, (uintptr_t)job, b->block_bytes, b->block_bytes,
                               job->begin, job->output, job->count, job->policy) == 1 && job->received;
}

// A speculative match takes the same payload and decoded integrity path as a
// user read. The candidate record and the lane's buffers are disjoint.
int sdi_compare_record(SDImageBuffers *b, uint32_t policy, const uint8_t *record, int32_t length,
                       SDHash expected, const uint8_t *original) {
    Decoder job = {.callback = {SD_DECODER}, .buffers = b, .record = record, .encoded = length,
                   .expected = expected, .policy = policy, .output = b->check, .count = b->block_bytes};
    decode_one(&job, 0);
    if (!job.ok) return -1;
    return !memcmp(b->check, original, b->block_bytes);
}

int sdi_decode_request(SDImageStore *s, uint64_t off, uint8_t *dst, size_t length) {
    const size_t size = s->config.block_size;
    while (s->config.policy && size >= 32768 && length >= 2 * size) {
        // The public range check bounds this expression by the image capacity
        // plus one block. A batch can include two partial boundary blocks.
        size_t lanes = (off % size + length + size - 1) / size;
        if (lanes > SD_LANES) lanes = SD_LANES;
        for (size_t i = 1; i < lanes; i++) {
            SDImageBuffers *b = &s->parallel[i - 1];
            if (!b->workspace && sd_buffers_create(b, size, s->config.policy)) goto serial;
        }
        Decoder jobs[SD_LANES];
        for (size_t i = 0; i < lanes; i++) {
            SDImageBuffers *b = i ? &s->parallel[i - 1] : &s->buffers;
            size_t begin = off % size;
            size_t count = length < size - begin ? length : size - begin;
            jobs[i] = (Decoder){.callback = {SD_DECODER}, .buffers = b, .record = b->check, .begin = begin, .count = count,
                                .output = dst, .policy = s->config.policy};
            // The encoder's round-trip scratch is idle during a read. It keeps
            // a private copy valid after the SQLite statement has been reset.
            jobs[i].encoded = sdi_fetch_record(s, off / size, b->check, size, &jobs[i].expected);
            if (jobs[i].encoded < 0) return 0;
            dst += count;
            length -= count;
            off += count;
        }
        dispatch_apply_f(lanes, DISPATCH_APPLY_AUTO, jobs, decode_one);
        for (size_t i = 0; i < lanes; i++) {
            if (jobs[i].ok) continue;
            s->callback_error = jobs[i].verified ? sdi_failure(s, SDI_ENGINE, EIO)
                                                  : sdi_failure(s, SDI_INTEGRITY, EILSEQ);
            return 0;
        }
    }
serial:
    return length ? sd_buffered_read(&s->buffers, (uintptr_t)s, s->config.capacity, size,
                                     off, dst, length, s->config.policy) : 1;
}
