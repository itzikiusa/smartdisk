// Single-process direct-store tests, except for an intentionally terminated writer.
// run.sh builds and runs this program in a new private temporary directory.
#include "Internal.h"  // Test-only access to a live transaction for fault injection.

#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <signal.h>
#include <spawn.h>
#include <sqlite3.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

extern char **environ;
static const char *test_name;
static void fail(const char *condition, const char *source, int line, int error) {
    fprintf(stderr, "%s: %s:%d %s (code %d)\n", test_name, source, line, condition, error);
    exit(1);
}
#define CHECK(c) do { if (!(c)) fail(#c, __FILE__, __LINE__, errno); } while (0)
#define OK(c) do { int code_ = (c); if (code_) fail(#c, __FILE__, __LINE__, code_); } while (0)

enum { BLOCK = 16384, CAP = BLOCK * 8 };
static uint8_t reference[CAP], buffer[CAP], zeros[CAP];

static void read_all(SDImageStore *s) {
    memset(buffer, 0xee, CAP);
    OK(sdi_read(s, 0, buffer, CAP));
    CHECK(!memcmp(buffer, reference, CAP));
}

static void expect_first(SDImageStore *s, int error, int operation, int stage,
                         uint64_t offset, uint64_t length, int sqlite) {
    SDImageCounters c = sdi_counters(s);
    CHECK((c.errors != 0) == (error != 0));
    CHECK(c.first_error == error && c.first_operation == operation && c.first_stage == stage);
    CHECK(c.first_offset == offset && c.first_length == length && c.first_sqlite == sqlite);
}

static sqlite3 *database(const char *path) {
    sqlite3 *db = NULL;
    OK(sqlite3_open_v2(path, &db, SQLITE_OPEN_READWRITE | SQLITE_OPEN_NOFOLLOW, NULL));
    return db;
}

static void sql(const char *path, const char *statement) {
    sqlite3 *db = database(path);
    OK(sqlite3_exec(db, statement, NULL, NULL, NULL));
    OK(sqlite3_close(db));
}

static int64_t scalar(const char *path, const char *query) {
    sqlite3 *db = database(path);
    sqlite3_stmt *statement = NULL;
    OK(sqlite3_prepare_v2(db, query, -1, &statement, NULL));
    CHECK(sqlite3_step(statement) == SQLITE_ROW);
    int64_t result = sqlite3_column_int64(statement, 0);
    OK(sqlite3_finalize(statement));
    OK(sqlite3_close(db));
    return result;
}

static void set_pattern(uint8_t *dst, size_t n, uint32_t seed) {
    for (size_t i = 0; i < n; i++) {
        seed = 1664525u * seed + 1013904223u;
        dst[i] = (uint8_t)(seed >> 24);
    }
}

// A distinct executable instance avoids passing any live SQLite or Blood state
// across fork. Both writes must be readable before the termination point.
static void crash_writer(const char *path) {
    SDImageStore *s = NULL;
    OK(sdi_open(path, &s));
    memset(reference, 0, sizeof(reference));
    memset(reference, 'x', 3 * BLOCK);
    set_pattern(reference + 3 * BLOCK, BLOCK, 42);
    OK(sdi_write(s, 0, reference, 4 * BLOCK));
    OK(sdi_sync(s));
    read_all(s);
    size_t offset = BLOCK - 17;
    memset(reference + offset, 0, BLOCK * 2);
    OK(sdi_write(s, offset, zeros, BLOCK * 2));
    read_all(s);
    SDImageConfig active;
    OK(sdi_describe(path, &active));
    CHECK(active.capacity == CAP && active.block_size == BLOCK);
    kill(getpid(), SIGKILL);
    _exit(2);
}

