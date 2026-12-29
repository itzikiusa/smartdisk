// Cross the request and block boundaries with a guarded, read-only source.
// Compare the whole image, including bytes that should remain untouched.
#include "Internal.h"
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

enum { MIB = 1024 * 1024, CAPACITY = 3 * MIB };
static uint8_t model[CAPACITY], received[CAPACITY];
static uint8_t *arena;
static unsigned writes, aborts, reopens;

static void compare(SDImageStore *s) {
    memset(received, 0x81, sizeof received);
    assert(!sdi_read(s, 0, received, sizeof received));
    assert(!memcmp(model, received, sizeof model));
}

static SDImageStore *reopen(SDImageStore *s, const char *file) {
    assert(!sdi_checkpoint(s) && !sdi_close(s));
    s = NULL;
    assert(!sdi_open(file, &s) && !sdi_verify(s));
    compare(s);
    reopens++;
    return s;
}

static const uint8_t *prepare(size_t length, size_t size, unsigned generation) {
    assert(length <= CAPACITY);
    assert(!mprotect(arena, CAPACITY, PROT_READ | PROT_WRITE));
    uint8_t *data = generation & 1 ? arena : arena + CAPACITY - length;
    memset(data, 0, length);
    // Alternate holes, repeated blocks and hard-to-compress data. Changing
    // just the last byte also makes simple prefix equality insufficient.
    uint32_t seed = 1 + generation;
    for (size_t start = 0; start < length; start += size) {
        size_t n = length - start < size ? length - start : size;
        switch ((generation + start / size) % 5) {
            case 0: break;
            case 1:
                for (size_t i = 0; i < n; ++i) {
                    seed ^= seed << 13;
                    seed ^= seed >> 17;
                    seed ^= seed << 5;
                    data[start + i] = (uint8_t)seed;
                }
                break;
            default:
                memset(data + start, 0x45, n);
                if (generation % 3) data[start + n - 1] = (uint8_t)generation;
                break;
        }
    }
    assert(!mprotect(arena, CAPACITY, PROT_READ));
    return data;
}

static void exercise(unsigned policy, unsigned shared, size_t size) {
    char file[80];
    snprintf(file, sizeof file, "writes-%u-%u-%zu.sdb", policy, shared, size);
    SDImageConfig cfg = {CAPACITY, (uint32_t)size, policy, shared, 2};
    SDImageStore *s = NULL;
    assert(!sdi_create(file, cfg, &s));
    memset(model, 0, sizeof model);
    size_t sizes[] = {1, size - 1, size, size + 1, 2 * size - 1, 2 * size, 2 * size + 1,
                      4 * size, 4 * size + 1, 5 * size, MIB - 1, MIB, MIB + 1, 2 * MIB + 3};
    for (size_t i = 0; i < sizeof sizes / sizeof *sizes; i++) {
        size_t n = sizes[i];
        size_t offsets[] = {0, 1, size - 1, CAPACITY - n};
        for (size_t j = 0; j < sizeof offsets / sizeof *offsets; j++) {
            const uint8_t *src = prepare(n, size, (unsigned)(4 * i + j));
            assert(!sdi_write(s, offsets[j], src, n));
            memcpy(model + offsets[j], src, n);
            writes++;
            compare(s);
        }
    }
    assert(!sdi_counters(s).errors);
    s = reopen(s, file);

    // A failed SQL operation must roll back earlier batches from this
    // request without losing a pending, unrelated write in the transaction.
    const size_t slots[] = {0, 3, 4, MIB / size, MIB / size + 1, 2 * MIB / size};
    const size_t n = 2 * MIB + 1;
    assert(!mprotect(arena, CAPACITY, PROT_READ | PROT_WRITE));
    memset(arena, 0x27, n);
    assert(!mprotect(arena, CAPACITY, PROT_READ));
    for (size_t i = 0; i < sizeof slots / sizeof *slots; i++) {
        char sql[192];
        snprintf(sql, sizeof sql, "CREATE TEMP TRIGGER stop_write BEFORE INSERT ON blocks "
                 "WHEN new.slot=%zu BEGIN SELECT RAISE(ABORT,'test'); END", slots[i]);
        assert(!sdi_exec(s->db, sql));
        uint8_t byte = (uint8_t)(0x80 + i);
        assert(!sdi_write(s, CAPACITY - 1, &byte, 1));
        model[CAPACITY - 1] = byte;
        assert(sdi_write(s, 1, arena, n));
        SDImageCounters c = sdi_counters(s);
        assert(c.first_operation == SDI_WRITE && c.first_stage == SDI_SQL && c.first_offset == 1);
        assert(c.errors == 1 && c.written_bytes == 1 && !c.fatal_error && c.first_length == n);
        compare(s);
        aborts++;
        s = reopen(s, file);
    }
    assert(!sdi_close(s));
}

int main(void) {
    size_t page = (size_t)getpagesize();
    assert(CAPACITY % page == 0);
    uint8_t *mapped = mmap(NULL, CAPACITY + 2 * page, PROT_NONE, MAP_PRIVATE | MAP_ANON, -1, 0);
    assert(mapped != MAP_FAILED);
    arena = mapped + page;
    unsigned total = 0;
    for (unsigned policy = 0; policy <= 5; policy++) {
        if (policy && !sd_policy_available(policy)) continue;
        for (unsigned shared = 0; shared <= 1; shared++)
            for (size_t size = 32768; size <= 131072; size *= 2) {
                exercise(policy, shared, size);
                total++;
            }
    }
    assert(!munmap(mapped, CAPACITY + 2 * page));
    printf("Verified %u guarded writes, %u rollbacks and %u reopens in %u configurations.\n",
           writes, aborts, reopens, total);
}
