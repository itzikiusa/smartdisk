// Executed by run.sh in its own private scratch directory. The reference
// sizes come from the codec and known writes, independently of SQLite.
#include "Internal.h"
#include <assert.h>
#include <stdio.h>
#include <string.h>

enum { BLOCK = 16384, CAP = 8 * BLOCK };
static uint8_t image[CAP], observed[CAP];

static uint64_t encoded(const uint8_t *src, unsigned policy) {
    if (!policy) return BLOCK;
    uint8_t packed[BLOCK];
    size_t n = compression_encode_buffer(packed, BLOCK, src, BLOCK, NULL, COMPRESSION_LZ4);
    // The compressed format includes a 32-byte digest of the plain block.
    return n && n + 32 < BLOCK ? n + 32 : BLOCK;
}

static void verify(SDImageStore *s, uint64_t slots, uint64_t objects, uint64_t stored, uint64_t unshared) {
    assert(sdi_verify(s) == 0);
    int changes = sqlite3_total_changes(s->db);
    SDImageCounters before = sdi_counters(s);
    assert(sdi_exec(s->db, "PRAGMA query_only=ON") == 0);
    SDISharing stats;
    assert(sdi_sharing(s, &stats) == 0);
    assert(stats.slots == slots && stats.objects == (s->config.shared ? objects : slots));
    assert(stats.unshared_bytes == unshared && stats.stored_bytes == (s->config.shared ? stored : unshared));
    assert(sqlite3_total_changes(s->db) == changes && sqlite3_get_autocommit(s->db));
    SDImageCounters after = sdi_counters(s);
    assert(before.writes == after.writes && before.commits == after.commits && before.syncs == after.syncs);
    assert(sdi_exec(s->db, "PRAGMA query_only=OFF") == 0);
    assert(sdi_read(s, 0, observed, CAP) == 0 && !memcmp(image, observed, CAP));
}

static void reject(SDImageStore *s, int expected) {
    SDISharing stats = {1, 2, 3, 4};
    assert(sdi_sharing(s, &stats) == expected);
    assert(!stats.slots && !stats.objects && !stats.stored_bytes && !stats.unshared_bytes);
}

static int interrupt(void *unused) { (void)unused; return 1; }

static void lifecycle(unsigned shared, unsigned policy) {
    char path[48];
    snprintf(path, sizeof path, "sharing-%u-%u.sqlite", shared, policy);
    SDImageConfig config = {CAP, BLOCK, policy, shared, 2};
    SDImageStore *s = NULL;
    assert(sdi_create(path, config, &s) == 0);
    memset(image, 0, CAP);
    verify(s, 0, 0, 0, 0);
    assert(sdi_sharing(s, NULL) == EINVAL);

    // Three copies of A, two of B and three holes.
    memset(image, 'x', BLOCK);
    memcpy(image + 2 * BLOCK, image, BLOCK);
    memcpy(image + 7 * BLOCK, image, BLOCK);
    uint32_t rng = 1731;
    for (size_t i = 3 * BLOCK; i < 4 * BLOCK; ++i) {
        rng = 1664525u * rng + 1013904223u;
        image[i] = (uint8_t)(rng >> 24);
    }
    memcpy(image + 4 * BLOCK, image + 3 * BLOCK, BLOCK);
    uint64_t a = encoded(image, policy), b = encoded(image + 3 * BLOCK, policy);
    if (policy) assert(a < b);
    assert(sdi_write(s, 0, image, CAP) == 0);
    reject(s, EBUSY);
    assert(!sqlite3_get_autocommit(s->db) && s->dirty == CAP);
    verify(s, 5, 2, a + b, 3 * a + 2 * b);

    // Interrupt a query. A subsequent verified query must still work.
    sqlite3_progress_handler(s->db, 1, interrupt, NULL);
    reject(s, EIO);
    sqlite3_progress_handler(s->db, 0, NULL, NULL);
    verify(s, 5, 2, a + b, 3 * a + 2 * b);

    size_t edit = 2 * BLOCK + 17;
    image[edit] = 'z';
    assert(sdi_write(s, edit, &image[edit], 1) == 0);
    uint64_t c = encoded(image + 2 * BLOCK, policy);
    verify(s, 5, 3, a + b + c, 2 * a + 2 * b + c);
    memset(image, 0, BLOCK);
    assert(sdi_write(s, 0, image, BLOCK) == 0);
    verify(s, 4, 3, a + b + c, a + 2 * b + c);
    memset(image + 7 * BLOCK, 0, BLOCK);
    assert(sdi_write(s, 7 * BLOCK, image + 7 * BLOCK, BLOCK) == 0);
    assert(sdi_close(s) == 0);
    assert(sdi_open(path, &s) == 0);
    verify(s, 3, 2, b + c, 2 * b + c);
    memset(image, 0, CAP);
    assert(sdi_write(s, 0, image, CAP) == 0);
    verify(s, 0, 0, 0, 0);
    assert(sdi_close(s) == 0);
}

static void malformed(unsigned shared) {
    const char *cases[] = {
        "INSERT INTO objects VALUES(zeroblob(32),x'01')",
        "UPDATE blocks SET slot=8 WHERE slot=0",
        shared ? "DELETE FROM objects" : "UPDATE blocks SET payload=NULL",
        shared ? "UPDATE blocks SET payload=x'01'" : "UPDATE blocks SET payload=x''",
        shared ? "UPDATE objects SET payload=zeroblob(512)" : "UPDATE blocks SET payload=zeroblob(512)",
        shared ? "UPDATE objects SET payload=zeroblob(16385)" : "UPDATE blocks SET payload=zeroblob(16385)"
    };
    for (size_t i = 0; i < sizeof cases / sizeof cases[0]; i++) {
        char path[48];
        snprintf(path, sizeof path, "sharing-bad-%u-%zu.sqlite", shared, i);
        SDImageStore *s = NULL;
        SDImageConfig config = {CAP, BLOCK, 0, shared, 2};
        assert(sdi_create(path, config, &s) == 0);
        memset(image, 'x', BLOCK);
        assert(sdi_write(s, 0, image, BLOCK) == 0);
        assert(sdi_verify(s) == 0);
        assert(sdi_exec(s->db, cases[i]) == 0);
        reject(s, EILSEQ);
        assert(sdi_verify(s) != 0);
        assert(sdi_close(s) == 0);
    }
}

int main(void) {
    reject(NULL, EINVAL);
    for (unsigned shared = 0; shared <= 1; ++shared) {
        lifecycle(shared, 0);
        lifecycle(shared, 1);
        malformed(shared);
    }
    fprintf(stderr, "Sharing statistics passed for raw and LZ4, direct and shared, plus 12 invalid layouts.\n");
    return 0;
}