static void crash_test(const char *program, const char *path, SDImageConfig config) {
    SDImageStore *s = NULL;
    OK(sdi_create(path, config, &s));
    OK(sdi_close(s));
    char *args[] = { (char *)program, "--writer", (char *)path, NULL };
    pid_t pid;
    OK(posix_spawn(&pid, program, NULL, NULL, args, environ));
    int status;
    CHECK(waitpid(pid, &status, 0) == pid && WIFSIGNALED(status) && WTERMSIG(status) == SIGKILL);

    if (config.policy > 3) {
        // The unsupported-codec reader must not checkpoint the stopped writer.
        char *check[] = { "./legacy", (char *)path, NULL };
        OK(posix_spawn(&pid, check[0], NULL, NULL, check, environ));
        CHECK(waitpid(pid, &status, 0) == pid && WIFEXITED(status) && WEXITSTATUS(status) == 0);
    }

    // The first write was synced. The second was deliberately never committed.
    memset(reference, 0, CAP);
    memset(reference, 'x', 3 * BLOCK);
    set_pattern(reference + 3 * BLOCK, BLOCK, 42);
    OK(sdi_open(path, &s));
    read_all(s);
    OK(sdi_verify(s));
    OK(sdi_close(s));
    if (config.shared) CHECK(scalar(path, "SELECT count(*) FROM objects") == 2);
}

static void test_updates(const char *path, SDImageConfig config) {
    SDImageStore *s = NULL;
    SDImageConfig observed = {0};
    OK(sdi_describe(path, &observed));
    CHECK(observed.shared == config.shared && observed.policy == config.policy &&
          observed.capacity == CAP && observed.block_size == BLOCK && observed.profile == config.profile);
    CHECK(sdi_create(path, config, &s) == EEXIST);
    OK(sdi_open(path, &s));
    CHECK(sdi_write(s, CAP - 1, zeros, 2) != 0);
    CHECK(sdi_write(s, UINT64_MAX - 3, zeros, 8) != 0);
    CHECK(sdi_read(s, CAP, buffer, 1) != 0);
    CHECK(sdi_read(s, UINT64_MAX, buffer, 17) != 0);
    OK(sdi_read(s, CAP, NULL, 0));
    OK(sdi_write(s, CAP, NULL, 0));
    CHECK(sdi_write(s, CAP, NULL, 1) != 0);
    read_all(s);
    // Remove one reference, preserve the others, then replace the final one.
    OK(sdi_write(s, 0, zeros, BLOCK));
    memset(reference, 0, BLOCK);
    OK(sdi_sync(s));
    if (config.shared) CHECK(scalar(path, "SELECT count(*) FROM objects") == 2);
    read_all(s);
    OK(sdi_write(s, BLOCK, zeros, BLOCK * 2));
    memset(reference + BLOCK, 0, BLOCK * 2);
    OK(sdi_sync(s));
    CHECK(scalar(path, "SELECT count(*) FROM blocks") == 1);
    if (config.shared) CHECK(scalar(path, "SELECT count(*) FROM objects") == 1);
    OK(sdi_close(s));

    // Offsets deliberately straddle block edges and touch the last valid byte.
    for (unsigned i = 0; i < 4; i++) {
        OK(sdi_open(path, &s));
        read_all(s);
        for (unsigned j = 0; j < 23; j++) {
            uint32_t seed = i * 23 + j;
            size_t n = 1 + (seed * 5227u) % (BLOCK + 83);
            size_t start = j == 0 ? CAP - n : (seed * 8009u) % (CAP - n);
            set_pattern(reference + start, n, seed);
            OK(sdi_write(s, start, reference + start, n));
            read_all(s);
        }
        OK(sdi_sync(s));
        OK(sdi_verify(s));
        OK(sdi_close(s));
    }
}

static void test_failed_request(const char *path) {
    // Stop the second block of a multi-block write after the first update is
    // allowed. ABORT affects only one SQL statement; the store must undo both.
    sql(path, "CREATE TRIGGER inject_error BEFORE INSERT ON blocks WHEN NEW.slot=1 "
              "BEGIN SELECT RAISE(ABORT,'injected second-slot error'); END;");
    SDImageStore *s = NULL;
    OK(sdi_open(path, &s));
    read_all(s);
    memset(buffer, '!', BLOCK * 2);
    CHECK(sdi_write(s, 0, buffer, BLOCK * 2) != 0);
    expect_first(s, EIO, SDI_WRITE, SDI_SQL, 0, BLOCK * 2, SQLITE_CONSTRAINT_TRIGGER);
    // A failed writer may refuse further operations. Reopening must always
    // yield the last durable contents and no leaked shared object.
    (void)sdi_close(s);
    sql(path, "DROP TRIGGER inject_error;");
    CHECK(scalar(path, "SELECT count(*) FROM objects o WHERE NOT EXISTS "
                       "(SELECT 1 FROM blocks b WHERE b.digest=o.digest)") == 0);
    OK(sdi_open(path, &s));
    read_all(s);
    OK(sdi_verify(s));
    OK(sdi_close(s));
}

