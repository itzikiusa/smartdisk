// Keep the system VFS (including native WAL locks and F_FULLFSYNC), but
// distinguish real end-of-file probes from incomplete reads of existing data.
// SQLite can otherwise consume a zero-filled suffix and later commit the
// damaged neighboring cells on the same page. See bench/iofault's packed case.
#include "Internal.h"
#include <limits.h>
#include <string.h>

#ifdef SMARTDISK_PROFILE
#include "../../bench/profile/trace.h"
#endif

typedef struct {
    sqlite3_file base;
    int is_main;
#ifdef SMARTDISK_PROFILE
    SDTraceFile trace_file;
#endif
    // SQLite allocates the native file object immediately after this header.
} CheckedFile;

static sqlite3_file *underlying(sqlite3_file *f) {
    return (sqlite3_file *)((CheckedFile *)f + 1);
}

static int checked_read(sqlite3_file *f, void *out, int n, sqlite3_int64 offset) {
    sqlite3_file *r = underlying(f);
    int rc = r->pMethods->xRead(r, out, n, offset);
    if (rc != SQLITE_IOERR_SHORT_READ) return rc;
    sqlite3_int64 size = 0;
    if (offset < 0 || n <= 0 || r->pMethods->xFileSize(r, &size) != SQLITE_OK || size < 0)
        return SQLITE_IOERR_READ;
    if (offset < size && (n <= size - offset || ((CheckedFile *)f)->is_main)) {
        return SQLITE_IOERR_READ;
    }
    // New empty files, EOF probes and a partial last WAL frame after an
    // interruption retain the platform's normal SQLite behavior.
    return rc;
}

static int checked_close(sqlite3_file *f) {
    sqlite3_file *r = underlying(f);
    f->pMethods = NULL;
    return r->pMethods->xClose(r);
}

// No mapped reads. Every main database and WAL read must go through xRead.
// Delegate other operations on the original native handle with unmodified
// arguments. Only main database files require shared memory methods.
static int write_data(sqlite3_file *f, const void *b, int n, sqlite3_int64 off) {
    sqlite3_file *r = underlying(f);
    return r->pMethods->xWrite(r, b, n, off);
}
static int resize(sqlite3_file *f, sqlite3_int64 size) {
    sqlite3_file *r = underlying(f);
    return r->pMethods->xTruncate(r, size);
}
static int flush(sqlite3_file *f, int flags) {
    sqlite3_file *r = underlying(f);
#ifdef SMARTDISK_PROFILE
    uint64_t start = sd_barrier_clock();
#endif
    int rc = r->pMethods->xSync(r, flags);
#ifdef SMARTDISK_PROFILE
    sd_trace_xsync(start, ((CheckedFile *)f)->trace_file, flags, rc);
#endif
    return rc;
}
static int file_size(sqlite3_file *f, sqlite3_int64 *size) {
    sqlite3_file *r = underlying(f);
    return r->pMethods->xFileSize(r, size);
}
static int lock(sqlite3_file *f, int level) {
    sqlite3_file *r = underlying(f);
    return r->pMethods->xLock(r, level);
}
static int unlock(sqlite3_file *f, int level) {
    sqlite3_file *r = underlying(f);
    return r->pMethods->xUnlock(r, level);
}
static int reserved(sqlite3_file *f, int *result) {
    sqlite3_file *r = underlying(f);
    return r->pMethods->xCheckReservedLock(r, result);
}
static int control(sqlite3_file *f, int op, void *arg) {
    sqlite3_file *r = underlying(f);
    return r->pMethods->xFileControl(r, op, arg);
}
static int sector(sqlite3_file *f) {
    sqlite3_file *r = underlying(f);
    return r->pMethods->xSectorSize(r);
}
static int device(sqlite3_file *f) {
    sqlite3_file *r = underlying(f);
    return r->pMethods->xDeviceCharacteristics(r);
}
static int shm_map(sqlite3_file *f, int i, int n, int extend, void volatile **address) {
    sqlite3_file *r = underlying(f);
    return r->pMethods->xShmMap(r, i, n, extend, address);
}
static int shm_lock(sqlite3_file *f, int off, int n, int flags) {
    sqlite3_file *r = underlying(f);
    return r->pMethods->xShmLock(r, off, n, flags);
}
static void shm_barrier(sqlite3_file *f) {
    sqlite3_file *r = underlying(f);
    r->pMethods->xShmBarrier(r);
}
static int shm_unmap(sqlite3_file *f, int remove) {
    sqlite3_file *r = underlying(f);
    return r->pMethods->xShmUnmap(r, remove);
}

