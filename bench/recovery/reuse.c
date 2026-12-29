// Exercise the untrusted block suggestions with full-image comparisons.
// All changes, including deliberate corruption, affect private fixtures.
#include "Internal.h"
#include <assert.h>
#include <dlfcn.h>
#include <stdio.h>
#include <string.h>

enum { COUNT = 8, MAX = COUNT * 131072, CAP = 3 * MAX };
static uint8_t input[CAP], model[CAP], output[CAP];
static unsigned comparisons, rejected, callbacks;
static bool reject_decode;
typedef size_t (*Decode)(uint8_t *, size_t, const uint8_t *, size_t, void *, compression_algorithm);
static Decode native_decode;

size_t compression_decode_buffer(uint8_t *dst, size_t cap, const uint8_t *src, size_t n,
                                 void *scratch, compression_algorithm codec) {
    size_t length = native_decode(dst, cap, src, n, scratch, codec);
    if (reject_decode && length && length <= cap) dst[length - 1] ^= 1;
    return length;
}

static void compare(SDImageStore *s) {
    size_t n = s->config.capacity;
    memset(output, 0xa5, n);
    assert(!sdi_read(s, 0, output, n) && !memcmp(model, output, n));
    comparisons++;
}

static void task(void *argument) {
    assert(argument == input);
    assert(input[0] == 'R' && input[CAP - 1] == 'R');
    callbacks++;
}

static void write_checked(SDImageStore *s, size_t offset, size_t n,
                          unsigned checks, unsigned matches) {
    SDImageCounters before = sdi_counters(s);
    assert(!sdi_write(s, offset, input, n));
    SDImageCounters after = sdi_counters(s);
    assert(after.reuse_checks == before.reuse_checks + (s->config.shared ? checks : 0));
    assert(after.reused_blocks == before.reused_blocks + (s->config.shared ? matches : 0));
    memcpy(model + offset, input, n);
    compare(s);
}

static void damage(SDImageStore *s, size_t offset, size_t n, const char *sql) {
    assert(!sdi_sync(s));
    SDImageCounters before = sdi_counters(s);
    assert(!sdi_exec(s->db, "SAVEPOINT damage"));
    if (sql) assert(!sdi_exec(s->db, sql) && sqlite3_changes(s->db) == 1);
    else reject_decode = true;
    assert(sdi_write(s, offset, input, n) == EILSEQ);
    reject_decode = false;
    SDImageCounters after = sdi_counters(s);
    assert(after.errors == before.errors + 1 && after.written_bytes == before.written_bytes);
    assert(!after.fatal_error && after.encoding_fallbacks == before.encoding_fallbacks);
    assert(s->failure.stage == SDI_INTEGRITY);
    assert(!sdi_exec(s->db, "ROLLBACK TO damage; RELEASE damage"));
    compare(s);
    rejected++;
}

static void exercise(unsigned codec, unsigned shared, size_t size) {
    size_t n = COUNT * size;
    char file[80];
    snprintf(file, sizeof file, "reuse-%u-%u-%zu.sdb", codec, shared, size);
    SDImageStore *s = NULL;
    SDImageConfig cfg = {CAP, (uint32_t)size, codec, shared, 2};
    assert(!sdi_create(file, cfg, &s));
    memset(model, 0, CAP);
    memset(input, 'A', n);
    write_checked(s, 0, n, 0, 0);
    write_checked(s, n, n, COUNT, COUNT);
    // Every sampled byte matches. The unsampled last byte of every
    // block differs. None of these old records is a valid substitute.
    for (size_t i = 1; i <= COUNT; i++) input[i * size - 1] ^= 1;
    write_checked(s, 2 * n, n, COUNT, 0);
    // A single-block write bypasses the accelerator, leaving a stale
    // suggestion, first to other valid data and then to an empty slot.
    memset(input, 'R', size);
    write_checked(s, 3 * n - size, size, 0, 0);
    memset(input, 'A', n);
    write_checked(s, 0, n, COUNT, 0);
    memset(input, 0, size);
    write_checked(s, n - size, size, 0, 0);
    memset(input, 'A', n);
    write_checked(s, n, n, 0, 0);

    // One checksum per request, even across three batches.
    unsigned start = callbacks;
    memset(input, 'R', CAP);
    assert(!sdi_write_with_task(s, 0, input, CAP, task, input));
    assert(callbacks == start + 1);
    memcpy(model, input, CAP);
    compare(s);

    // The first six saves would leave hints pointing at overwritten data.
    // A failed request must restore the old bytes even if the hints persist.
    assert(!sdi_exec(s->db, "CREATE TEMP TRIGGER stop_reuse BEFORE INSERT ON blocks "
                     "WHEN new.slot=6 BEGIN SELECT RAISE(ABORT,'test'); END"));
    memset(input, 'B', n);
    assert(sdi_write(s, 0, input, n));
    assert(!sdi_exec(s->db, "DROP TRIGGER stop_reuse"));
    compare(s);
    write_checked(s, n, n, COUNT, 0);
    if (shared) {
        // The candidate is in a different slot from the requested write.
        // Even a correct original from the caller cannot conceal damage.
        damage(s, 0, n, "UPDATE objects SET payload=zeroblob(length(payload)) "
                        "WHERE digest=(SELECT digest FROM blocks WHERE slot=15)");
        damage(s, 0, n, "UPDATE blocks SET seal=zeroblob(32) WHERE slot=15");
        damage(s, 0, n, "DELETE FROM blocks WHERE slot=15");
        damage(s, 0, n, NULL);
    } else {
        assert(!s->hints);
    }

    // Exercise the raw-record path as well as highly compressible data.
    uint32_t seed = 19;
    for (size_t i = 0; i < size; i++) {
        seed ^= seed << 13;
        seed ^= seed >> 17;
        seed ^= seed << 5;
        input[i] = (uint8_t)seed;
    }
    for (size_t i = 1; i < COUNT; i++) memcpy(input + i * size, input, size);
    write_checked(s, 0, n, 0, 0);
    write_checked(s, 2 * n, n, COUNT, COUNT);
    for (size_t i = 1; i <= COUNT; i++) input[i * size - 1] ^= 1;
    write_checked(s, n, n, COUNT, 0);
    assert(!sdi_checkpoint(s) && !sdi_close(s));
    assert(!sdi_open(file, &s) && !s->hints && !sdi_verify(s));
    compare(s);
    assert(!sdi_close(s));
}

int main(void) {
    native_decode = (Decode)dlsym(RTLD_NEXT, "compression_decode_buffer");
    assert(native_decode && native_decode != compression_decode_buffer);
    unsigned total = 0;
    for (unsigned codec = 1; codec <= 5; codec++) {
        if (!sd_policy_available(codec)) continue;
        for (unsigned shared = 0; shared <= 1; shared++)
            for (size_t size = 32768; size <= 131072; size *= 2) {
                exercise(codec, shared, size);
                total++;
            }
    }
    printf("Verified %u reuse comparisons, %u rejected candidates and %u tasks in %u configurations.\n",
           comparisons, rejected, callbacks, total);
}