static void test_failed_batch(const char *path) {
    // A full transaction rollback (also possible on an I/O or disk-full error)
    // can discard writes from a prior request. A stable ACK must then fail.
    sql(path, "CREATE TRIGGER undo_batch BEFORE INSERT ON blocks WHEN NEW.slot=1 "
              "BEGIN SELECT RAISE(ROLLBACK,'injected whole-batch error'); END;");
    SDImageStore *s = NULL;
    OK(sdi_open(path, &s));
    memset(buffer, 'J', BLOCK * 2);
    OK(sdi_write(s, 3 * BLOCK, buffer, BLOCK));
    CHECK(sdi_write(s, 0, buffer, BLOCK * 2) != 0);
    CHECK(sdi_sync(s) != 0);
    CHECK(sdi_write(s, 3 * BLOCK, buffer, BLOCK) != 0);
    expect_first(s, EIO, SDI_WRITE, SDI_SQL, 0, BLOCK * 2, SQLITE_CONSTRAINT_TRIGGER);
    CHECK(sdi_close(s) != 0);
    sql(path, "DROP TRIGGER undo_batch;");
    OK(sdi_open(path, &s));
    read_all(s);
    OK(sdi_verify(s));
    OK(sdi_close(s));
}

// SQLite may discard a dirty transaction outside the write error path. Make
// each public operation the first one after that loss. Checking sync first in
// every case would hide a read of stale data or a write that silently restarted.
static void test_lost_transaction(const char *path) {
    for (int first = SDI_READ; first <= SDI_CHECKPOINT; first++) {
        SDImageStore *s = NULL;
        OK(sdi_open(path, &s));
        read_all(s);
        memset(buffer, 0x9a, BLOCK);
        OK(sdi_write(s, 0, buffer, BLOCK));
        CHECK(!sqlite3_get_autocommit(s->db));
        OK(sqlite3_exec(s->db, "ROLLBACK", NULL, NULL, NULL));
        CHECK(sqlite3_get_autocommit(s->db));
        if (first == SDI_WRITE) CHECK(sdi_write(s, BLOCK, buffer, BLOCK) != 0);
        if (first == SDI_READ) CHECK(sdi_read(s, 0, buffer, BLOCK) != 0);
        if (first == SDI_SYNC) CHECK(sdi_sync(s) != 0);
        if (first == SDI_CHECKPOINT) CHECK(sdi_checkpoint(s) != 0);
        CHECK(sdi_write(s, BLOCK, buffer, BLOCK) != 0);
        CHECK(sdi_read(s, 0, buffer, BLOCK) != 0);
        CHECK(sdi_sync(s) != 0);
        expect_first(s, EIO, first, SDI_TRANSACTION, first == SDI_WRITE ? BLOCK : 0,
                     first == SDI_READ || first == SDI_WRITE ? BLOCK : 0, 0);
        CHECK(sdi_close(s) != 0);

        OK(sdi_open(path, &s));
        read_all(s);
        OK(sdi_verify(s));
        OK(sdi_close(s));
    }
}

