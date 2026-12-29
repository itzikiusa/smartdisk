#include "Internal.h"
#include <CommonCrypto/CommonDigest.h>
#include <fcntl.h>
#include <libkern/OSByteOrder.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <time.h>
#include <unistd.h>

int sdi_sql_error(int rc) {
    switch (rc & 0xff) {
        case SQLITE_OK: case SQLITE_DONE: return 0;
        case SQLITE_FULL: return ENOSPC;
        case SQLITE_BUSY: case SQLITE_LOCKED: return EBUSY;
        case SQLITE_NOMEM: return ENOMEM;
        case SQLITE_READONLY: return EROFS;
        case SQLITE_CANTOPEN: return EACCES;
        case SQLITE_CORRUPT: case SQLITE_NOTADB: return EILSEQ;
        default: return EIO;
    }
}

int sdi_exec(sqlite3 *db, const char *sql) {
    return sdi_sql_error(sqlite3_exec(db, sql, NULL, NULL, NULL));
}

int32_t sd_policy_available(uint32_t policy) { return sd_host_supports_policy(policy); }

static bool valid_config(SDImageConfig c) {
    return c.capacity > 0 && c.capacity <= (1ULL << 44) &&
           c.block_size >= 4096 && c.block_size <= 131072 &&
           !(c.block_size & (c.block_size - 1)) && !(c.capacity % c.block_size) &&
           c.policy <= 5 && c.shared <= 1 && c.profile >= 1;
}

static int connect_db(const char *path, bool inspect_only, sqlite3 **db) {
    int rc = sdi_connect_checked(path, db, SQLITE_OPEN_READWRITE | SQLITE_OPEN_NOMUTEX | SQLITE_OPEN_NOFOLLOW);
    if (rc != SQLITE_OK) return sdi_sql_error(rc);
    // An offline status inquiry may be the first connection after a crash.
    // Don't checkpoint committed frames into the main file or discard WAL
    // evidence as a side effect of reading the header and closing this handle.
    if (inspect_only) {
        int enabled = 0;
        rc = sqlite3_db_config(*db, SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, 1, &enabled);
        if (rc != SQLITE_OK || !enabled) return EIO;
    }
    sqlite3_busy_timeout(*db, 1500);
    sqlite3_db_config(*db, SQLITE_DBCONFIG_DEFENSIVE, 1, NULL);
    return sdi_exec(*db, "PRAGMA trusted_schema=OFF; PRAGMA foreign_keys=ON;");
}

// The immutable header is bound to a random image ID. Store checksums use
// explicit little-endian fields, independent of C struct padding. This catches
// accidental corruption, not an attacker able to rewrite the database.
static SDHash header_hash(SDImageConfig c, const void *nonce) {
    uint64_t fields[] = { OSSwapHostToLittleInt64(3), OSSwapHostToLittleInt64(c.capacity),
        OSSwapHostToLittleInt64(c.block_size), OSSwapHostToLittleInt64(c.policy),
        OSSwapHostToLittleInt64(c.shared), OSSwapHostToLittleInt64(c.profile), 0, 0 };
    memcpy(&fields[6], nonce, 16);
    SDHash hash;
    CC_SHA256(fields, sizeof(fields), hash.bytes);
    return hash;
}

static SDHash block_hash(SDHash header, uint64_t slot, const void *digest) {
    uint8_t record[72];
    uint64_t index = OSSwapHostToLittleInt64(slot);
    memcpy(record, header.bytes, 32);
    memcpy(record + 32, &index, 8);
    memcpy(record + 40, digest, 32);
    SDHash hash;
    CC_SHA256(record, sizeof(record), hash.bytes);
    return hash;
}

// XOR lets one transaction replace only the affected slot checksums. Every
// contribution includes the unique slot, even for duplicate payloads.
static void toggle(SDHash *accumulator, const void *checksum) {
    const uint8_t *p = checksum;
    for (size_t i = 0; i < 32; i++) accumulator->bytes[i] ^= p[i];
}

static const void *blob(sqlite3_stmt *st, int i, int length) {
    if (sqlite3_column_type(st, i) != SQLITE_BLOB || sqlite3_column_bytes(st, i) != length) return NULL;
    return sqlite3_column_blob(st, i);
}

