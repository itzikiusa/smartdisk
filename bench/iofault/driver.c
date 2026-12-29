// Standalone ImageStore process. Only "trial" installs the VFS shim.
#include "Internal.h"
#include "fault_vfs.h"

#include <limits.h>
#include <sys/stat.h>

enum { BLOCK = 4096, CAPACITY = 16 * BLOCK, PACKED_ROWS = 8 };
static enum { BASE, PACKED, RECOVERY } scenario;
static size_t request_offset, request_length;
static const char image[] = "image.sqlite";
static uint8_t before[CAPACITY], after[CAPACITY], actual[CAPACITY];

static void model(void) {
    if (scenario != BASE) {
        // Small, unique records share a leaf page. A partial rewrite must
        // decode slot 6 without changing the neighboring slot 0 at page end.
        for (size_t i = 0; i < PACKED_ROWS; i++)
            memset(before + i * BLOCK, (int)i + 1, BLOCK);
        memcpy(after, before, CAPACITY);
        request_offset = 6 * BLOCK + 123;
        request_length = 173;
        memset(after + request_offset, 0x6b, request_length);
        return;
    }
    uint32_t x = 0x12345678;
    for (size_t i = 0; i < CAPACITY; i++) {
        x = 1664525u * x + 1013904223u;
        before[i] = (uint8_t)(x >> 24);
    }
    // One request spans repeated data, holes and an incompressible block.
    // Preserve the final block, including when compaction moves its pages.
    memset(after, 0x6b, 2 * BLOCK);
    request_length = CAPACITY - BLOCK;
    memcpy(after + request_length - BLOCK, before, BLOCK);
    memcpy(after + request_length, before + request_length, BLOCK);
}

static void require_ok(const char *operation, int rc) {
    if (!rc) return;
    fprintf(stderr, "%s returned %d\n", operation, rc);
    exit(2);
}

static int scalar(sqlite3 *db, const char *sql) {
    sqlite3_stmt *st = NULL;
    require_ok("prepare fixture query", sqlite3_prepare_v2(db, sql, -1, &st, NULL));
    if (sqlite3_step(st) != SQLITE_ROW) fail("fixture query missing row");
    int value = sqlite3_column_int(st, 0);
    require_ok("finalize fixture query", sqlite3_finalize(st));
    return value;
}

static void seed(uint32_t policy, uint32_t shared) {
    SDImageConfig config = { .capacity = CAPACITY, .block_size = BLOCK,
        .policy = policy, .shared = shared, .profile = shared ? 2 : 1 };
    SDImageStore *store = NULL;
    require_ok("create", sdi_create(image, config, &store));
    memcpy(actual, before, CAPACITY);
    if (scenario == RECOVERY) {
        // Require two newer commits to survive reconstruction of the WAL index.
        memset(actual, 0x71, BLOCK);
        memset(actual + BLOCK, 0x72, BLOCK);
    }
    require_ok("write seed", sdi_write(store, 0, actual, CAPACITY));
    require_ok("sync seed", sdi_sync(store));
    require_ok("checkpoint seed", sdi_checkpoint(store));
    int blocks = 0, objects = 0;
    if (scenario != BASE && policy) {
        int packed = scalar(store->db, shared ?
            "SELECT count(*) FROM objects WHERE length(payload) BETWEEN 33 AND 4095" :
            "SELECT count(*) FROM blocks WHERE length(payload) BETWEEN 33 AND 4095");
        if (packed != PACKED_ROWS) fail("fixture did not encode all compressed records");
        blocks = scalar(store->db, "SELECT rootpage FROM sqlite_schema WHERE name='blocks'");
        if (shared) objects = scalar(store->db, "SELECT rootpage FROM sqlite_schema WHERE name='objects'");
    }
    require_ok("close seed", sdi_close(store));
    printf("%s %s %s %s %d %d\n", sqlite3_libversion(), sqlite3_vfs_find(NULL)->zName,
           sdi_engine(), sdi_revision(), blocks, objects);
}

static long long wal_size(void) {
    struct stat st;
    if (stat("image.sqlite-wal", &st)) fail("missing WAL");
    return (long long)st.st_size;
}

static void stage_recovery(void) {
    SDImageStore *store = NULL;
    require_ok("open WAL seed", sdi_open(image, &store));
    for (int slot = 0; slot < 2; slot++) {
        require_ok("stage transaction", sdi_write(store, slot * BLOCK, before + slot * BLOCK, BLOCK));
        require_ok("sync transaction", sdi_sync(store));
        printf("%lld ", wal_size());
    }
    require_ok("stage uncommitted request",
               sdi_write(store, request_offset, after + request_offset, request_length));
    // Force uncommitted frames onto disk without adding a commit marker.
    require_ok("spill dirty pages", sqlite3_db_cacheflush(store->db));
    printf("%lld\n", wal_size());
    _exit(85);
}

