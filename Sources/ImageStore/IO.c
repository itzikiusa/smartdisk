#include "Internal.h"
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/mount.h>
#include <time.h>
#include <unistd.h>

#ifdef SMARTDISK_PROFILE
#include "../../bench/profile/trace.c"
#else
#define SD_TRACE_BEGIN(kind, off, len) ((void)0)
#define SD_TRACE_END(result) (result)
#define SD_BARRIER_ENTER(kind) ((void)0)
#define SD_BARRIER_LEAVE() ((void)0)
#define sd_trace_commit_begin(dirty) ((void)0)
#define sd_trace_commit_end(error) ((void)0)
#endif

const char *sdi_engine(void) {
#ifdef SD_RUST_ENGINE
    return "rust";
#else
    return "blood";
#endif
}

const char *sdi_revision(void) { return SMARTBLOCKS_BUILD_ID; }

SDImageCounters sdi_counters(SDImageStore *s) {
    if (!s) return (SDImageCounters){0};
    pthread_mutex_lock(&s->mutex);
    SDImageCounters result = s->counters;
    result.fatal_error = s->fatal;
    pthread_mutex_unlock(&s->mutex);
    return result;
}

// Keep an error visible to the owner after the OS retries the operation.
// A subsequent successful flush cannot prove that a failed write was retried.
static void note_error(SDImageStore *s, int error, int operation, uint64_t offset, size_t length) {
    if (!s->counters.first_error) {
        s->counters.first_error = error;
        s->counters.first_operation = operation;
        s->counters.first_offset = offset;
        s->counters.first_length = length;
        s->counters.first_stage = s->failure.stage;
        s->counters.first_sqlite = s->failure.sqlite;
    }
    s->counters.errors++;
    s->counters.last_error = error;
}

static int transaction(SDImageStore *s, const char *sql) {
    return sdi_io_result(s, SDI_TRANSACTION, sqlite3_exec(s->db, sql, NULL, NULL, NULL));
}

// SQLite can roll a transaction back implicitly, even on a read or on
// SAVEPOINT. No later BEGIN may hide the loss of acknowledged unstable data.
static int batch_state(SDImageStore *s, int error) {
    if (s->fatal) return s->fatal;
    if (s->dirty && sqlite3_get_autocommit(s->db)) s->fatal = error ? error : EIO;
    return s->fatal ? s->fatal : error;
}

// A stable write or COMMIT always passes through this barrier. Previously
// acknowledged *unstable* writes must never be silently committed after an I/O
// error has discarded them. Latch that failure until the store is reopened.
int sdi_finish_batch(SDImageStore *s) {
    int error = batch_state(s, 0);
    if (error || sqlite3_get_autocommit(s->db)) return error;
    uint64_t start = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    if (s->dirty) error = sdi_save_manifest(s);
    if (!error) {
        sd_trace_commit_begin(s->dirty);
        error = transaction(s, "COMMIT");
        sd_trace_commit_end(error);
    }
    s->counters.commit_ns += clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - start;
    if (error) return s->fatal = error;
    if (s->dirty) s->counters.commits++;
    s->committed = s->manifest;
    s->dirty = 0;
    return 0;
}

int sdi_sync(void *context) {
    SDImageStore *s = context;
    if (!s) return EINVAL;
    pthread_mutex_lock(&s->mutex);
    s->failure = (SDIFailure){SDI_TRANSACTION, 0};
    SD_BARRIER_ENTER(SYNC);
    int error = sdi_finish_batch(s);
    SD_BARRIER_LEAVE();
    s->counters.syncs++;
    if (error) note_error(s, error, SDI_SYNC, 0, 0);
    pthread_mutex_unlock(&s->mutex);
    return error;
}

int sdi_checkpoint(SDImageStore *s) {
    if (!s) return EINVAL;
    pthread_mutex_lock(&s->mutex);
    s->failure = (SDIFailure){SDI_TRANSACTION, 0};
    SD_BARRIER_ENTER(CHECKPOINT);
    int error = sdi_finish_batch(s);
    if (!error) {
        uint64_t start = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
        int rc = sqlite3_wal_checkpoint_v2(s->db, NULL, SQLITE_CHECKPOINT_TRUNCATE, NULL, NULL);
        error = sdi_io_result(s, SDI_SQL, rc);
        s->counters.checkpoint_ns += clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - start;
    }
    SD_BARRIER_LEAVE();
    if (error && error != EBUSY) note_error(s, error, SDI_CHECKPOINT, 0, 0);
    pthread_mutex_unlock(&s->mutex);
#ifdef SMARTDISK_PROFILE
    sd_trace_flush();
#endif
    return error;
}