static int describe(sqlite3 *db, SDImageConfig *config, SDHash *header, SDHash *manifest) {
    const char *query =
        "SELECT capacity,block_size,policy,shared,profile,nonce,header,manifest FROM image"
        " WHERE format='SmartDisk/3' AND id=1";
    sqlite3_stmt *st = NULL;
    int rc = sqlite3_prepare_v2(db, query, -1, &st, NULL);
    if (rc == SQLITE_OK) rc = sqlite3_step(st);
    int error = rc == SQLITE_DONE || rc == SQLITE_ROW || (rc & 0xff) == SQLITE_ERROR
        ? EILSEQ : sdi_sql_error(rc);
    if (rc == SQLITE_ROW) {
        bool sane = true;
        for (int i = 0; i < 5; i++) {
            sqlite3_int64 v = sqlite3_column_int64(st, i);
            if (sqlite3_column_type(st, i) != SQLITE_INTEGER || v < 0 || (i && v > UINT32_MAX))
                sane = false;
        }
        SDImageConfig c = {
            .capacity = (uint64_t)sqlite3_column_int64(st, 0),
            .block_size = (uint32_t)sqlite3_column_int64(st, 1),
            .policy = (uint32_t)sqlite3_column_int64(st, 2),
            .shared = (uint32_t)sqlite3_column_int64(st, 3),
            .profile = (uint32_t)sqlite3_column_int64(st, 4)
        };
        const void *nonce = blob(st, 5, 16), *stored = blob(st, 6, 32), *sum = blob(st, 7, 32);
        if (sane && valid_config(c) && nonce && stored && sum) {
            SDHash actual = header_hash(c, nonce);
            if (!memcmp(actual.bytes, stored, 32)) {
                *config = c;
                if (header) *header = actual;
                if (manifest) memcpy(manifest->bytes, sum, 32);
                error = sd_host_supports_policy(c.policy) ? 0 : ENOTSUP;
            }
        }
    }
    sqlite3_finalize(st);
    return error;
}

int sdi_describe(const char *path, SDImageConfig *config) {
    if (!path || !config) return EINVAL;
    sqlite3 *db = NULL;
    // A clean backup may omit empty WAL and shared-memory side files. Darwin
    // SQLite can require write access to recreate those, even for a SELECT.
    // The image itself must already exist. Never open using SQLITE_OPEN_CREATE.
    int error = connect_db(path, true, &db);
    if (!error) error = describe(db, config, NULL, NULL);
    sqlite3_close(db);
    return error;
}

