// Private to the disposable trial process. Keep SQLite's native file and all
// its locks, shared memory, sync flags and platform-specific methods intact.
#include <sqlite3.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

typedef struct {
    sqlite3_file outer;
    const char *kind;
    // Native szOsFile bytes follow the wrapper in SQLite's file allocation.
} FaultFile;

static sqlite3_vfs *native;
static sqlite3_vfs wrapper;
static const char *phase;
static const char *action;
static int ordinal, target;

static sqlite3_file *inner(sqlite3_file *file) {
    return (sqlite3_file *)((FaultFile *)file + 1);
}

static void fail(const char *message) {
    fprintf(stderr, "%s\n", message);
    exit(2);
}

// Target zero is a recording pass. A replay can perturb exactly one call.
// Flush the event before _exit so the parent can reject a shifted trace.
static int selected(sqlite3_file *f, const char *op, sqlite3_int64 offset, int length) {
    if (!phase) return 0;
    ordinal++;
    if (target && ordinal != target) return 0;
    printf("event %d %s %s %s %lld %d\n", ordinal, phase, ((FaultFile *)f)->kind,
           op, (long long)offset, length);
    if (!target) return 0;
    if (!strcmp(action, "exit")) _exit(86);
    return 1;
}

static int read_file(sqlite3_file *f, void *out, int n, sqlite3_int64 off) {
    sqlite3_file *real = inner(f);
    if (!selected(f, "xRead", off, n)) return real->pMethods->xRead(real, out, n, off);
    memset(out, 0, (size_t)n);
    if (!strcmp(action, "short-read") || !strcmp(action, "tail-read")) {
        // A damaged suffix can leave the requested row readable, while
        // silently damaging a different record in the same pager buffer.
        int length = !strcmp(action, "tail-read") ? n - 16 : n / 2;
        if (length <= 0) fail("invalid prefix length");
        int rc = real->pMethods->xRead(real, out, length, off);
        if (rc != SQLITE_OK && rc != SQLITE_IOERR_SHORT_READ) fail("native prefix read failed");
        return SQLITE_IOERR_SHORT_READ;
    }
    if (strcmp(action, "read-error")) fail("unexpected read action");
    return SQLITE_IOERR_READ;
}

static int write_file(sqlite3_file *f, const void *in, int n, sqlite3_int64 off) {
    sqlite3_file *real = inner(f);
    if (!selected(f, "xWrite", off, n)) return real->pMethods->xWrite(real, in, n, off);
    if (!strcmp(action, "full")) return SQLITE_FULL;
    if (!strcmp(action, "short-write") || !strcmp(action, "torn-exit")) {
        if (n < 2 || real->pMethods->xWrite(real, in, n / 2, off) != SQLITE_OK)
            fail("native prefix write failed");
        if (!strcmp(action, "torn-exit")) _exit(86);
    } else if (strcmp(action, "write-error")) fail("unexpected write action");
    return SQLITE_IOERR_WRITE;
}

static int sync_file(sqlite3_file *f, int flags) {
    sqlite3_file *real = inner(f);
    if (!selected(f, "xSync", 0, flags)) return real->pMethods->xSync(real, flags);
    if (!strcmp(action, "synced-exit")) {
        if (real->pMethods->xSync(real, flags) != SQLITE_OK) fail("native sync failed");
        _exit(86);
    }
    if (strcmp(action, "sync-error")) fail("unexpected sync action");
    return SQLITE_IOERR_FSYNC;
}

static int truncate_file(sqlite3_file *f, sqlite3_int64 size) {
    sqlite3_file *real = inner(f);
    if (!selected(f, "xTruncate", size, 0)) return real->pMethods->xTruncate(real, size);
    if (strcmp(action, "truncate-error")) fail("unexpected truncate action");
    return SQLITE_IOERR_TRUNCATE;
}

static int close_file(sqlite3_file *f) {
    sqlite3_file *r = inner(f);
    f->pMethods = NULL;
    return r->pMethods->xClose(r);
}

static int file_size(sqlite3_file *f, sqlite3_int64 *size) {
    sqlite3_file *r = inner(f);
    return r->pMethods->xFileSize(r, size);
}

static int lock_file(sqlite3_file *f, int level) {
    sqlite3_file *r = inner(f);
    return r->pMethods->xLock(r, level);
}

