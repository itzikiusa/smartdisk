// Reproduce a new codec candidate that cannot be decoded. The real regression
// involved a 1 MiB write split over eight 128 KiB blocks. No project binaries
// are needed. Interpose only in this standalone executable.
#include "Internal.h"
#include <assert.h>
#include <dlfcn.h>
#include <stdio.h>
#include <string.h>

enum { BLOCK = 128 * 1024, REQUEST = 8 * BLOCK };
static uint8_t input[REQUEST], expected[REQUEST], actual[REQUEST];
typedef size_t (*Decode)(uint8_t *, size_t, const uint8_t *, size_t, void *, compression_algorithm);
static Decode apple_decode;
// Changed only between synchronous requests, never while lanes are running.
static enum { PASS, ZERO_LENGTH, BAD_BYTES } fault;
static uint8_t selected;

size_t compression_decode_buffer(uint8_t *dst, size_t cap, const uint8_t *src, size_t n,
                                 void *scratch, compression_algorithm codec) {
    size_t length = apple_decode(dst, cap, src, n, scratch, codec);
    if (fault && length == BLOCK && dst[BLOCK / 2] == selected) {
        if (fault == ZERO_LENGTH) return 0;
        dst[BLOCK - 1] ^= 1;
    }
    return length;
}

static SDImageStore *reopen(SDImageStore *s, const char *file) {
    fault = PASS;
    assert(!sdi_sync(s) && !sdi_checkpoint(s) && !sdi_close(s));
    assert(!sdi_open(file, &s) && !sdi_verify(s));
    memset(actual, 0, REQUEST);
    assert(!sdi_read(s, 0, actual, REQUEST) && !memcmp(actual, expected, REQUEST));
    return s;
}

static void exercise(unsigned policy, unsigned shared) {
    char file[64];
    snprintf(file, sizeof file, "fallback-%u-%u.sdb", policy, shared);
    SDImageConfig config = {REQUEST, BLOCK, policy, shared, 2};
    SDImageStore *s = NULL;
    assert(!sdi_create(file, config, &s));
    memset(expected, 'a', REQUEST);
    assert(!sdi_write(s, 0, expected, REQUEST));
    s = reopen(s, file);

    // Each lane and batch position fails in turn, then two duplicate originals
    // in distinct batches. All other blocks should stay compressed.
    for (unsigned test = 0; test < 9; test++) {
        for (unsigned i = 0; i < 8; i++)
            memset(input + i * BLOCK, 'A' + i, BLOCK);
        selected = (uint8_t)('A' + test % 8);
        if (test == 8) memset(input + 5 * BLOCK, selected, BLOCK);
        fault = test % 2 ? BAD_BYTES : ZERO_LENGTH;
        assert(!sdi_write(s, 0, input, REQUEST));
        SDImageCounters c = sdi_counters(s);
        assert(c.encoding_fallbacks == (test == 8 ? 2 : 1) && !c.errors);
        memcpy(expected, input, REQUEST);
        s = reopen(s, file);
        SDISharing tally;
        assert(!sdi_sharing(s, &tally) && tally.slots == 8);
        unsigned raw = test == 8 && !shared ? 2 : 1;
        assert(tally.objects == (test == 8 && shared ? 7 : 8));
        assert(tally.stored_bytes >= raw * BLOCK && tally.stored_bytes < (raw + 1) * BLOCK);
    }

    // A one-byte edit must preserve both sides of the decoded prior block.
    selected = 'q';
    fault = ZERO_LENGTH;
    const uint64_t pos = 2 * BLOCK + BLOCK / 2;
    assert(!sdi_write(s, pos, &selected, 1));
    assert(sdi_counters(s).encoding_fallbacks == 1 && !sdi_counters(s).errors);
    expected[pos] = selected;
    s = reopen(s, file);

    // Decoding an existing stream still fails closed, even for a one-byte
    // update that could otherwise appear to succeed.
    selected = expected[BLOCK + BLOCK / 2];
    fault = BAD_BYTES;
    actual[0] = 0xf1;
    assert(sdi_read(s, BLOCK, actual, 1) && actual[0] == 0xf1);
    assert(sdi_write(s, BLOCK, input, 1));
    assert(!sdi_counters(s).encoding_fallbacks && sdi_counters(s).errors == 2);
    s = reopen(s, file);

    // Reject storage of a fallback after earlier slots have changed. The
    // enclosing request must roll back, with a persistent first failure.
    assert(!sdi_exec(s->db, "CREATE TEMP TRIGGER stop_original BEFORE INSERT ON blocks "
                     "WHEN new.slot=6 BEGIN SELECT RAISE(ABORT,'test'); END"));
    selected = 'z';
    memset(input, 'x', REQUEST);
    memset(input + 6 * BLOCK, selected, BLOCK);
    fault = ZERO_LENGTH;
    assert(sdi_write(s, 0, input, REQUEST));
    SDImageCounters c = sdi_counters(s);
    assert(c.encoding_fallbacks == 1 && c.errors == 1 && !c.fatal_error);
    assert(c.first_operation == SDI_WRITE && c.first_stage == SDI_SQL && c.first_length == REQUEST);
    s = reopen(s, file);
    assert(!sdi_close(s));
}

int main(void) {
    apple_decode = (Decode)dlsym(RTLD_NEXT, "compression_decode_buffer");
    assert(apple_decode && apple_decode != compression_decode_buffer);
    unsigned total = 0;
    for (unsigned codec = 1; codec <= 5; codec++) {
        if (!sd_policy_available(codec)) continue;
        for (unsigned shared = 0; shared <= 1; shared++) {
            exercise(codec, shared);
            total++;
        }
    }
    printf("Verified failed-encoding recovery in %u configurations (%u reopens).\n", total, 13 * total);
}
