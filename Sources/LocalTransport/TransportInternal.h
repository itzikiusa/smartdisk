#ifndef SMARTDISK_TRANSPORT_INTERNAL_H
#define SMARTDISK_TRANSPORT_INTERNAL_H

#include "LocalTransport.h"
#include <CommonCrypto/CommonDigest.h>
#include <limits.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdatomic.h>
#include <sys/types.h>
#include <sys/mount.h>
#include <time.h>

enum {
    // A large link can otherwise arrive as thousands of short, partly
    // aligned writes. Keep the negotiated transfer and both RPC bounds tied.
    SD_PAYLOAD = 1024 * 1024,
    SD_MAX_RPC = SD_PAYLOAD + 4096,
    SD_HANDLE = 32,
    SD_SECRET = 24,
    SD_REPLAY_LIMIT = 1024,
    // WRITE3res: status, pre-op attributes, post-op attributes, count, stable, verifier.
    SD_WRITE_REPLY = 4 + 28 + 88 + 4 + 4 + 8
};

typedef struct {
    uint8_t digest[CC_SHA256_DIGEST_LENGTH];
    uint8_t reply[SD_WRITE_REPLY];
} SDWriteReply;

// Only the RPC worker accesses this FIFO. Keep the transaction IDs together
// so a normal cache miss scans at most 4 KiB and never touches the replies.
typedef struct {
    size_t next, count;
    uint32_t xids[SD_REPLAY_LIMIT];
    SDWriteReply entries[SD_REPLAY_LIMIT];
} SDWriteCache;

struct SDTransport {
    SDRead read;
    SDWrite write;
    SDSync sync;
    void *context;
    uint64_t size;
    uid_t uid;
    gid_t gid;
    uint16_t port;
    uint8_t root[SD_HANDLE], file[SD_HANDLE], verifier[8];
    char export_path[2 * SD_SECRET + 2];
    atomic_bool accepting_mount, issued_handle, serving_image;
    atomic_bool healthy, stopping;
    struct timespec created, modified, changed;
    int listener, wake[2];
    pthread_t worker;
    SDWriteCache writes;
    char directory[PATH_MAX];
    // Only the lifecycle thread changes these fields. A pending mount
    // blocks stop until the cached mount table confirms it is gone.
    bool attempted, mounted, known_fsid;
    fsid_t mount_id;
};

// Record bodies only. Each response buffer must provide SD_MAX_RPC bytes.
size_t sd_rpc(SDTransport *server, const uint8_t *in, size_t length, uint8_t *out, bool *verified);
#endif