static void test_slot_index(void) {
    // Both slots contain the same payload. Moving a mapping changes neither
    // payload nor content digest. Even the destination slot is a valid address.
    for (unsigned shared = 0; shared <= 1; shared++) {
        const char *path = shared ? "slot-shared.sqlite" : "slot-direct.sqlite";
        test_name = path;
        SDImageStore *s = NULL;
        SDImageConfig cfg = {CAP, BLOCK, 1, shared, shared ? 2u : 1u};
        OK(sdi_create(path, cfg, &s));
        memset(buffer, 0x63, 2 * BLOCK);
        OK(sdi_write(s, 0, buffer, 2 * BLOCK));
        OK(sdi_sync(s));
        OK(sdi_verify(s));
        OK(sdi_close(s));
        CHECK(scalar(path, "SELECT count(*) FROM blocks WHERE slot=7") == 0);
        sql(path, "UPDATE blocks SET slot=7 WHERE slot=0");
        CHECK(scalar(path, "SELECT count(*) FROM blocks WHERE slot=7") == 1);
        // A future implementation may reject the image at open. Otherwise
        // verify and the direct read must independently catch the bad mapping.
        if (sdi_open(path, &s) == 0) {
            CHECK(sdi_verify(s) != 0);
            (void)sdi_close(s);
            OK(sdi_open(path, &s));
            CHECK(sdi_read(s, 7 * BLOCK, buffer, BLOCK) != 0);
            (void)sdi_close(s);
        }
    }
}

static void test_image_config(void) {
    const char *path = "config.sqlite";
    test_name = path;
    SDImageConfig cfg = {CAP, BLOCK, 1, 0, 1}, observed;
    SDImageStore *s = NULL;
    OK(sdi_create(path, cfg, &s));
    OK(sdi_close(s));
    // Use otherwise valid values. Range checks alone cannot detect these.
    const char *changes[] = {
        "UPDATE image SET capacity=capacity*2",
        "UPDATE image SET block_size=block_size/2",
        "UPDATE image SET policy=3",
        "UPDATE image SET shared=1",
        "UPDATE image SET profile=2"
    };
    for (size_t i = 0; i < sizeof(changes) / sizeof(changes[0]); i++) {
        test_name = changes[i];
        sql(path, changes[i]);
        CHECK(sdi_describe(path, &observed) != 0);
        CHECK(sdi_open(path, &s) != 0);
        char reset[192];
        snprintf(reset, sizeof(reset),
                 "UPDATE image SET capacity=%u,block_size=%u,policy=1,shared=0,profile=1",
                 (unsigned)CAP, (unsigned)BLOCK);
        sql(path, reset);
        OK(sdi_describe(path, &observed));
        OK(sdi_open(path, &s));
        OK(sdi_verify(s));
        OK(sdi_close(s));
    }
}

// A previously allocated slot must never become a successful hole read while
// the store is open. A partial write must not seal the resulting false zeros.
static void test_missing_mapping(unsigned shared) {
    const char *changes[] = {
        "DELETE FROM blocks WHERE slot=0",
        "UPDATE blocks SET seal=zeroblob(32) WHERE slot=0",
        "UPDATE blocks SET digest=zeroblob(32) WHERE slot=0"
    };
    for (size_t i = 0; i < sizeof changes / sizeof *changes; i++) {
        char path[64];
        snprintf(path, sizeof path, "lost-%u-%zu.sqlite", shared, i);
        test_name = path;
        SDImageStore *s = NULL;
        SDImageConfig cfg = {CAP, BLOCK, 3, shared, shared ? 2u : 1u};
        OK(sdi_create(path, cfg, &s));
        memset(reference, 'Q', 2 * BLOCK);
        OK(sdi_write(s, 0, reference, 2 * BLOCK));
        OK(sdi_sync(s));
        // Corrupt one of two equal records. The shared object still exists.
        OK(sqlite3_exec(s->db, changes[i], NULL, NULL, NULL));
        CHECK(sdi_read(s, 0, buffer, BLOCK) != 0);
        CHECK(sdi_write(s, 0, "p", 1) != 0);
        CHECK(sdi_write(s, 0, reference, BLOCK) != 0);
        expect_first(s, EILSEQ, SDI_READ, SDI_INTEGRITY, 0, BLOCK, 0);
        CHECK(sdi_verify(s) != 0);
        (void)sdi_close(s);
        CHECK(sdi_open(path, &s) != 0);
    }
}