static const sqlite3_io_methods checked_methods = {
    .iVersion = 2, .xClose = checked_close, .xRead = checked_read, .xWrite = write_data,
    .xTruncate = resize, .xSync = flush, .xFileSize = file_size,
    .xLock = lock, .xUnlock = unlock, .xCheckReservedLock = reserved,
    .xFileControl = control, .xSectorSize = sector, .xDeviceCharacteristics = device,
    .xShmMap = shm_map, .xShmLock = shm_lock, .xShmBarrier = shm_barrier, .xShmUnmap = shm_unmap
};

static sqlite3_vfs *system_vfs;
static sqlite3_vfs checked;
static pthread_once_t once = PTHREAD_ONCE_INIT;
static int registered = SQLITE_ERROR;

static int checked_open(sqlite3_vfs *vfs, const char *name, sqlite3_file *f, int flags, int *out) {
    (void)vfs;
    if (!(flags & (SQLITE_OPEN_MAIN_DB | SQLITE_OPEN_WAL | SQLITE_OPEN_MAIN_JOURNAL)))
        return system_vfs->xOpen(system_vfs, name, f, flags, out);
    f->pMethods = NULL;
    sqlite3_file *r = underlying(f);
    memset(r, 0, (size_t)system_vfs->szOsFile);
    int rc = system_vfs->xOpen(system_vfs, name, r, flags, out);
    if (rc != SQLITE_OK) {
        if (r->pMethods) r->pMethods->xClose(r);
        return rc;
    }
    if ((flags & SQLITE_OPEN_MAIN_DB) &&
        (r->pMethods->iVersion < 2 || !r->pMethods->xShmMap || !r->pMethods->xShmLock ||
         !r->pMethods->xShmBarrier || !r->pMethods->xShmUnmap)) {
        r->pMethods->xClose(r);
        return SQLITE_CANTOPEN;
    }
    ((CheckedFile *)f)->is_main = flags & SQLITE_OPEN_MAIN_DB;
#ifdef SMARTDISK_PROFILE
    ((CheckedFile *)f)->trace_file = flags & SQLITE_OPEN_WAL ? SD_TRACE_WAL :
        flags & SQLITE_OPEN_MAIN_DB ? SD_TRACE_MAIN : SD_TRACE_OTHER;
#endif
    f->pMethods = &checked_methods;
    return SQLITE_OK;
}

static void register_checked(void) {
    system_vfs = sqlite3_vfs_find(NULL);
    if (!system_vfs || system_vfs->szOsFile > INT_MAX - (int)sizeof(CheckedFile)) return;
    checked = *system_vfs;
    checked.pNext = NULL;
    checked.zName = "com.itzikiusa.smartdisk.checked-v3";
    checked.szOsFile += (int)sizeof(CheckedFile);
    checked.xOpen = checked_open;
    if (!sqlite3_vfs_find(checked.zName)) registered = sqlite3_vfs_register(&checked, 0);
}

int sdi_connect_checked(const char *path, sqlite3 **db, int flags) {
    if (pthread_once(&once, register_checked) || registered != SQLITE_OK) return SQLITE_CANTOPEN;
    return sqlite3_open_v2(path, db, flags, checked.zName);
}