static bool valid_range(SDImageStore *s, uint64_t offset, const void *buffer, size_t length) {
    return s && (buffer || !length) && offset <= s->config.capacity &&
           length <= s->config.capacity - offset;
}

int sdi_read_locked(SDImageStore *s, uint64_t off, void *dst, size_t size) {
    uint64_t start = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    int error = batch_state(s, 0);
    if (!error) {
        s->callback_error = 0;
        int ok = sdi_decode_request(s, off, dst, size);
        if (ok != 1) error = s->callback_error ? s->callback_error : sdi_failure(s, SDI_ENGINE, EIO);
        error = batch_state(s, error);
    }
    s->counters.read_ns += clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - start;
    return error;
}

int sdi_read(void *context, uint64_t offset, void *dst, size_t length) {
    SD_TRACE_BEGIN('R', offset, length);
    SDImageStore *s = context;
    if (!valid_range(s, offset, dst, length)) return SD_TRACE_END(EINVAL);
    if (!length) return SD_TRACE_END(0);
    pthread_mutex_lock(&s->mutex);
    s->failure = (SDIFailure){SDI_TRANSACTION, 0};
    int error = sdi_read_locked(s, offset, dst, length);
    s->counters.reads++;
    if (error) note_error(s, error, SDI_READ, offset, length);
    else s->counters.read_bytes += length;
    pthread_mutex_unlock(&s->mutex);
    return SD_TRACE_END(error);
}

static int write_locked(SDImageStore *s, uint64_t offset, const void *src, size_t length,
                        void (*task)(void *), void *argument) {
    int error = batch_state(s, 0);
    if (error) return error;
    if (sqlite3_get_autocommit(s->db)) {
        // Capacity inside APFS is virtual. Keep space on the actual host for
        // WAL checkpoints, a clean eject and other apps, even on sparse images.
        struct statfs host;
        if (fstatfs(s->host_fd, &host)) return sdi_failure(s, SDI_HOST, errno);
        if (host.f_bavail * (uint64_t)host.f_bsize < s->reserve) return sdi_failure(s, SDI_HOST, ENOSPC);
        error = transaction(s, "BEGIN IMMEDIATE");
        if (error) return error;
    }
    // All mounted requests fit this undo buffer, including both boundary
    // blocks. Larger direct API requests require one bit per touched slot.
    size_t first = offset / s->config.block_size / 8;
    size_t bytes = (offset + length - 1) / s->config.block_size / 8 - first + 1;
    uint8_t local[64];
    uint8_t *before = bytes <= sizeof local ? local : malloc(bytes);
    if (!before) return sdi_failure(s, SDI_HOST, ENOMEM);
    error = transaction(s, "SAVEPOINT request");
    if (error) {
        if (before != local) free(before);
        return batch_state(s, error);
    }
    memcpy(before, s->allocated + first, bytes);
    SDHash previous = s->manifest;
    s->callback_error = 0;
    // The enclosing interval counts parallel lanes once. Only the serial
    // caller can fetch a partial block or save a result to SQLite.
    uint64_t fetched = s->counters.fetch_ns;
    uint64_t start = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    int ok = sdi_encode_request(s, offset, src, length, task, argument);
    s->counters.encode_ns += clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - start;
    s->counters.write_fetch_ns += s->counters.fetch_ns - fetched;
    if (ok != 1) memcpy(s->allocated + first, before, bytes);
    if (before != local) free(before);
    if (ok != 1) {
        s->manifest = previous;
        error = s->callback_error ? s->callback_error : sdi_failure(s, SDI_ENGINE, EIO);
        // Rollback must not replace the original cause in the diagnostic.
        if (sqlite3_get_autocommit(s->db) ||
            sdi_exec(s->db, "ROLLBACK TO request; RELEASE request")) s->fatal = error;
        return batch_state(s, error);
    }
    error = transaction(s, "RELEASE request");
    if (error) return s->fatal = error;
    s->dirty += length;
    return s->dirty >= 8 * 1024 * 1024 ? sdi_finish_batch(s) : batch_state(s, 0);
}

int sdi_write(void *context, uint64_t offset, const void *src, size_t length) {
    return sdi_write_with_task(context, offset, src, length, NULL, NULL);
}