static void test_stale_writer(void) {
    const char *path = "second-writer.sqlite";
    test_name = path;
    SDImageStore *owner = NULL, *stale = NULL;
    SDImageConfig cfg = {CAP, BLOCK, 1, 1, 2};
    OK(sdi_create(path, cfg, &owner));
    // The CLI takes an exclusive lock. Simulate another program that didn't.
    OK(sdi_open(path, &stale));
    memset(reference, 0, CAP);
    memset(reference, 'Q', BLOCK);
    OK(sdi_write(owner, 0, reference, BLOCK));
    OK(sdi_sync(owner));
    OK(sdi_close(owner));
    CHECK(sdi_read(stale, 0, buffer, BLOCK) != 0);
    // An unrelated, initially empty slot is not enough to detect a stale
    // manifest. The conditional manifest update must reject this commit.
    int write = sdi_write(stale, 3 * BLOCK, reference, BLOCK);
    CHECK(write || sdi_sync(stale) != 0);
    CHECK(sdi_close(stale) != 0);
    OK(sdi_open(path, &owner));
    OK(sdi_verify(owner));
    read_all(owner);
    OK(sdi_close(owner));
}

static void test_reserve(const char *path) {
    SDImageStore *s = NULL;
    OK(sdi_open(path, &s));
    uint64_t reserve = s->reserve;
    s->reserve = UINT64_MAX;
    CHECK(sdi_write(s, 5, "x", 1) == ENOSPC);
    CHECK(sqlite3_get_autocommit(s->db));
    CHECK(sdi_counters(s).errors == 1);
    CHECK(sdi_counters(s).last_error == ENOSPC && !sdi_counters(s).fatal_error);
    read_all(s);
    s->reserve = reserve;
    OK(sdi_write(s, 5, reference + 5, 1));
    OK(sdi_sync(s));
    read_all(s);
    expect_first(s, ENOSPC, SDI_WRITE, SDI_HOST, 5, 1, 0);
    OK(sdi_verify(s));
    OK(sdi_close(s));
}

static void test_diagnostics(void) {
    const char *path = "diagnostics.sqlite";
    test_name = path;
    SDImageStore *s = NULL;
    SDImageConfig cfg = {1ULL << 36, BLOCK, 1, 1, 2};
    OK(sdi_create(path, cfg, &s));
    CHECK(sdi_read(s, cfg.capacity, buffer, 1) == EINVAL);
    expect_first(s, 0, 0, 0, 0, 0, 0);
    // A prior, unrelated SQLite error must not be attributed to the engine.
    CHECK(sqlite3_exec(s->db, "SELECT missing FROM image", NULL, NULL, NULL) == SQLITE_ERROR);
    s->buffers.block_bytes = 0;  // Force the engine wrapper to reject the request.
    CHECK(sdi_read(s, cfg.capacity - 27, buffer, 23) == EIO);
    s->buffers.block_bytes = BLOCK;
    s->reserve = UINT64_MAX;
    CHECK(sdi_write(s, 5, "x", 1) == ENOSPC);
    SDImageCounters c = sdi_counters(s);
    CHECK(c.errors == 2 && c.last_error == ENOSPC && !c.fatal_error);
    expect_first(s, EIO, SDI_READ, SDI_ENGINE, cfg.capacity - 27, 23, 0);
    OK(sdi_close(s));
    OK(sdi_open(path, &s));
    expect_first(s, 0, 0, 0, 0, 0, 0);
    OK(sdi_close(s));
}