static void check(void) {
    SDImageStore *store = NULL;
    require_ok("reopen", sdi_open(image, &store));
    require_ok("verify", sdi_verify(store));
    require_ok("read", sdi_read(store, 0, actual, CAPACITY));
    require_ok("close", sdi_close(store));
    if (!memcmp(before, actual, CAPACITY)) puts("old");
    else if (!memcmp(after, actual, CAPACITY)) puts("new");
    else fail("recovered image matches neither complete transaction");
}

static int result(int rc) {
    printf("result %s %d\n", phase, rc);
    return rc;
}

static void evict(SDImageStore *store) {
    // sdi_open validates all mappings, warming exactly the page we need to
    // exercise. Release clean pages in this test connection only. The trace
    // must subsequently include the target leaf read before any injection.
    if (scenario != BASE)
        require_ok("evict pager cache",
                   sqlite3_file_control(store->db, "main", SQLITE_FCNTL_RESET_CACHE, NULL));
}

static void trial(int index, const char *fault) {
    SDImageStore *store = NULL;
    install_vfs(index, fault);
    phase = "open";
    if (result(sdi_open(image, &store))) return;

    evict(store);
    phase = "read";
    size_t length = scenario == BASE ? 2 * BLOCK : CAPACITY;
    if (result(sdi_read(store, 0, actual, length))) goto cleanup;
    if (memcmp(actual, before, length)) fail("successful pre-write read returned incorrect data");

    if (scenario == RECOVERY) goto checkpoint;
    evict(store);
    phase = "write";
    if (result(sdi_write(store, request_offset, after + request_offset, request_length))) goto cleanup;
    phase = "sync";
    if (result(sdi_sync(store))) {
        // A failed COMMIT may be ambiguous on disk. Acknowledging any later
        // request on the same handle would hide this from the caller.
        phase = "retry-sync";
        if (!result(sdi_sync(store))) fail("sync succeeded after a failed commit");
        phase = "retry-read";
        if (!result(sdi_read(store, 0, actual, BLOCK))) fail("read succeeded after a failed commit");
        phase = "retry-write";
        if (!result(sdi_write(store, 0, after, BLOCK))) fail("write succeeded after a failed commit");
        phase = "close";
        if (!result(sdi_close(store))) fail("close succeeded after a failed commit");
        return;
    }
checkpoint:
    phase = "checkpoint";
    if (result(sdi_checkpoint(store))) goto cleanup;
    if (scenario == BASE) {
        phase = "compact";
        if (result(sdi_compact(store))) goto cleanup;
    }
    evict(store);
    phase = "readback";
    if (result(sdi_read(store, 0, actual, CAPACITY))) goto cleanup;
    if (memcmp(actual, scenario == RECOVERY ? before : after, CAPACITY))
        fail("successful post-sync read returned incorrect data");

cleanup:
    phase = "close";
    result(sdi_close(store));
}

int main(int argc, char **argv) {
    // The runner supplies a fresh, private working directory for every case.
    // No CLI argument is interpreted as an image or directory path.
    char cwd[PATH_MAX];
    const char *expected = getenv("SMARTDISK_IOFAULT_DIR");
    struct stat st;
    if (!expected || !getcwd(cwd, sizeof(cwd)) || strcmp(expected, cwd) ||
        !strstr(cwd, "/smartdisk-iofault-") || stat(".", &st) ||
        st.st_uid != geteuid() || (st.st_mode & 077)) fail("private test directory required");
    umask(077);
    setvbuf(stdout, NULL, _IONBF, 0);
    if (argc == 2 && !strcmp(argv[1], "policy-count")) {
        // Use the runtime OS, independent of Python's deployment target.
        // A missing codec on a supported host must be a failed preflight.
        int count = 4;
        if (__builtin_available(macOS 27.0, *)) count = 6;
        for (int policy = 0; policy < 6; policy++)
            if (sd_policy_available(policy) != (policy < count)) fail("unexpected host codec support");
        printf("%d\n", count);
        return 0;
    }
    if (argc < 3) fail("scenario required");
    if (!strcmp(argv[argc - 1], "packed")) scenario = PACKED;
    else if (!strcmp(argv[argc - 1], "recovery")) scenario = RECOVERY;
    else if (strcmp(argv[argc - 1], "base")) fail("unknown scenario");
    model();
    if (argc == 5 && !strcmp(argv[1], "seed")) {
        seed((uint32_t)atoi(argv[2]), (uint32_t)atoi(argv[3]));
    } else if (argc == 3 && !strcmp(argv[1], "stage") && scenario == RECOVERY) {
        stage_recovery();
    } else if (argc == 5 && !strcmp(argv[1], "trial")) {
        trial(atoi(argv[2]), argv[3]);
    } else if (argc == 3 && !strcmp(argv[1], "check")) {
        check();
    } else fail("unexpected driver arguments");
    return 0;
}