static int initialize(sqlite3 *db, SDImageConfig c) {
    // A normal volume keeps payloads directly in the slot table. For builds,
    // sharing is per image and the last reference reclaims its object in the
    // same transaction as the block replacement. No post-crash refcount replay.
    const char *schema =
        "BEGIN IMMEDIATE;"
        "CREATE TABLE image(id INTEGER PRIMARY KEY CHECK(id=1),format TEXT,capacity INTEGER,"
        " block_size INTEGER,policy INTEGER,shared INTEGER,profile INTEGER,"
        " nonce BLOB NOT NULL CHECK(length(nonce)=16),header BLOB NOT NULL CHECK(length(header)=32),"
        " manifest BLOB NOT NULL CHECK(length(manifest)=32)) STRICT;"
        "CREATE TABLE blocks(slot INTEGER PRIMARY KEY,digest BLOB NOT NULL CHECK(length(digest)=32),"
        " seal BLOB NOT NULL CHECK(length(seal)=32),payload BLOB) STRICT;"
        "CREATE TABLE objects(digest BLOB PRIMARY KEY,payload BLOB NOT NULL) STRICT;";
    int error = sdi_exec(db, schema);
    if (!error && c.shared) error = sdi_exec(db,
        "CREATE INDEX block_by_digest ON blocks(digest);"
        "CREATE TRIGGER gc_deleted AFTER DELETE ON blocks BEGIN"
        " DELETE FROM objects WHERE digest=old.digest AND NOT EXISTS"
        " (SELECT 1 FROM blocks WHERE digest=old.digest); END;"
        "CREATE TRIGGER gc_updated AFTER UPDATE OF digest ON blocks WHEN old.digest != new.digest BEGIN"
        " DELETE FROM objects WHERE digest=old.digest AND NOT EXISTS"
        " (SELECT 1 FROM blocks WHERE digest=old.digest); END;");
    if (error) return error;
    sqlite3_stmt *st = NULL;
    uint8_t nonce[16];
    arc4random_buf(nonce, sizeof(nonce));
    SDHash header = header_hash(c, nonce);
    int rc = sqlite3_prepare_v2(db, "INSERT INTO image VALUES(1,'SmartDisk/3',?,?,?,?,?,?,?,?)", -1, &st, NULL);
    if (rc == SQLITE_OK) {
        sqlite3_bind_int64(st, 1, (sqlite3_int64)c.capacity);
        sqlite3_bind_int(st, 2, (int)c.block_size);
        sqlite3_bind_int(st, 3, (int)c.policy);
        sqlite3_bind_int(st, 4, (int)c.shared);
        sqlite3_bind_int64(st, 5, (sqlite3_int64)c.profile);
        sqlite3_bind_blob(st, 6, nonce, sizeof(nonce), SQLITE_STATIC);
        sqlite3_bind_blob(st, 7, header.bytes, 32, SQLITE_STATIC);
        sqlite3_bind_blob(st, 8, header.bytes, 32, SQLITE_STATIC);
        rc = sqlite3_step(st);
    }
    sqlite3_finalize(st);
    if (rc != SQLITE_DONE) return sdi_sql_error(rc);
    return sdi_exec(db, "COMMIT");
}

static int open_store(const char *path, const SDImageConfig *create, SDImageStore **out) {
    if (!out || !path) return EINVAL;
    *out = NULL;
    if (create) {
        if (!valid_config(*create)) return EINVAL;
        if (!sd_host_supports_policy(create->policy)) return ENOTSUP;
        int fd = open(path, O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW | O_RDWR, 0600);
        if (fd < 0) return errno;
        close(fd);
    }
    SDImageStore *s = calloc(1, sizeof(*s));
    if (!s) return ENOMEM;
    int error = pthread_mutex_init(&s->mutex, NULL);
    if (error) { free(s); return error; }
    s->host_fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    struct statfs host;
    if (s->host_fd < 0 || fstatfs(s->host_fd, &host) != 0) error = errno;
    if (!error) {
        // Keep 2 GiB in reserve on large disks, or 5% on small host volumes.
        s->reserve = (uint64_t)host.f_bsize * host.f_blocks / 20;
        if (s->reserve > (2ULL << 30)) s->reserve = 2ULL << 30;
        // Keep an unsupported codec or invalid header from triggering an
        // implicit checkpoint on close. Only enable it for a usable writer.
        error = connect_db(path, create == NULL, &s->db);
    }
    if (!error && !create) error = describe(s->db, &s->config, &s->header, &s->manifest);
    if (!error && create) {
        s->config = *create;
        s->new_image = true;
        error = sdi_exec(s->db, "PRAGMA page_size=4096; PRAGMA auto_vacuum=INCREMENTAL;");
    }
    if (!error) error = sdi_exec(s->db,
        "PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA fullfsync=ON;"
        "PRAGMA cache_size=-65536; PRAGMA temp_store=MEMORY;"
        "PRAGMA wal_autocheckpoint=4096; PRAGMA journal_size_limit=16777216;");
    if (!error && create) error = initialize(s->db, *create);
    if (!error && create) error = describe(s->db, &s->config, &s->header, &s->manifest);
    if (!error) {
        s->committed = s->manifest;
        s->allocated = calloc((s->config.capacity / s->config.block_size + 7) / 8, 1);
        if (!s->allocated) error = ENOMEM;
    }
    if (!error && !create) error = sdi_check_manifest(s);
    if (!error) error = sd_buffers_create(&s->buffers, s->config.block_size, s->config.policy);
    const char *statements[] = {
        s->config.shared ?
          "SELECT b.digest,o.payload,b.seal FROM blocks b LEFT JOIN objects o USING(digest) WHERE b.slot=?" :
          "SELECT digest,payload,seal FROM blocks WHERE slot=?",
        "INSERT INTO blocks(slot,digest,payload,seal) VALUES(?,?,?,?)"
        " ON CONFLICT(slot) DO UPDATE SET digest=excluded.digest,payload=excluded.payload,seal=excluded.seal"
        " WHERE digest!=excluded.digest OR payload IS NOT excluded.payload OR seal!=excluded.seal",
        "INSERT INTO objects(digest,payload) VALUES(?,?) ON CONFLICT(digest) DO UPDATE"
        " SET payload=excluded.payload WHERE payload IS NOT excluded.payload",
        "DELETE FROM blocks WHERE slot=?",
        "SELECT seal,digest FROM blocks WHERE slot=?",
        "UPDATE image SET manifest=? WHERE id=1 AND manifest=? AND header=?"
    };
    for (size_t i = 0; !error && i < STATEMENT_COUNT; i++) {
        error = sdi_sql_error(sqlite3_prepare_v2(s->db, statements[i], -1, &s->statements[i], NULL));
    }
    // Keep the exact SQLite cause on this private handle. Public return values
    // still use the primary code to map failures to errno in sdi_sql_error.
    if (!error) error = sdi_sql_error(sqlite3_extended_result_codes(s->db, 1));
    if (!error && !create) {
        int disabled = 1;
        if (sqlite3_db_config(s->db, SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, 0, &disabled) != SQLITE_OK || disabled)
            error = EIO;
    }
    if (error) {
        for (size_t i = 0; i < STATEMENT_COUNT; i++) sqlite3_finalize(s->statements[i]);
        sqlite3_close(s->db);
        if (s->host_fd >= 0) close(s->host_fd);
        free(s->allocated);
        sd_buffers_destroy(&s->buffers);
        pthread_mutex_destroy(&s->mutex);
        free(s);
        return error;
    }
    *out = s;
    return 0;
}