// Simulate a genuine request failure in every position, including after the
// first four encoders have finished and the next group has started. The
// savepoint must roll back both the index and the slot data. The dirty
// preceding request in this batch must still be durable after sync.
static void test_parallel_rollback(unsigned kib, unsigned policy) {
    char path[64];
    snprintf(path, sizeof path, "batch-%u-%u.sqlite", kib, policy);
    test_name = path;
    size_t size = kib * 1024, bytes = size * 13;
    SDImageConfig cfg = {bytes, (uint32_t)size, policy, 1, 2};
    SDImageStore *s = NULL;
    OK(sdi_create(path, cfg, &s));
    uint8_t *before = calloc(1, bytes);
    uint8_t *replacement = malloc(bytes);
    uint8_t *observed = malloc(bytes);
    CHECK(before && replacement && observed);
    for (int i = 0; i < 13; i++) {
        if (i % 3) memset(before + i * size, 'A' + i, size);
        if (i % 2) set_pattern(replacement + i * size, size, i);
        else memset(replacement + i * size, 'a' + i, size);
    }
    OK(sdi_write(s, 0, before, bytes));
    OK(sdi_sync(s));
    for (int fail_at = 0; fail_at < 13; fail_at++) {
        char trigger[256];
        snprintf(trigger, sizeof trigger,
                 "CREATE TEMP TRIGGER fail_lane BEFORE INSERT ON blocks WHEN NEW.slot=%d"
                 " BEGIN SELECT RAISE(ABORT, 'reject one output'); END;", fail_at);
        OK(sdi_exec(s->db, trigger));
        // This earlier, successfully queued change is outside the rejected
        // request. Force a different slot so the trigger cannot intercept it.
        size_t changed = ((fail_at + 1) % 13) * size + 17;
        before[changed] = (uint8_t)(129 + fail_at);
        OK(sdi_write(s, changed, before + changed, 1));
        CHECK(sdi_write(s, 13, replacement + 13, bytes - 29) != 0);
        expect_first(s, EIO, SDI_WRITE, SDI_SQL, 13, bytes - 29, SQLITE_CONSTRAINT_TRIGGER);
        OK(sdi_exec(s->db, "DROP TRIGGER fail_lane"));
        OK(sdi_sync(s));
        OK(sdi_read(s, 0, observed, bytes));
        CHECK(!memcmp(observed, before, bytes));
        OK(sdi_verify(s));
    }
    // Reuse the same workers for a mixture of new data and discarded blocks.
    memset(replacement + 3 * size, 0, 2 * size);
    OK(sdi_write(s, 0, replacement, bytes));
    OK(sdi_close(s));
    OK(sdi_open(path, &s));
    OK(sdi_read(s, 0, observed, bytes));
    CHECK(!memcmp(observed, replacement, bytes));
    OK(sdi_verify(s));
    OK(sdi_close(s));
    free(observed);
    free(replacement);
    free(before);
}

static void test_corruption(const char *path, bool shared) {
    // Modify the payload with SQLite so SQLite itself still sees a valid B-tree.
    sql(path, shared ? "UPDATE objects SET payload=zeroblob(length(payload))"
                     : "UPDATE blocks SET payload=zeroblob(length(payload))");
    SDImageStore *s = NULL;
    if (sdi_open(path, &s) == 0) {
        CHECK(sdi_read(s, 0, buffer, CAP) != 0);
        CHECK(sdi_verify(s) != 0);
        // A complete replacement must repair a damaged record or refuse the
        // write. Silently acknowledging a stale digest would lose the repair.
        if (sdi_write(s, 0, reference, CAP) == 0 && sdi_sync(s) == 0) {
            OK(sdi_read(s, 0, buffer, CAP));
            CHECK(!memcmp(buffer, reference, CAP));
            OK(sdi_verify(s));
        }
        (void)sdi_close(s);
    }
}

static void recovery(const char *program) {
    for (unsigned shared = 0; shared <= 1; shared++) {
        for (unsigned policy = 0; policy <= 5; policy++) {
            if (!sd_policy_available(policy)) continue;
            char path[64];
            snprintf(path, sizeof(path), "recovery-%u-%u.sqlite", shared, policy);
            test_name = path;
            SDImageConfig config = {CAP, BLOCK, policy, shared, shared ? 2u : 1u};
            crash_test(program, path, config);
            test_updates(path, config);
            test_failed_request(path);
            test_failed_batch(path);
            test_lost_transaction(path);
            test_reserve(path);
            test_corruption(path, shared != 0);
            fprintf(stderr, "Passed recovery, rollback, updates and corruption: shared=%u policy=%u\n", shared, policy);
        }
    }
    test_name = "invalid configuration";
    SDImageStore *s = NULL;
    SDImageConfig config = {CAP - 1, BLOCK, 1, 1, 2};
    CHECK(sdi_create("invalid.sqlite", config, &s) != 0);
    CHECK(access("invalid.sqlite", F_OK) < 0 && errno == ENOENT);
    config.capacity = CAP;
    config.policy = 6;
    CHECK(sdi_create("invalid.sqlite", config, &s) == EINVAL);
    CHECK(access("invalid.sqlite", F_OK) < 0 && errno == ENOENT);
}