static int unlock_file(sqlite3_file *f, int level) {
    sqlite3_file *r = inner(f);
    return r->pMethods->xUnlock(r, level);
}

static int reserved(sqlite3_file *f, int *out) {
    sqlite3_file *r = inner(f);
    return r->pMethods->xCheckReservedLock(r, out);
}

static int control(sqlite3_file *f, int op, void *arg) {
    sqlite3_file *r = inner(f);
    return r->pMethods->xFileControl(r, op, arg);
}

static int sector_size(sqlite3_file *f) {
    sqlite3_file *r = inner(f);
    return r->pMethods->xSectorSize(r);
}

static int characteristics(sqlite3_file *f) {
    sqlite3_file *r = inner(f);
    return r->pMethods->xDeviceCharacteristics(r);
}

static int shm_map(sqlite3_file *f, int page, int size, int extend, void volatile **address) {
    sqlite3_file *r = inner(f);
    return r->pMethods->xShmMap(r, page, size, extend, address);
}

static int shm_lock(sqlite3_file *f, int offset, int n, int flags) {
    sqlite3_file *r = inner(f);
    return r->pMethods->xShmLock(r, offset, n, flags);
}

static void shm_barrier(sqlite3_file *f) {
    sqlite3_file *r = inner(f);
    r->pMethods->xShmBarrier(r);
}

static int shm_unmap(sqlite3_file *f, int remove) {
    sqlite3_file *r = inner(f);
    return r->pMethods->xShmUnmap(r, remove);
}

static int fetch(sqlite3_file *f, sqlite3_int64 off, int n, void **out) {
    sqlite3_file *r = inner(f);
    if (r->pMethods->iVersion >= 3 && r->pMethods->xFetch)
        return r->pMethods->xFetch(r, off, n, out);
    *out = NULL;
    return SQLITE_OK;
}

static int unfetch(sqlite3_file *f, sqlite3_int64 off, void *ptr) {
    sqlite3_file *r = inner(f);
    if (r->pMethods->iVersion >= 3 && r->pMethods->xUnfetch)
        return r->pMethods->xUnfetch(r, off, ptr);
    return SQLITE_OK;
}

static const sqlite3_io_methods methods = {
    .iVersion = 3, .xClose = close_file, .xRead = read_file, .xWrite = write_file,
    .xTruncate = truncate_file, .xSync = sync_file, .xFileSize = file_size,
    .xLock = lock_file, .xUnlock = unlock_file, .xCheckReservedLock = reserved,
    .xFileControl = control, .xSectorSize = sector_size, .xDeviceCharacteristics = characteristics,
    .xShmMap = shm_map, .xShmLock = shm_lock, .xShmBarrier = shm_barrier,
    .xShmUnmap = shm_unmap, .xFetch = fetch, .xUnfetch = unfetch,
};

static int open_file(sqlite3_vfs *vfs, const char *name, sqlite3_file *f, int flags, int *out) {
    (void)vfs;
    if (!(flags & (SQLITE_OPEN_MAIN_DB | SQLITE_OPEN_WAL)))
        return native->xOpen(native, name, f, flags, out);
    f->pMethods = NULL;
    sqlite3_file *r = inner(f);
    memset(r, 0, (size_t)native->szOsFile);
    int rc = native->xOpen(native, name, r, flags, out);
    if (rc != SQLITE_OK) {
        if (r->pMethods) r->pMethods->xClose(r);
        return rc;
    }
    if ((flags & SQLITE_OPEN_MAIN_DB) && (r->pMethods->iVersion < 2 || !r->pMethods->xShmMap))
        fail("native VFS lacks WAL support");
    ((FaultFile *)f)->kind = flags & SQLITE_OPEN_WAL ? "wal" : "db";
    f->pMethods = &methods;
    return SQLITE_OK;
}

static void install_vfs(int index, const char *fault) {
    target = index;
    action = fault;
    native = sqlite3_vfs_find(NULL);
    if (!native) fail("native SQLite VFS unavailable");
    wrapper = *native;
    wrapper.zName = "smartdisk-iofault";
    wrapper.pNext = NULL;
    wrapper.szOsFile += (int)sizeof(FaultFile);
    wrapper.xOpen = open_file;
    if (sqlite3_vfs_register(&wrapper, 1) != SQLITE_OK || sqlite3_vfs_find(NULL) != &wrapper)
        fail("could not register test VFS");
}
