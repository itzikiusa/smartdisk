// In-process conformance checks over test-owned messages and an eight-byte image.
// No sockets, server or mounts are needed for these tests.
#include "TransportInternal.h"
#include <arpa/inet.h>
#include <assert.h>
#include <errno.h>
#include <stdio.h>
#include <string.h>

enum { MOUNT = 100005, NFS = 100003, OWNER = 501 };
static struct { size_t len; uint8_t bytes[2048]; } call;
static bool verified;
static uint8_t reply[SD_MAX_RPC];
static uint8_t disk[8];
static size_t reads, writes, barriers;
static int write_error, sync_error;

static int load(void *ctx, uint64_t offset, void *bytes, size_t len) {
    (void)ctx;
    assert(offset <= sizeof disk && len <= sizeof disk - offset);
    ++reads;
    memcpy(bytes, disk + offset, len);
    return 0;
}

static int store(void *ctx, uint64_t offset, const void *bytes, size_t len) {
    (void)ctx;
    assert(offset <= sizeof disk && len <= sizeof disk - offset);
    ++writes;
    if (write_error) return write_error;
    memcpy(disk + offset, bytes, len);
    return 0;
}

static int flush(void *ctx) { (void)ctx; ++barriers; return sync_error; }

static void u32(uint32_t n) {
    n = htonl(n);
    assert(call.len + 4 <= sizeof call.bytes);
    memcpy(call.bytes + call.len, &n, 4);
    call.len += 4;
}

static void u64(uint64_t n) { u32((uint32_t)(n >> 32)); u32((uint32_t)n); }

static void field(const void *data, uint32_t len) {
    u32(len);
    assert(call.len + len + 3 <= sizeof call.bytes);
    memcpy(call.bytes + call.len, data, len);
    call.len += len;
    while (call.len % 4) call.bytes[call.len++] = 0;
}

static void begin(uint32_t program, uint32_t method, uint32_t uid) {
    call.len = 0;
    u32(123); u32(0); u32(2); u32(program); u32(3); u32(method);
    u32(1); u32(20); u32(0); u32(0); u32(uid); u32(20); u32(0);
    u32(0); u32(0);
}

static uint32_t word(size_t i) {
    uint32_t n;
    memcpy(&n, reply + 4 * i, 4);
    return ntohl(n);
}

static uint32_t status(SDTransport *s) {
    memset(reply, 0xff, sizeof reply);
    size_t len = sd_rpc(s, call.bytes, call.len, reply, &verified);
    assert(len >= 28 && word(0) == 123 && word(1) == 1 && word(2) == 0 && word(5) == 0);
    return word(6);
}

static void make_write(const SDTransport *s, uint64_t offset, uint32_t stable, uint32_t count) {
    begin(NFS, 7, OWNER); field(s->file, SD_HANDLE);
    u64(offset); u32(count); u32(stable); field("data", 4);
}

int main(void) {
    SDTransport s = { .uid = OWNER, .read = load, .write = store, .sync = flush, .size = sizeof disk };
    atomic_init(&s.accepting_mount, true);
    atomic_init(&s.issued_handle, false);
    atomic_init(&s.serving_image, false);
    memset(s.root, 7, SD_HANDLE);
    memset(s.file, 9, SD_HANDLE);
    strcpy(s.export_path, "/test-only");
    make_write(&s, 0, 1, 4);
    assert(status(&s) == 70 && writes == 0); // no valid handles prior to MOUNT

    begin(MOUNT, 1, 0); field("/", 1);
    assert(status(&s) == 13);
    begin(MOUNT, 1, 0); field("/test-only", 10);
    assert(status(&s) == 0 && word(7) == SD_HANDLE && !memcmp(reply + 32, s.root, SD_HANDLE));
    assert(status(&s) == 13); // cannot replay a successful mount
    assert(!verified);
    make_write(&s, 0, 1, 4);
    assert(status(&s) == 13 && !writes); // mount identity still unresolved
    assert(verified);
    atomic_store(&s.serving_image, true);
    begin(NFS, 3, OWNER); field(s.root, SD_HANDLE); field("disk.raw", 8);
    assert(status(&s) == 0 && !memcmp(reply + 32, s.file, SD_HANDLE));
    begin(NFS, 3, OWNER); field(s.root, SD_HANDLE); field("another", 7);
    assert(status(&s) == 2);

    begin(NFS, 6, 0); field(s.file, SD_HANDLE); u64(0); u32(1);
    assert(sd_rpc(&s, call.bytes, call.len, reply, &verified) == 20 && word(2) == 1 && reads == 0);
    begin(NFS, 6, OWNER + 1); field(s.file, SD_HANDLE); u64(0); u32(1);
    assert(sd_rpc(&s, call.bytes, call.len, reply, &verified) == 20 && word(2) == 1 && reads == 0);
    begin(NFS, 6, OWNER); field(s.root, SD_HANDLE); u64(0); u32(1);
    assert(status(&s) == 21 && reads == 0);

    make_write(&s, 0, 2, 4);
    for (size_t len = 0; len < call.len; ++len) {
        sd_rpc(&s, call.bytes, len, reply, &verified);
        assert(!writes && !barriers);
    }
    u32(0);
    assert(sd_rpc(&s, call.bytes, call.len, reply, &verified) == 24 && word(5) == 4 && writes == 0);
    make_write(&s, UINT64_MAX, 2, 4);
    assert(status(&s) == 27 && !writes);
    make_write(&s, 5, 2, 4);
    assert(status(&s) == 27 && !writes);
    make_write(&s, 0, 3, 4);
    assert(status(&s) == 22 && !writes);
    make_write(&s, 0, 2, 3);
    assert(status(&s) == 22 && !writes);
    make_write(&s, 4, 0, 4);
    assert(status(&s) == 0 && word(36) == 4 && word(37) == 0 && writes == 1 && !barriers);
    assert(memcmp(disk + 4, "data", 4) == 0);
    begin(NFS, 21, OWNER); field(s.file, SD_HANDLE); u64(0); u32(0);
    assert(status(&s) == 0 && barriers == 1);
    make_write(&s, 0, 2, 4);
    assert(status(&s) == 0 && word(37) == 2 && barriers == 2);
    write_error = ENOSPC;
    assert(status(&s) == 28 && barriers == 2);
    write_error = 0;
    sync_error = EIO;
    assert(status(&s) == 5 && barriers == 3);
    begin(NFS, 6, OWNER); field(s.file, SD_HANDLE); u64(5); u32(32768);
    assert(status(&s) == 0 && word(29) == 3 && word(30) == 1 && word(31) == 3);
    assert(!memcmp(reply + 128, "ata", 3) && reply[131] == 0);
    begin(NFS, 6, OWNER); field(s.file, SD_HANDLE); u64(UINT64_MAX); u32(1);
    assert(status(&s) == 0 && word(29) == 0 && word(30) == 1 && reads == 1);
    puts("PASS private export, authorization, request bounds, partial reads, barriers and I/O errors");
}
