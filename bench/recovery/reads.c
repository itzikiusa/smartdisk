// Exercise the serial to parallel boundary using a reference byte array.
// Interpose the decoder only in this standalone regression executable.
#include "Internal.h"
#include <assert.h>
#include <dlfcn.h>
#include <stdio.h>
#include <string.h>

enum { SLOTS = 16, MAX = SLOTS * 131072, GUARD = 32 };
static uint8_t model[MAX], output[MAX + 2 * GUARD];
static uint64_t comparisons, injections;
typedef size_t (*Decode)(uint8_t *, size_t, const uint8_t *, size_t, void *, compression_algorithm);
static Decode native_decode;
static uint8_t reject;

size_t compression_decode_buffer(uint8_t *dst, size_t cap, const uint8_t *src, size_t n,
                                 void *scratch, compression_algorithm codec) {
    size_t length = native_decode(dst, cap, src, n, scratch, codec);
    // On a partial read damage a byte outside the requested range. The
    // decoded checksum must cover the entire block, including the suffix.
    if (reject && length && length <= cap && dst[0] == reject) dst[length - 1] ^= 1;
    return length;
}

static uint32_t random_word(void) {
    static uint32_t seed = 1729;
    seed ^= seed << 13;
    seed ^= seed >> 17;
    seed ^= seed << 5;
    return seed;
}

static void compare(SDImageStore *s, size_t offset, size_t length) {
    assert(length <= MAX && offset <= MAX - length);
    memset(output, 0xe5, GUARD);
    memset(output + GUARD + length, 0xe5, GUARD);
    memset(output + GUARD, 0xa5, length);
    assert(!sdi_read(s, offset, output + GUARD, length));
    for (size_t i = 0; i < GUARD; i++)
        assert(output[i] == 0xe5 && output[GUARD + length + i] == 0xe5);
    assert(!memcmp(model + offset, output + GUARD, length));
    comparisons++;
}

static void expect_error(SDImageStore *s, size_t offset, size_t length) {
    SDImageCounters start = sdi_counters(s);
    assert(sdi_read(s, offset, output, length) != 0);
    SDImageCounters end = sdi_counters(s);
    assert(end.errors == start.errors + 1 && end.read_bytes == start.read_bytes);
    assert(end.first_operation == SDI_READ && !end.fatal_error && !end.encoding_fallbacks);
    if (!start.errors) assert(end.first_offset == offset && end.first_length == length);
    injections++;
}

static void exercise(unsigned codec, unsigned shared, size_t size) {
    char name[80];
    snprintf(name, sizeof name, "read-%u-%u-%zu.sdb", codec, shared, size);
    size_t length = SLOTS * size;
    SDImageConfig cfg = {length, (uint32_t)size, codec, shared, 2};
    SDImageStore *s = NULL;
    assert(!sdi_create(name, cfg, &s));
    memset(model, 0, length);
    for (unsigned i = 0; i < SLOTS; i++) {
        uint8_t *p = model + i * size;
        if (i == 9 || i == 12) continue; // hole
        if (i == 10 || i == 13 || i == 14) {
            for (size_t j = 0; j < size; j++) p[j] = (uint8_t)random_word();
        } else {
            memset(p, 'A' + (i == 11 ? 3 : i), size);
        }
        assert(!sdi_write(s, i * size, p, size));
    }
    assert(!sdi_close(s));
    s = NULL;
    assert(!sdi_open(name, &s));
    compare(s, 0, length);
    compare(s, length, 0);
    compare(s, 1, length - 2);
    for (size_t n = 2; n < SLOTS; n++) {
        compare(s, 1, n * size - 1);
        compare(s, 1, n * size);
        compare(s, size - 1, n * size + 1);
        compare(s, length - n * size, n * size);
    }
    for (unsigned i = 0; i < 96; i++) {
        size_t offset = random_word() % length;
        compare(s, offset, random_word() % (length - offset + 1));
    }
    for (unsigned i = 0; i < 8; i++) {
        reject = 'A' + i;
        expect_error(s, 0, 8 * size + 1);
        expect_error(s, i * size, 3 * size + 23);
        if (i >= 2) expect_error(s, (i - 2) * size, 2 * size + 23);
        reject = 0;
        compare(s, 0, 8 * size + 1);
    }
    // Substitute each kind of damaged record on a private connection.
    // Roll the damage back before reading the same bytes again.
    for (unsigned i = 0; i < SLOTS; i++) {
        if (i == 9 || i == 12) continue;
        char sql[256];
        const char *payload = shared ?
            "UPDATE objects SET payload=zeroblob(length(payload)) WHERE digest=(SELECT digest FROM blocks WHERE slot=%u)" :
            "UPDATE blocks SET payload=zeroblob(length(payload)) WHERE slot=%u";
        const char *faults[] = {payload, "DELETE FROM blocks WHERE slot=%u",
                                "UPDATE blocks SET seal=zeroblob(32) WHERE slot=%u"};
        for (size_t k = 0; k < sizeof faults / sizeof *faults; k++) {
            snprintf(sql, sizeof sql, faults[k], i);
            assert(!sdi_exec(s->db, "SAVEPOINT damage"));
            assert(!sdi_exec(s->db, sql) && sqlite3_changes(s->db) == 1);
            expect_error(s, 1, length - 2);
            assert(!sdi_exec(s->db, "ROLLBACK TO damage; RELEASE damage"));
            compare(s, 1, length - 2);
        }
    }
    // Alternate a read and an unaligned write, sharing the same lane buffers.
    for (size_t i = 0; i < 8; i++) {
        size_t off = i * size + 31, count = 4 * size + 55;
        model[off + size] ^= 33;
        assert(!sdi_write(s, off, model + off, count));
        compare(s, 0, length);
    }
    assert(!sdi_close(s));
    s = NULL;
    assert(!sdi_open(name, &s) && !sdi_verify(s));
    compare(s, 0, length);
    assert(!sdi_close(s));
}

int main(void) {
    native_decode = (Decode)dlsym(RTLD_NEXT, "compression_decode_buffer");
    assert(native_decode && native_decode != compression_decode_buffer);
    unsigned total = 0;
    for (unsigned codec = 1; codec <= 5; codec++) {
        if (!sd_policy_available(codec)) continue;
        for (unsigned share = 0; share <= 1; share++)
            for (size_t size = 32768; size <= 131072; size *= 2) {
                exercise(codec, share, size);
                total++;
            }
    }
    printf("Verified %llu read ranges and %llu rejected reads in %u configurations.\n",
           comparisons, injections, total);
}