// Force a real short journal write without consuming free disk or touching the
// parent process's limits. The previous committed checkpoint must still open.
static void capped_writer(void) {
    SDImageStore *s = NULL;
    SDImageConfig config = {CAP, BLOCK, 1, 1, 2};
    OK(sdi_create("capped.sqlite", config, &s));
    set_pattern(reference, CAP, 25);
    OK(sdi_write(s, 0, reference, CAP));
    OK(sdi_checkpoint(s));
    set_pattern(buffer, CAP, 87);
    OK(sdi_write(s, 0, buffer, CAP));

    struct rlimit previous;
    OK(getrlimit(RLIMIT_FSIZE, &previous));
    struct rlimit limited = previous;
    limited.rlim_cur = 8192;
    CHECK(signal(SIGXFSZ, SIG_IGN) != SIG_ERR);
    OK(setrlimit(RLIMIT_FSIZE, &limited));
    int error = sdi_sync(s);
    OK(setrlimit(RLIMIT_FSIZE, &previous));
    CHECK(error == EIO || error == ENOSPC || error == EFBIG);
    CHECK(sdi_counters(s).fatal_error == error && sdi_counters(s).last_error == error);
    SDImageCounters c = sdi_counters(s);
    CHECK(c.first_stage == SDI_SQL || c.first_stage == SDI_TRANSACTION);
    CHECK(c.first_sqlite && sdi_sql_error(c.first_sqlite) == error);
    expect_first(s, error, SDI_SYNC, c.first_stage, 0, 0, c.first_sqlite);
    // Restoring space cannot make this previously failed transaction durable.
    CHECK(sdi_sync(s) != 0);
    CHECK(sdi_write(s, 0, reference, BLOCK) != 0);
    CHECK(sdi_close(s) != 0);
}

static void failed_sync(const char *program) {
    test_name = "capped journal";
    char *args[] = { (char *)program, "--capped", NULL };
    pid_t pid;
    OK(posix_spawn(&pid, program, NULL, NULL, args, environ));
    int status;
    CHECK(waitpid(pid, &status, 0) == pid && WIFEXITED(status) && WEXITSTATUS(status) == 0);
    SDImageStore *s = NULL;
    OK(sdi_open("capped.sqlite", &s));
    set_pattern(reference, CAP, 25);
    read_all(s);
    OK(sdi_verify(s));
    OK(sdi_close(s));
    fprintf(stderr, "Passed recovery after a capped WAL commit.\n");
}