int sdi_write_with_task(void *context, uint64_t offset, const void *src, size_t length,
                        void (*task)(void *), void *argument) {
    SD_TRACE_BEGIN('W', offset, length);
    SDImageStore *s = context;
    if (!valid_range(s, offset, src, length)) return SD_TRACE_END(EINVAL);
    if (!length) return SD_TRACE_END(0);
    pthread_mutex_lock(&s->mutex);
    s->failure = (SDIFailure){SDI_TRANSACTION, 0};
    uint64_t committed = s->counters.commit_ns;
    uint64_t start = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    SD_BARRIER_ENTER(AUTO);
    int error = write_locked(s, offset, src, length, task, argument);
    SD_BARRIER_LEAVE();
    s->counters.write_ns += clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - start;
    s->counters.write_commit_ns += s->counters.commit_ns - committed;
    s->counters.writes++;
    if (error) note_error(s, error, SDI_WRITE, offset, length);
    else s->counters.written_bytes += length;
    pthread_mutex_unlock(&s->mutex);
    return SD_TRACE_END(error);
}

// Import only allocated extents of an empty APFS image, before it is mounted.
// A 256 GiB capacity does not require staging 256 GiB of zeros.
int sdi_import_seed(SDImageStore *s, const char *path) {
    if (!s || !s->new_image || !path) return EINVAL;
    s->new_image = false;
    int fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) return errno;
    struct stat info;
    int error = 0;
    if (fstat(fd, &info) != 0) error = errno;
    else if (!S_ISREG(info.st_mode) || (uint64_t)info.st_size != s->config.capacity) error = EINVAL;
    const size_t chunk = 1024 * 1024;
    uint8_t *buffer = malloc(chunk);
    if (!buffer) error = ENOMEM;
    off_t position = 0;
    while (!error && position < info.st_size) {
        off_t start = lseek(fd, position, SEEK_DATA);
        if (start < 0) { if (errno != ENXIO) error = errno; break; }
        if (start >= info.st_size) break;
        off_t end = lseek(fd, start, SEEK_HOLE);
        if (end < 0) { error = errno; break; }
        if (start < position || end <= start || end > info.st_size) { error = EIO; break; }
        position = start;
        while (position < end) {
            size_t length = (size_t)(end - position);
            if (length > chunk) length = chunk;
            ssize_t n = pread(fd, buffer, length, position);
            if (n < 0 && errno == EINTR) continue;
            if (n <= 0) { error = n ? errno : EIO; break; }
            error = sdi_write(s, (uint64_t)position, buffer, (size_t)n);
            if (error) break;
            position += n;
        }
    }
    free(buffer);
    close(fd);
    if (!error && !position) error = EINVAL;
    return error ? error : sdi_checkpoint(s);
}

// Also runs inside the compaction transaction, before moved pages can replace
// the last known-good data. Never finish a batch or commit in this function.
static int verify_locked(SDImageStore *s) {
    int error = sdi_check_manifest(s);
    sqlite3_stmt *st = NULL;
    if (!error) error = sdi_sql_error(sqlite3_prepare_v2(s->db, "PRAGMA integrity_check", -1, &st, NULL));
    if (!error) {
        if (sqlite3_step(st) != SQLITE_ROW || !sqlite3_column_text(st, 0) ||
            strcmp((const char *)sqlite3_column_text(st, 0), "ok") != 0) error = EILSEQ;
    }
    sqlite3_finalize(st);
    st = NULL;
    // Catch orphaned objects and references that are inconsistent with the layout.
    const char *invalid = s->config.shared ?
        "SELECT 1 FROM objects o WHERE NOT EXISTS (SELECT 1 FROM blocks b WHERE b.digest=o.digest)"
        " UNION ALL SELECT 1 FROM blocks WHERE payload IS NOT NULL LIMIT 1" :
        "SELECT 1 FROM objects UNION ALL SELECT 1 FROM blocks WHERE payload IS NULL LIMIT 1";
    if (!error) error = sdi_sql_error(sqlite3_prepare_v2(s->db, invalid, -1, &st, NULL));
    if (!error && sqlite3_step(st) != SQLITE_DONE) error = EILSEQ;
    sqlite3_finalize(st);
    st = NULL;
    if (!error) error = sdi_sql_error(sqlite3_prepare_v2(s->db, "SELECT slot FROM blocks ORDER BY slot", -1, &st, NULL));
    uint8_t *out = malloc(s->config.block_size);
    if (!out) error = ENOMEM;
    while (!error) {
        int rc = sqlite3_step(st);
        if (rc == SQLITE_DONE) break;
        if (rc != SQLITE_ROW) { error = sdi_sql_error(rc); break; }
        uint64_t slot = (uint64_t)sqlite3_column_int64(st, 0);
        if (slot >= s->config.capacity / s->config.block_size) { error = EILSEQ; break; }
        error = sdi_read_locked(s, slot * s->config.block_size, out, s->config.block_size);
    }
    free(out);
    sqlite3_finalize(st);
    return error;
}