int sdi_create(const char *path, SDImageConfig config, SDImageStore **out) {
    return open_store(path, &config, out);
}
int sdi_open(const char *path, SDImageStore **out) { return open_store(path, NULL, out); }

int sdi_close(SDImageStore *s) {
    if (!s) return EINVAL;
    pthread_mutex_lock(&s->mutex);
    int error = sdi_finish_batch(s);
    pthread_mutex_unlock(&s->mutex);
    for (size_t i = 0; i < STATEMENT_COUNT; i++) sqlite3_finalize(s->statements[i]);
    int rc = sqlite3_close(s->db);
    close(s->host_fd);
    free(s->allocated);
    free(s->payloads);
    free(s->hints);
    for (size_t i = 0; i < SD_LANES - 1; i++) sd_buffers_destroy(&s->parallel[i]);
    sd_buffers_destroy(&s->buffers);
    pthread_mutex_destroy(&s->mutex);
    free(s);
    return error ? error : sdi_sql_error(rc);
}

// SQLITE_STATIC pointers borrowed from Blood must never outlive a callback.
static int finish(sqlite3_stmt *st, int result) {
    sqlite3_reset(st);
    sqlite3_clear_bindings(st);
    return result;
}

int sdi_save_manifest(SDImageStore *s) {
    sqlite3_stmt *st = s->statements[SET_MANIFEST];
    int rc = sqlite3_bind_blob(st, 1, s->manifest.bytes, 32, SQLITE_STATIC);
    if (rc == SQLITE_OK) rc = sqlite3_bind_blob(st, 2, s->committed.bytes, 32, SQLITE_STATIC);
    if (rc == SQLITE_OK) rc = sqlite3_bind_blob(st, 3, s->header.bytes, 32, SQLITE_STATIC);
    if (rc == SQLITE_OK) rc = sqlite3_step(st);
    if (rc == SQLITE_DONE && sqlite3_changes(s->db) != 1)
        return finish(st, sdi_failure(s, SDI_INTEGRITY, EILSEQ));
    return finish(st, sdi_io_result(s, SDI_SQL, rc));
}

static bool allocated(SDImageStore *s, uint64_t slot) {
    return (s->allocated[slot / 8] & (1u << (slot % 8))) != 0;
}

