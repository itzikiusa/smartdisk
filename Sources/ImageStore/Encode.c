// Compress independent full blocks concurrently on large-block volumes. SQLite,
// block identity, rollback, error reporting and all barriers stay on the
// calling thread. Nothing can be acknowledged before every lane completes.
#include "Internal.h"
#include <CommonCrypto/CommonDigest.h>
#include <dispatch/dispatch.h>

typedef struct {
    SDCallback callback;
    SDImageBuffers *buffers;
    const uint8_t *input;
    SDHash digest;
    size_t length;
    uint32_t policy;
    bool received, ok, fallback;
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
    if (length) CC_SHA256(data, (CC_LONG)length, job->digest.bytes);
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

static void encode_one(void *jobs, size_t i) {
    Encoder *job = (Encoder *)jobs + i;
    size_t size = job->buffers->block_bytes;
    job->ok = sd_buffered_write(job->buffers, (uintptr_t)job, size, size, 0,
                                job->input, size, job->policy) == 1 && job->received;
}

static int serial(SDImageStore *s, uint64_t off, const uint8_t *src, size_t length) {
    return sd_buffered_write(&s->buffers, (uintptr_t)s, s->config.capacity, s->config.block_size,
                             off, src, length, s->config.policy);
}

int sdi_encode_request(SDImageStore *s, uint64_t off, const uint8_t *src, size_t length) {
    size_t size = s->config.block_size;
    // Keep codec parallelism identical when comparing sharing on and off.
    if (!s->config.policy || size < 32768 || length < 2 * size)
        return serial(s, off, src, length);
    size_t prefix = (size - off % size) % size;
    if (length - prefix < 2 * size) return serial(s, off, src, length);
    if (prefix && serial(s, off, src, prefix) != 1) return 0;
    off += prefix;
    src += prefix;
    length -= prefix;
    while (length >= 2 * size) {
        size_t lanes = length / size;
        if (lanes > SD_LANES) lanes = SD_LANES;
        Encoder jobs[SD_LANES];
        for (size_t i = 0; i < lanes; i++) {
            SDImageBuffers *b = i ? &s->parallel[i - 1] : &s->buffers;
            if (!b->workspace && sd_buffers_create(b, size, s->config.policy))
                return serial(s, off, src, length);
            jobs[i] = (Encoder){.callback = {SD_ENCODER}, .buffers = b, .input = src + i * size,
                                .policy = s->config.policy};
        }
        dispatch_apply_f(lanes, DISPATCH_APPLY_AUTO, jobs, encode_one);
        for (size_t i = 0; i < lanes; i++) s->counters.encoding_fallbacks += jobs[i].fallback;
        for (size_t i = 0; i < lanes; i++) {
            const Encoder *job = &jobs[i];
            const uint8_t *payload = job->length == size ? job->input : job->buffers->packed;
            if (!job->ok || !sdi_save_block(s, off / size + i, payload, job->length, &job->digest))
                return 0;
        }
        off += lanes * size;
        src += lanes * size;
        length -= lanes * size;
    }
    return length ? serial(s, off, src, length) : 1;
}
