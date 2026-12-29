#ifndef SMARTDISK_IMAGE_STORE_H
#define SMARTDISK_IMAGE_STORE_H

#include <stddef.h>
#include <stdint.h>

// Only the owner of a locked private directory may open a writer. The volume
// ID and codec are durable, independent of subsequent UI preference changes.
typedef struct SDImageStore SDImageStore;
typedef struct {
    uint64_t capacity;
    uint32_t block_size;
    uint32_t policy;   // 0 raw, 1 LZ4, 2 LZFSE, 3 LZBITMAP, 4 LZMESH, 5 LZRAVEN
    uint32_t shared;   // reuse identical blocks
    uint32_t profile;  // 1 development, 2 builds, 3 databases, 4 Go, 5 Rust
} SDImageConfig;

// Encoded payloads only. SQLite metadata and filesystem allocation are separate.
typedef struct SDISharing {
    uint64_t slots;           // Non-hole logical blocks
    uint64_t objects;         // Stored payloads, one per slot without sharing
    uint64_t stored_bytes;    // Each stored payload counted once
    uint64_t unshared_bytes;  // Same encoded payloads counted once per reference
} SDISharing;

typedef struct {
    uint64_t reads, writes, read_bytes, written_bytes, syncs, commits, errors;
    int32_t last_error, fatal_error;
    // New compression candidates rejected before storage. Includes attempts
    // subsequently rolled back, excludes ordinary incompressible input.
    uint64_t encoding_fallbacks;
    // Cumulative monotonic wall time inside the store lock, including failed
    // attempts. Offline verification and export also perform block reads.
    // Read-side storage = fetch_ns - write_fetch_ns.
    // Write-side engine and dispatch = encode_ns - save_ns - write_fetch_ns.
    // Total timed work = read_ns + write_ns + commit_ns - write_commit_ns
    //                  + checkpoint_ns. Automatic checkpoints are in commit_ns.
    uint64_t read_ns, write_ns, commit_ns, save_ns, fetch_ns;
    uint64_t write_fetch_ns, encode_ns, checkpoint_ns, write_commit_ns;
    // First counted error on this open handle, retained across retries.
    // Operation 1 read, 2 write, 3 sync, 4 checkpoint. Stage 1 SQLite
    // statement or checkpoint, 2 integrity, 3 engine, 4 host, 5 transaction.
    // first_sqlite is the failing call's return code (extended when available)
    // or zero if the failure did not come from SQLite.
    int32_t first_error, first_operation, first_stage, first_sqlite;
    uint64_t first_offset, first_length;  // Request bytes, zero for barriers
    // Attempts on the current handle, including work later rolled back.
    // Reuse avoids encoding a verified duplicate. Space savings are measured
    // separately from the offline object's reference count.
    uint64_t reuse_checks, reused_blocks;
} SDImageCounters;
const char *sdi_engine(void);
const char *sdi_revision(void);
SDImageCounters sdi_counters(SDImageStore *store);

// All public calls return 0 or positive errno. Never truncate an existing store.
int sdi_create(const char *path, SDImageConfig config, SDImageStore **out);
int sdi_describe(const char *path, SDImageConfig *config);
int sdi_open(const char *path, SDImageStore **out);
int sdi_import_seed(SDImageStore *store, const char *path);
int sdi_read(void *store, uint64_t offset, void *dst, size_t length);
int sdi_write(void *store, uint64_t offset, const void *src, size_t length);
// A large transfer can run one independent read-only task on an encoder lane.
// The optional task may be skipped and never outlives this call.
int sdi_write_with_task(void *store, uint64_t offset, const void *src, size_t length,
                        void (*task)(void *), void *argument);
int sdi_sync(void *store);
int sdi_checkpoint(SDImageStore *store);
int sdi_compact(SDImageStore *store);
// Recovery only. Caller has exclusive offline access and supplies a new path.
int sdi_export(SDImageStore *store, const char *output_path);
int sdi_verify(SDImageStore *store);
// Offline only, immediately after successful verification under exclusive
// ownership. Never commits pending writes. Returns zeroed statistics on error.
int sdi_sharing(SDImageStore *store, SDISharing *out);
int sdi_close(SDImageStore *store);
#endif