static void mark_allocated(SDImageStore *s, uint64_t slot, bool present) {
    uint8_t mask = (uint8_t)(1u << (slot % 8));
    if (present) s->allocated[slot / 8] |= mask;
    else s->allocated[slot / 8] &= (uint8_t)~mask;
}

// Check the complete allocation map before mounting. A missing row would
// otherwise be indistinguishable from a sparse hole. Payloads are checked at
// first read and also for every stored block during an explicit verification.
int sdi_check_manifest(SDImageStore *s) {
    SDImageConfig config;
    SDHash header, manifest;
    int error = describe(s->db, &config, &header, &manifest);
    if (error) return error;
    if (memcmp(header.bytes, s->header.bytes, 32) ||
        memcmp(manifest.bytes, s->manifest.bytes, 32)) return EILSEQ;
    SDHash total = s->header;
    sqlite3_stmt *st = NULL;
    int rc = sqlite3_prepare_v2(s->db, "SELECT slot,digest,seal FROM blocks", -1, &st, NULL);
    if (rc != SQLITE_OK) return sdi_sql_error(rc);
    while ((rc = sqlite3_step(st)) == SQLITE_ROW) {
        uint64_t slot = (uint64_t)sqlite3_column_int64(st, 0);
        const void *digest = blob(st, 1, 32), *seal = blob(st, 2, 32);
        if (!digest || !seal || slot >= s->config.capacity / s->config.block_size) {
            error = EILSEQ;
            break;
        }
        SDHash expected = block_hash(s->header, slot, digest);
        if (memcmp(expected.bytes, seal, 32)) { error = EILSEQ; break; }
        // Statements are created only after open has rebuilt this index.
        // Subsequent integrity checks must never "repair" a stale index.
        if (!s->statements[FETCH]) mark_allocated(s, slot, true);
        else if (!allocated(s, slot)) { error = EILSEQ; break; }
        toggle(&total, seal);
    }
    if (!error && rc != SQLITE_DONE) error = sdi_sql_error(rc);
    if (!error && memcmp(total.bytes, s->manifest.bytes, 32)) error = EILSEQ;
    sqlite3_finalize(st);
    return error;
}

static int32_t fetch_locked(SDImageStore *s, uint64_t slot, uint8_t *dst, size_t capacity,
                            SDHash *expected) {
    if (!dst || capacity < s->config.block_size || slot >= s->config.capacity / s->config.block_size) return -1;
    sqlite3_stmt *st = s->statements[FETCH];
    int rc = sqlite3_bind_int64(st, 1, (sqlite3_int64)slot);
    if (rc == SQLITE_OK) rc = sqlite3_step(st);
    if ((rc == SQLITE_ROW || rc == SQLITE_DONE) && (rc == SQLITE_ROW) != allocated(s, slot)) {
        s->callback_error = sdi_failure(s, SDI_INTEGRITY, EILSEQ);
        return finish(st, -1);
    }
    if (rc == SQLITE_DONE) return finish(st, 0);
    if (rc != SQLITE_ROW) {
        s->callback_error = sdi_io_result(s, SDI_SQL, rc);
        return finish(st, -1);
    }
    int n = sqlite3_column_bytes(st, 1);
    const void *data = sqlite3_column_blob(st, 1);
    const void *digest = blob(st, 0, 32);
    const void *seal = blob(st, 2, 32);
    uint8_t actual[CC_SHA256_DIGEST_LENGTH];
    if (n <= 0 || (uint32_t)n > s->config.block_size || !data || !digest ||
        !seal || memcmp(block_hash(s->header, slot, digest).bytes, seal, 32) != 0 ||
        (!expected && (!CC_SHA256(data, (CC_LONG)n, actual) || memcmp(actual, digest, sizeof(actual))))) {
        s->callback_error = sdi_failure(s, SDI_INTEGRITY, EILSEQ);
        return finish(st, -1);
    }
    if (expected) memcpy(expected->bytes, digest, sizeof(expected->bytes));
    memcpy(dst, data, (size_t)n);
    return finish(st, n);
}