int sdi_verify(SDImageStore *s) {
    if (!s) return EINVAL;
    pthread_mutex_lock(&s->mutex);
    int error = sdi_finish_batch(s);
    if (!error) error = verify_locked(s);
    pthread_mutex_unlock(&s->mutex);
    return error;
}

// One read snapshot, with a tagged control row for the independent mapping
// count. SQLite can get a BLOB's length without reading its overflow pages.
// Count references in the digest index to avoid sorting or materializing them.
static int sharing_locked(SDImageStore *s, SDISharing *out) {
    int error = batch_state(s, 0);
    if (error) return error;
    if (!sqlite3_get_autocommit(s->db)) return EBUSY;
    const char *sql = s->config.shared ?
        "SELECT 0,count(*),count(*) FILTER (WHERE payload IS NOT NULL OR slot<0 OR slot>=?1) FROM blocks"
        " UNION ALL SELECT 1,(SELECT count(*) FROM blocks INDEXED BY block_by_digest"
        " WHERE digest=o.digest),length(o.payload) FROM objects o" :
        "SELECT 0,(SELECT count(*) FROM blocks),EXISTS(SELECT 1 FROM objects)"
        " UNION ALL SELECT 1,slot >= 0 AND slot < ?1,length(payload) FROM blocks";
    uint64_t limit = s->config.capacity / s->config.block_size;
    sqlite3_stmt *st = NULL;
    int rc = sqlite3_prepare_v2(s->db, sql, -1, &st, NULL);
    if (rc == SQLITE_OK) rc = sqlite3_bind_int64(st, 1, (sqlite3_int64)limit);
    SDISharing tally = {0};
    uint64_t mapped = UINT64_MAX;
    if (rc == SQLITE_OK) rc = sqlite3_step(st);
    for (; rc == SQLITE_ROW; rc = sqlite3_step(st)) {
        if (sqlite3_column_type(st, 1) != SQLITE_INTEGER || sqlite3_column_type(st, 2) != SQLITE_INTEGER) {
            error = EILSEQ;
            break;
        }
        uint64_t refs = (uint64_t)sqlite3_column_int64(st, 1);
        uint64_t size = (uint64_t)sqlite3_column_int64(st, 2);
        if (sqlite3_column_int(st, 0) == 0) {
            if (mapped != UINT64_MAX || refs > limit || size) { error = EILSEQ; break; }
            mapped = refs;
            continue;
        }
        // A valid contribution is bounded by the remaining logical capacity.
        // Reject orphans and malformed sizes before multiplying in C.
        bool compressed = size < s->config.block_size;
        if (!refs || refs > limit - tally.slots || size > s->config.block_size ||
            (compressed && (!s->config.policy || size <= sizeof(SDHash)))) {
            error = EILSEQ;
            break;
        }
        tally.slots += refs;
        tally.objects++;
        tally.stored_bytes += size;
        tally.unshared_bytes += refs * size;
    }
    if (!error && rc != SQLITE_DONE) error = sdi_sql_error(rc);
    int finalized = sqlite3_finalize(st);
    if (!error) error = sdi_sql_error(finalized);
    if (!error && mapped != tally.slots) error = EILSEQ;  // Missing object
    if (!error) *out = tally;
    return error;
}

int sdi_sharing(SDImageStore *s, SDISharing *out) {
    if (!out) return EINVAL;
    *out = (SDISharing){0};
    if (!s) return EINVAL;
    pthread_mutex_lock(&s->mutex);
    int error = sharing_locked(s, out);
    pthread_mutex_unlock(&s->mutex);
    return error;
}

// Reclaim SQLite pages made unused by block replacements. This does not
// identify files deleted within APFS. Only call while the image is offline.
int sdi_compact(SDImageStore *s) {
    if (!s) return EINVAL;
    pthread_mutex_lock(&s->mutex);
    int error = sdi_finish_batch(s);
    if (!error) error = sdi_exec(s->db, "BEGIN IMMEDIATE");
    if (!error) error = sdi_exec(s->db, "PRAGMA incremental_vacuum");
    // SQLite may treat a short page read as a zero-filled suffix. Check every
    // live mapping and payload before committing any relocated pages.
    if (!error) error = verify_locked(s);
    if (!error) error = sdi_exec(s->db, "COMMIT");
    if (error && !sqlite3_get_autocommit(s->db) && sdi_exec(s->db, "ROLLBACK")) s->fatal = error;
    pthread_mutex_unlock(&s->mutex);
    return error ? error : sdi_checkpoint(s);
}
