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
typedef struct { uint8_t bytes[32]; } SDHash;
struct SDImageStore {
    sqlite3 *db;
    SDImageConfig config;
    SDImageBuffers buffers;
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
    int callback_error;
    int fatal;
    bool new_image;
};

int sdi_sql_error(int rc);
int sdi_connect_checked(const char *path, sqlite3 **db, int flags);
int sdi_exec(sqlite3 *db, const char *sql);
int sdi_finish_batch(SDImageStore *s);
int sdi_save_manifest(SDImageStore *s);
int sdi_check_manifest(SDImageStore *s);
int sdi_read_locked(SDImageStore *s, uint64_t off, void *dst, size_t length);

#endif