static void sparse_import(void) {
    test_name = "sparse seed";
    SDImageConfig cfg = {512 * 1024 * 1024, BLOCK, 1, 1, 2};
    int fd = open("seed.raw", O_CREAT | O_EXCL | O_WRONLY, 0600);
    CHECK(fd >= 0 && ftruncate(fd, (off_t)cfg.capacity) == 0);
    set_pattern(reference, BLOCK, 192);
    CHECK(pwrite(fd, reference, BLOCK, 0) == BLOCK);
    CHECK(pwrite(fd, reference + 1, 621, (off_t)cfg.capacity - 621) == 621);
    OK(close(fd));
    SDImageStore *s = NULL;
    OK(sdi_create("sparse.sqlite", cfg, &s));
    OK(sdi_import_seed(s, "seed.raw"));
    CHECK(sdi_import_seed(s, "seed.raw") != 0);
    OK(sdi_close(s));
    OK(sdi_open("sparse.sqlite", &s));
    OK(sdi_read(s, 0, buffer, BLOCK));
    CHECK(!memcmp(buffer, reference, BLOCK));
    OK(sdi_read(s, cfg.capacity / 2, buffer, BLOCK));
    CHECK(!memcmp(buffer, zeros, BLOCK));
    OK(sdi_read(s, cfg.capacity - BLOCK, buffer, BLOCK));
    CHECK(!memcmp(buffer, zeros, BLOCK - 621));
    CHECK(!memcmp(buffer + BLOCK - 621, reference + 1, 621));
    OK(sdi_verify(s));
    OK(sdi_close(s));
    CHECK(scalar("sparse.sqlite", "SELECT count(*) FROM blocks") == 2);
}
// High bits of a logical byte address must survive every layer, including
// SQLite slot numbers, the occupancy map and a partial rewrite after reopen.
// Only bounded windows of this sparse image contain test data.
static void large_offsets(void) {
    const uint64_t capacity = 1ULL << 42;
    const uint64_t points[] = {
        0, 1ULL << 31, 1ULL << 32, 1ULL << 33, 70000000000ULL, 180000000000ULL,
        1ULL << 38, 1ULL << 40, 1ULL << 41, capacity
    };
    enum { windows = sizeof points / sizeof points[0], length = CAP };
    static uint8_t expected[windows][length];
    uint64_t starts[windows];
    for (size_t i = 0; i < windows; i++) {
        starts[i] = !i ? 0 : points[i] - (i == windows - 1 ? length : length / 2);
    }
    unsigned runs = 0;
    for (unsigned shared = 0; shared <= 1; shared++) {
        for (unsigned block = 4096; block <= 131072; block *= 2) {
            char path[64];
            snprintf(path, sizeof path, "large-%u-%u.sqlite", shared, block);
            test_name = path;
            SDImageConfig cfg = {capacity, block, 3, shared, shared ? 2u : 1u};
            SDImageStore *s = NULL;
            OK(sdi_create(path, cfg, &s));
            for (unsigned i = 0; i < windows; i++) {
                memset(expected[i], (int)(i + 1), length);
                set_pattern(expected[i] + length / 3, length / 3, i + 10);
                OK(sdi_write(s, starts[i], expected[i], length));
            }
            OK(sdi_sync(s));
            CHECK(sdi_write(s, capacity - 1, zeros, 2) == EINVAL);
            CHECK(sdi_read(s, UINT64_MAX - 4, buffer, 9) == EINVAL);
            OK(sdi_close(s));
            for (unsigned cycle = 0; cycle < 2; cycle++) {
                OK(sdi_open(path, &s));
                for (unsigned i = 0; i < windows; i++) {
                    OK(sdi_read(s, starts[i], buffer, length));
                    CHECK(!memcmp(buffer, expected[i], length));
                    uint64_t hole = starts[i] ? starts[i] - length : length;
                    OK(sdi_read(s, hole, buffer, length));
                    CHECK(!memcmp(buffer, zeros, length));
                    if (!cycle) {
                        const size_t offset = length / 2 - 19;
                        memset(expected[i] + offset, 0, 53);
                        OK(sdi_write(s, starts[i] + offset, zeros, 53));
                    }
                }
                OK(sdi_checkpoint(s));
                OK(sdi_verify(s));
                OK(sdi_close(s));
            }
            struct stat info;
            CHECK(stat(path, &info) == 0 && info.st_size < 16 * 1024 * 1024);
            runs++;
        }
    }
    fprintf(stderr, "Passed sparse 4 TiB offset checks, %u configurations, %d windows each.\n", runs, windows);
}

#include "measure.inc"

int main(int argc, char **argv) {
    test_name = "writer";
    if (argc == 2 && !strcmp(argv[1], "--capped")) {
        capped_writer();
        return 0;
    }
    if (argc == 3 && !strcmp(argv[1], "--writer")) {
        // Child arguments name only disposable files in the current work directory.
        CHECK(strlen(argv[2]) == strlen("recovery-0-0.sqlite"));
        CHECK(!strncmp(argv[2], "recovery-", 9) && strchr("01", argv[2][9]) &&
              argv[2][10] == '-' && strchr("012345", argv[2][11]) && !strcmp(argv[2] + 12, ".sqlite"));
        crash_writer(argv[2]);
        return 2;
    }
    CHECK(argc == 1 || (argc == 2 && !strcmp(argv[1], "--benchmark")));
    failed_sync(argv[0]);
    recovery(argv[0]);
    sparse_import();
    large_offsets();
    test_slot_index();
    test_image_config();
    test_stale_writer();
    test_diagnostics();
    for (unsigned shared = 0; shared <= 1; shared++) test_missing_mapping(shared);
    for (unsigned policy = 1; policy <= 5; policy++) if (sd_policy_available(policy))
        for (unsigned kib = 32; kib <= 128; kib *= 2) test_parallel_rollback(kib, policy);
    fprintf(stderr, "All direct-store recovery checks passed.\n");
    if (argc == 2) benchmark();
    return 0;
}
