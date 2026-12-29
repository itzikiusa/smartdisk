#include "Internal.h"
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <unistd.h>

// Portable recovery path. The normal mount never calls this code. It creates
// a plain sparse image that Disk Utility can read independently of SmartDisk.
static int transfer(int fd, uint8_t *bytes, size_t n, off_t offset, bool writing) {
    while (n) {
        ssize_t moved = writing ? pwrite(fd, bytes, n, offset) : pread(fd, bytes, n, offset);
        if (moved < 0 && errno == EINTR) continue;
        if (moved <= 0) return moved < 0 ? errno : EIO;
        offset += moved;
        bytes += moved;
        n -= (size_t)moved;
    }
    return 0;
}

static int export_space(SDImageStore *s, int fd) {
    struct statfs host;
    if (fstatfs(fd, &host)) return errno;
    if (strcmp(host.f_fstypename, "apfs")) return ENOTSUP;
    sqlite3_stmt *st = NULL;
    int rc = sqlite3_prepare_v2(s->db, "SELECT count(*) FROM blocks", -1, &st, NULL);
    if (rc == SQLITE_OK) rc = sqlite3_step(st);
    uint64_t count = rc == SQLITE_ROW ? (uint64_t)sqlite3_column_int64(st, 0) : 0;
    sqlite3_finalize(st);
    if (rc != SQLITE_ROW || !count || count > s->config.capacity / s->config.block_size) return EILSEQ;
    uint64_t free_bytes = (uint64_t)host.f_bsize * host.f_bavail;
    uint64_t reserve = (uint64_t)host.f_bsize * host.f_blocks / 20;
    if (reserve > (2ULL << 30)) reserve = 2ULL << 30;
    return free_bytes < count * s->config.block_size + reserve ? ENOSPC : 0;
}

static int export_pass(SDImageStore *s, int fd, uint8_t *bytes, bool writing) {
    sqlite3_stmt *st = NULL;
    int rc = sqlite3_prepare_v2(s->db, "SELECT slot FROM blocks ORDER BY slot", -1, &st, NULL);
    if (rc != SQLITE_OK) return sdi_sql_error(rc);
    size_t size = s->config.block_size;
    int error = 0;
    while (!error && (rc = sqlite3_step(st)) == SQLITE_ROW) {
        uint64_t slot = (uint64_t)sqlite3_column_int64(st, 0);
        if (slot >= s->config.capacity / size) { error = EILSEQ; break; }
        uint64_t offset = slot * size;
        error = sdi_read_locked(s, offset, bytes, size);
        if (error) break;
        if (writing) error = transfer(fd, bytes, size, (off_t)offset, true);
        else {
            error = transfer(fd, bytes + size, size, (off_t)offset, false);
            if (!error && memcmp(bytes, bytes + size, size)) error = EILSEQ;
        }
    }
    if (!error && rc != SQLITE_DONE) error = sdi_sql_error(rc);
    sqlite3_finalize(st);
    return error;
}

int sdi_export(SDImageStore *s, const char *path) {
    if (!s || !path) return EINVAL;
    int fd = open(path, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) return errno;
    pthread_mutex_lock(&s->mutex);
    int error = sdi_finish_batch(s);
    if (!error) error = sdi_check_manifest(s);
    if (!error) error = export_space(s, fd);
    if (!error && ftruncate(fd, (off_t)s->config.capacity)) error = errno;
    uint8_t *bytes = malloc(2 * s->config.block_size);
    if (!bytes) error = ENOMEM;
    if (!error) error = export_pass(s, fd, bytes, true);
    if (!error && fcntl(fd, F_FULLFSYNC) != 0) error = errno;
    if (!error) error = export_pass(s, fd, bytes, false);
    free(bytes);
    if (close(fd) && !error) error = errno;
    pthread_mutex_unlock(&s->mutex);
    return error;
}