int32_t sdi_fetch_record(SDImageStore *s, uint64_t slot, uint8_t *dst, size_t capacity, SDHash *expected) {
    uint64_t start = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    int32_t result = fetch_locked(s, slot, dst, capacity, expected);
    s->counters.fetch_ns += clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - start;
    return result;
}

static int32_t save_locked(SDImageStore *s, uint64_t slot, const uint8_t *data, size_t length,
                           const SDHash *precomputed) {
    if ((!data && length) || length > s->config.block_size ||
        slot >= s->config.capacity / s->config.block_size) return 0;
    if (sqlite3_get_autocommit(s->db)) {
        s->callback_error = sdi_failure(s, SDI_TRANSACTION, EIO);
        return 0;
    }
    uint8_t digest[CC_SHA256_DIGEST_LENGTH];
    sqlite3_stmt *old = s->statements[OLD_SEAL];
    int rc = sqlite3_bind_int64(old, 1, (sqlite3_int64)slot);
    if (rc == SQLITE_OK) rc = sqlite3_step(old);
    if ((rc == SQLITE_ROW || rc == SQLITE_DONE) && (rc == SQLITE_ROW) != allocated(s, slot)) {
        s->callback_error = sdi_failure(s, SDI_INTEGRITY, EILSEQ);
        return finish(old, 0);
    }
    if (rc == SQLITE_ROW) {
        const void *seal = blob(old, 0, 32);
        const void *previous = blob(old, 1, 32);
        if (!seal || !previous || memcmp(block_hash(s->header, slot, previous).bytes, seal, 32)) {
            s->callback_error = sdi_failure(s, SDI_INTEGRITY, EILSEQ);
            return finish(old, 0);
        }
        toggle(&s->manifest, seal);
    } else if (rc != SQLITE_DONE) {
        s->callback_error = sdi_io_result(s, SDI_SQL, rc);
        return finish(old, 0);
    } else if (!length) {
        return finish(old, 1);
    }
    finish(old, 0);
    SDHash seal;
    if (length) {
        if (precomputed) memcpy(digest, precomputed->bytes, sizeof digest);
        else CC_SHA256(data, (CC_LONG)length, digest);
        seal = block_hash(s->header, slot, digest);
        toggle(&s->manifest, seal.bytes);
    }
    if (length && s->config.shared) {
        sqlite3_stmt *obj = s->statements[INTERN];
        rc = sqlite3_bind_blob(obj, 1, digest, sizeof(digest), SQLITE_STATIC);
        if (rc == SQLITE_OK) rc = sqlite3_bind_blob(obj, 2, data, (int)length, SQLITE_STATIC);
        if (rc == SQLITE_OK) rc = sqlite3_step(obj);
        finish(obj, 0);
        if (rc != SQLITE_DONE) { s->callback_error = sdi_io_result(s, SDI_SQL, rc); return 0; }
    }
    sqlite3_stmt *st = s->statements[length ? PUT : DISCARD];
    rc = sqlite3_bind_int64(st, 1, (sqlite3_int64)slot);
    if (length && rc == SQLITE_OK) rc = sqlite3_bind_blob(st, 2, digest, sizeof(digest), SQLITE_STATIC);
    if (length && rc == SQLITE_OK && !s->config.shared)
        rc = sqlite3_bind_blob(st, 3, data, (int)length, SQLITE_STATIC);
    if (length && rc == SQLITE_OK)
        rc = sqlite3_bind_blob(st, 4, seal.bytes, 32, SQLITE_STATIC);
    if (rc == SQLITE_OK) rc = sqlite3_step(st);
    finish(st, 0);
    if (rc != SQLITE_DONE) { s->callback_error = sdi_io_result(s, SDI_SQL, rc); return 0; }
    mark_allocated(s, slot, length != 0);
    return 1;
}

int32_t sdi_save_block(SDImageStore *s, uint64_t slot, const uint8_t *data, size_t length,
                       const SDHash *precomputed) {
    if (!s) return 0;
    // The serial callback includes SQL and its hashes. Digests precomputed
    // concurrently by encoder lanes belong to the enclosing encode interval.
    uint64_t start = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    int32_t result = save_locked(s, slot, data, length, precomputed);
    s->counters.save_ns += clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - start;
    return result;
}
