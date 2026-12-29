#ifndef SMARTDISK_STORE_INTERNAL_H
#define SMARTDISK_STORE_INTERNAL_H

#include "ImageStore.h"
#include "EngineABI.h"
#include "EngineBuffers.h"
#include <errno.h>
#include <pthread.h>
#include <sqlite3.h>
#include <stdbool.h>

enum SDStatement { FETCH, PUT, INTERN, DISCARD, OLD_SEAL, SET_MANIFEST, STATEMENT_COUNT };
enum { SDI_READ = 1, SDI_WRITE, SDI_SYNC, SDI_CHECKPOINT };
enum { SDI_SQL = 1, SDI_INTEGRITY, SDI_ENGINE, SDI_HOST, SDI_TRANSACTION };
typedef struct { int stage, sqlite; } SDIFailure;
typedef struct { uint8_t bytes[32]; } SDHash;
// The store is zero-initialized. Workers receive a lane-local context and
// never access the SQLite connection, allocation map or counters.
typedef struct { enum { SD_STORE, SD_ENCODER, SD_DECODER } kind; } SDCallback;
enum { SD_LANES = 4 };
typedef struct { uint64_t sample, slot; } SDReuseHint;
struct SDImageStore {
    SDCallback callback;
    sqlite3 *db;
    SDImageConfig config;
    SDImageBuffers buffers;
    SDImageBuffers parallel[SD_LANES - 1];
    uint8_t *payloads;
    SDReuseHint *hints;
    SDImageCounters counters;
    sqlite3_stmt *statements[STATEMENT_COUNT];
    pthread_mutex_t mutex;
    SDHash header, manifest, committed;
    // One bit per logical block, touched only for extents with data. A missing
    // SQLite row for an allocated slot must never be returned as zero bytes.
    uint8_t *allocated;
    size_t dirty;
    int host_fd;
    uint64_t reserve;
    SDIFailure failure;  // Per-request scratch, accessed under the store mutex
    int callback_error;
    int fatal;
    bool new_image;
};

int sdi_sql_error(int rc);
static inline int sdi_failure(SDImageStore *s, int stage, int error) {
    s->failure = (SDIFailure){stage, 0};
    return error;
}

// Capture the failing call's own result. A later reset or rollback can change
// the connection error, and a failed codec operation has no SQLite result.
static inline int sdi_io_result(SDImageStore *s, int stage, int rc) {
    int error = sdi_sql_error(rc);
    if (error) s->failure = (SDIFailure){stage, rc};
    return error;
}

int sdi_connect_checked(const char *path, sqlite3 **db, int flags);
int sdi_exec(sqlite3 *db, const char *sql);
int sdi_finish_batch(SDImageStore *s);
int sdi_save_manifest(SDImageStore *s);
int sdi_check_manifest(SDImageStore *s);
int sdi_read_locked(SDImageStore *s, uint64_t off, void *dst, size_t length);
int sdi_decode_request(SDImageStore *s, uint64_t off, uint8_t *dst, size_t length);
// A non-null digest defers payload verification to the decoder lane. The
// record must not be used until the lane has checked the entire digest.
int32_t sdi_fetch_record(SDImageStore *s, uint64_t slot, uint8_t *dst, size_t capacity, SDHash *digest);
int sdi_compare_record(SDImageBuffers *buffers, uint32_t policy, const uint8_t *record, int32_t length,
                       SDHash expected, const uint8_t *original);
int sdi_encode_request(SDImageStore *s, uint64_t off, const uint8_t *src, size_t length,
                       void (*task)(void *), void *argument);
int32_t sdi_save_block(SDImageStore *s, uint64_t slot, const uint8_t *data, size_t length,
                       const SDHash *precomputed);

#endif
