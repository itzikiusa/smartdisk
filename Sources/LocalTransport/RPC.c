// ONC RPC record contents (RFC 5531), MOUNT v3 and NFS v3 (RFC 1813).
// This is a disk image channel, never a general-purpose path export.
#include "TransportInternal.h"
#include <arpa/inet.h>
#include <errno.h>
#include <stdio.h>
#include <string.h>

enum {
    NFS = 100003, MOUNT = 100005, V3 = 3,
    GETATTR = 1, SETATTR = 2, LOOKUP = 3, ACCESS = 4, READ = 6, WRITE = 7,
    READDIR = 16, READDIRPLUS = 17, FSSTAT = 18, FSINFO = 19, PATHCONF = 20, COMMIT = 21,
    N_OK = 0, N_PERM = 1, N_NOENT = 2, N_IO = 5, N_ACCES = 13, N_NOTDIR = 20, N_ISDIR = 21,
    N_INVAL = 22, N_FBIG = 27, N_NOSPC = 28, N_ROFS = 30, N_DQUOT = 69, N_STALE = 70,
    N_NOT_SYNC = 10002, N_BAD_COOKIE = 10003, N_TOOSMALL = 10005,
    AUTH_NONE = 0, AUTH_SYS = 1, ROOT = 1, DISK = 2,
    UNSTABLE = 0, FILE_SYNC = 2
};

static const char image_name[] = "disk.raw";
typedef struct { const uint8_t *p; size_t left; bool invalid; } Input;
typedef struct { uint8_t *p; size_t used; bool invalid; } Output;
typedef struct { const uint8_t *data; uint32_t len; } Blob;

static const uint8_t *take(Input *x, size_t n) {
    if (x->invalid || n > x->left) { x->invalid = true; return NULL; }
    const uint8_t *data = x->p;
    x->p += n;
    x->left -= n;
    return data;
}

static uint32_t get32(Input *x) {
    const uint8_t *data = take(x, 4);
    uint32_t v = 0;
    if (data) memcpy(&v, data, 4);
    return ntohl(v);
}

static uint64_t get64(Input *x) {
    const uint64_t hi = get32(x);
    return (hi << 32) | get32(x);
}

static Blob get_blob(Input *x, uint32_t limit) {
    uint32_t n = get32(x);
    if (n > limit) x->invalid = true;
    const uint8_t *p = take(x, ((size_t)n + 3) & ~(size_t)3);
    return (Blob){ p, p ? n : 0 };
}

static bool equal(Blob blob, const char *s) {
    return blob.data && blob.len == strlen(s) && memcmp(blob.data, s, blob.len) == 0;
}

static bool complete(const Input *x) { return !x->invalid && !x->left; }

static uint8_t *reserve(Output *o, size_t n) {
    if (o->invalid || n > SD_MAX_RPC - o->used) { o->invalid = true; return NULL; }
    uint8_t *data = o->p + o->used;
    o->used += n;
    return data;
}

static void put(Output *o, const void *p, size_t n) {
    uint8_t *dest = reserve(o, n);
    if (dest && n) memcpy(dest, p, n);
}

static void put32(Output *o, uint32_t value) {
    uint32_t v = htonl(value);
    put(o, &v, sizeof v);
}

static void put64(Output *o, uint64_t value) {
    put32(o, (uint32_t)(value >> 32));
    put32(o, (uint32_t)value);
}

static void pad(Output *o, size_t n) {
    static const uint8_t zeros[3] = {0};
    put(o, zeros, (4 - n % 4) % 4);
}

static void put_blob(Output *o, const void *p, uint32_t n) {
    put32(o, n);
    put(o, p, n);
    pad(o, n);
}

static void put_time(Output *o, struct timespec ts) {
    put32(o, (uint32_t)ts.tv_sec);
    put32(o, (uint32_t)ts.tv_nsec);
}

static void put_handle(Output *o, const SDTransport *s, int object) {
    put_blob(o, object == ROOT ? s->root : s->file, SD_HANDLE);
}

static uint32_t nfs_error(int e) {
    switch (e) {
        case 0: return N_OK;
        case EFBIG: return N_FBIG;
        case ENOSPC: return N_NOSPC;
        case EDQUOT: return N_DQUOT;
        case EACCES: return N_ACCES;
        case EROFS: return N_ROFS;
        case EINVAL: return N_INVAL;
        default: return N_IO;
    }
}

static void attributes(Output *o, const SDTransport *s, int object) {
    bool root = object == ROOT;
    uint64_t size = root ? 512 : s->size;
    put32(o, root ? 2 : 1);
    put32(o, root ? 0700 : 0600);
    put32(o, root ? 2 : 1);
    put32(o, s->uid);
    put32(o, s->gid);
    put64(o, size);
    put64(o, size);
    put64(o, 0); // rdev
    put64(o, s->port);
    put64(o, object);
    put_time(o, root ? s->created : s->modified);
    put_time(o, root ? s->created : s->modified);
    put_time(o, root ? s->created : s->changed);
}

static void after(Output *o, const SDTransport *s, int object) {
    put32(o, object != 0);
    if (object) attributes(o, s, object);
}

static void wcc(Output *o, const SDTransport *s, int object,
                struct timespec modified, struct timespec changed) {
    put32(o, object == DISK);
    if (object == DISK) {
        put64(o, s->size);
        put_time(o, modified);
        put_time(o, changed);
    }
    after(o, s, object);
}

static struct timespec now(void) {
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return ts;
}

static bool optional_value(Input *x) {
    uint32_t v = get32(x);
    if (v > 1) x->invalid = true;
    return v != 0;
}

static struct timespec request_time(Input *x, struct timespec original) {
    uint32_t how = get32(x);
    if (how == 0) return original;
    if (how == 1) return now();
    if (how != 2) x->invalid = true;
    struct timespec wanted;
    wanted.tv_sec = get32(x);
    wanted.tv_nsec = get32(x);
    if (wanted.tv_nsec > 999999999L) x->invalid = true;
    return wanted;
}

static void set_attributes(SDTransport *s, int object, uint32_t status, Input *x, Output *o) {
    struct timespec modified = s->modified, changed = s->changed;
    bool invalid = object != DISK;
    if (optional_value(x) && get32(x) != 0600) invalid = true;
    if (optional_value(x) && get32(x) != s->uid) invalid = true;
    if (optional_value(x) && get32(x) != s->gid) invalid = true;
    if (optional_value(x) && get64(x) != s->size) invalid = true;
    (void)request_time(x, modified);
    struct timespec wanted = request_time(x, modified);
    if (optional_value(x)) {
        uint32_t seconds = get32(x);
        uint32_t nanos = get32(x);
        if (!status && (seconds != changed.tv_sec || nanos != changed.tv_nsec)) status = N_NOT_SYNC;
    }
    if (!complete(x)) return;
    if (!status && invalid) status = N_PERM;
    if (!status) { s->modified = wanted; s->changed = now(); }
    put32(o, status);
    wcc(o, s, object, modified, changed);
}

static void directory(SDTransport *s, int object, uint32_t status, bool plus, Input *x, Output *o) {
    uint64_t cookie = get64(x);
    const uint8_t *verifier = take(x, 8);
    uint32_t directory_bytes = get32(x);
    uint32_t max = plus ? get32(x) : directory_bytes;
    if (!complete(x)) return;
    if (!status && object != ROOT) status = N_NOTDIR;
    if (!status && (cookie > 3 || (cookie != 0 && memcmp(verifier, s->verifier, 8)))) status = N_BAD_COOKIE;
    if (!status && max < 108) status = N_TOOSMALL;
    const size_t start = o->used;
    put32(o, status);
    after(o, s, object);
    if (status) return;
    put(o, s->verifier, sizeof s->verifier);
    static const char *const names[] = {".", "..", image_name};
    unsigned entry = (unsigned)cookie;
    while (entry < 3) {
        size_t previous = o->used;
        int which = entry < 2 ? ROOT : DISK;
        put32(o, 1);
        put64(o, which);
        put_blob(o, names[entry], (uint32_t)strlen(names[entry]));
        put64(o, entry + 1);
        size_t name_size = o->used - previous;
        if (plus) {
            after(o, s, which);
            put32(o, 1);
            put_handle(o, s, which);
        }
        if (o->used - start + 8 > max || name_size > directory_bytes) {
            o->used = previous;
            if (entry == cookie) {
                o->used = start;
                put32(o, N_TOOSMALL);
                after(o, s, object);
                return;
            }
            break;
        }
        directory_bytes -= (uint32_t)name_size;
        ++entry;
    }
    put32(o, 0);
    put32(o, entry == 3);
}

static void read_image(SDTransport *s, int object, uint32_t status, Input *x, Output *o) {
    uint64_t offset = get64(x);
    uint32_t count = get32(x);
    if (!complete(x)) return;
    if (!status && object != DISK) status = N_ISDIR;
    if (count > SD_PAYLOAD) count = SD_PAYLOAD;
    if (offset >= s->size) count = 0;
    else if (count > s->size - offset) count = (uint32_t)(s->size - offset);
    size_t start = o->used;
    put32(o, status);
    after(o, s, object);
    if (status) return;
    put32(o, count);
    put32(o, offset >= s->size || count == s->size - offset);
    put32(o, count);
    uint8_t *output = reserve(o, count);
    if (!output) return;
    int err = count ? s->read(s->context, offset, output, count) : 0;
    if (err) {
        o->used = start;
        put32(o, nfs_error(err));
        after(o, s, object);
    } else pad(o, count);
}

typedef struct {
    const uint8_t *args;
    CC_LONG length;
    uint8_t *digest;
    bool done;
} SDWriteHash;

static void hash_write(void *context) {
    SDWriteHash *job = context;
    CC_SHA256(job->args, job->length, job->digest);
    job->done = true;
}

static bool has_xid(const SDWriteCache *cache, uint32_t xid) {
    for (size_t i = 0; i < cache->count; i++)
        if (cache->xids[i] == xid) return true;
    return false;
}

static const SDWriteReply *find_write(const SDWriteCache *cache, uint32_t xid, const uint8_t *digest) {
    for (size_t i = 0; i < cache->count; ++i) {
        if (cache->xids[i] == xid &&
            !memcmp(cache->entries[i].digest, digest, CC_SHA256_DIGEST_LENGTH)) {
            return &cache->entries[i];
        }
    }
    return NULL;
}

static void remember_write(SDWriteCache *cache, uint32_t xid, const uint8_t *digest, const uint8_t *reply) {
    size_t i = cache->next;
    cache->xids[i] = xid;
    memcpy(cache->entries[i].digest, digest, CC_SHA256_DIGEST_LENGTH);
    memcpy(cache->entries[i].reply, reply, SD_WRITE_REPLY);
    cache->next = (i + 1) % SD_REPLAY_LIMIT;
    if (cache->count < SD_REPLAY_LIMIT) ++cache->count;
}

static void write_image(SDTransport *s, uint32_t xid, int object, uint32_t status,
                        bool commit, Input *x, Output *o) {
    const uint8_t *args = x->p;
    uint64_t offset = get64(x);
    uint32_t count = get32(x);
    uint32_t stable = commit ? FILE_SYNC : get32(x);
    Blob bytes = {0};
    if (!commit) bytes = get_blob(x, SD_PAYLOAD);
    if (!complete(x)) return;
    struct timespec modified = s->modified, changed = s->changed;
    const SDWriteReply *previous = NULL;
    uint8_t digest[CC_SHA256_DIGEST_LENGTH];
    if (!status && object != DISK) status = N_ISDIR;
    if (!commit) {
        if (!status && (stable > FILE_SYNC || count != bytes.len)) status = N_INVAL;
        if (!status && (offset > s->size || count > s->size - offset)) status = N_FBIG;
        if (!status && count) {
            // The only valid object here is this transport's disk.raw. Include
            // offset, count, stability, data length and bytes, excluding XDR pad.
            SDWriteHash job = {args, (CC_LONG)(bytes.data + count - args), digest, false};
            // The RPC worker owns the replay cache. A known XID must be
            // checked in full before writing. For a new XID we can overlap
            // the exact same digest with encoding, then join before reply.
            if (count < 256 * 1024 || has_xid(&s->writes, xid)) {
                hash_write(&job);
                previous = find_write(&s->writes, xid, digest);
            }
            if (!previous) {
                status = nfs_error(s->write(s->context, offset, bytes.data, count,
                                            job.done ? NULL : hash_write, &job));
                if (!status && !job.done) hash_write(&job);
                if (!status) s->modified = s->changed = now();
            }
        }
    }
    // Recheck stable requests even on a hit. A failed barrier must surface,
    // and the saved entry still prevents an older write from running again.
    if (!status && stable != UNSTABLE) status = nfs_error(s->sync(s->context));
    if (!status && previous) {
        put(o, previous->reply, sizeof previous->reply);
        return;
    }
    size_t start = o->used;
    put32(o, status);
    wcc(o, s, object, modified, changed);
    if (!status) {
        if (!commit) {
            put32(o, count);
            put32(o, stable == UNSTABLE ? UNSTABLE : FILE_SYNC);
        }
        put(o, s->verifier, 8);
        // Save successful results before the TCP send, which can itself fail.
        if (!commit && count && !o->invalid && o->used - start == SD_WRITE_REPLY) {
            remember_write(&s->writes, xid, digest, o->p + start);
        }
    }
}

enum { RPC_SUCCESS, RPC_PROGRAM, RPC_VERSION, RPC_PROCEDURE, RPC_ARGUMENTS, RPC_SYSTEM };

static int nfs_call(SDTransport *s, uint32_t xid, uint32_t method, Input *x, Output *o, bool *verified) {
    if (!method) return RPC_SUCCESS;
    Blob fh = get_blob(x, 64);
    int object = 0;
    if (fh.len == SD_HANDLE && atomic_load(&s->issued_handle)) {
        if (timingsafe_bcmp(fh.data, s->root, SD_HANDLE) == 0) object = ROOT;
        else if (timingsafe_bcmp(fh.data, s->file, SD_HANDLE) == 0) object = DISK;
    }
    uint32_t status = object ? N_OK : N_STALE;
    if (object) *verified = true;
    // Metadata probes allow the kernel to complete the mount. No caller can
    // reach backing data until the controller has identified the mounted export.
    if (object && (method == READ || method == WRITE || method == COMMIT || method == SETATTR) &&
        !atomic_load(&s->serving_image)) status = N_ACCES;
    switch (method) {
        case GETATTR:
            put32(o, status);
            if (!status) attributes(o, s, object);
            break;
        case SETATTR: set_attributes(s, object, status, x, o); break;
        case LOOKUP: {
            Blob name = get_blob(x, 255);
            if (!status && object != ROOT) status = N_NOTDIR;
            int which = equal(name, image_name) ? DISK : (equal(name, ".") || equal(name, "..")) ? ROOT : 0;
            if (!status && !which) status = N_NOENT;
            put32(o, status);
            if (!status) { put_handle(o, s, which); after(o, s, which); }
            after(o, s, object);
            break;
        }
        case ACCESS: {
            uint32_t requested = get32(x);
            put32(o, status);
            after(o, s, object);
            // Root permits read + lookup. Only disk.raw permits read + modify + extend.
            if (!status) put32(o, requested & (object == ROOT ? 3u : 13u));
            break;
        }
        case READ: read_image(s, object, status, x, o); break;
        case WRITE: case COMMIT: write_image(s, xid, object, status, method == COMMIT, x, o); break;
        case READDIR: case READDIRPLUS: directory(s, object, status, method == READDIRPLUS, x, o); break;
        case FSSTAT:
            put32(o, status);
            after(o, s, object);
            if (!status) {
                // Capacity of this one-file transport. The inner filesystem controls its free space.
                put64(o, s->size); put64(o, 0); put64(o, 0);
                put64(o, 2); put64(o, 0); put64(o, 0); put32(o, 0);
            }
            break;
        case FSINFO:
            put32(o, status);
            after(o, s, object);
            if (!status) {
                for (int rw = 0; rw < 2; ++rw) {
                    put32(o, SD_PAYLOAD); put32(o, SD_PAYLOAD); put32(o, 4096);
                }
                put32(o, 4096);
                put64(o, s->size);
                put32(o, 0); put32(o, 1);
                put32(o, 8 | 16); // FSF3_HOMOGENEOUS, FSF3_CANSETTIME
            }
            break;
        case PATHCONF:
            put32(o, status);
            after(o, s, object);
            if (!status) {
                put32(o, 1); put32(o, 255); put32(o, 1); put32(o, 1); put32(o, 0); put32(o, 1);
            }
            break;
        default: return RPC_PROCEDURE;
    }
    return RPC_SUCCESS;
}

static int mount_call(SDTransport *s, uint32_t method, Input *x, Output *o) {
    switch (method) {
        case 0: case 4: break;
        case 1: {
            Blob path = get_blob(x, 1024);
            if (!complete(x)) return RPC_ARGUMENTS;
            if (path.len != strlen(s->export_path) ||
                timingsafe_bcmp(path.data, s->export_path, path.len) ||
                !atomic_exchange(&s->accepting_mount, false)) {
                put32(o, N_ACCES);
            } else {
                atomic_store(&s->issued_handle, true);
                put32(o, N_OK);
                put_handle(o, s, ROOT);
                put32(o, 1);
                put32(o, AUTH_SYS);
            }
            break;
        }
        case 2: case 5: put32(o, 0); break; // no public enumeration
        case 3: (void)get_blob(x, 1024); break;
        default: return RPC_PROCEDURE;
    }
    return RPC_SUCCESS;
}

static bool caller_is_owner(Blob credentials, uid_t uid, bool mount_helper) {
    Input x = {credentials.data, credentials.len, false};
    (void)get32(&x);
    (void)get_blob(&x, 255);
    uint32_t claimed = get32(&x);
    (void)get32(&x);
    uint32_t groups = get32(&x);
    #ifdef SD_TRANSPORT_TRACE
    fprintf(stderr, "claimed=%u want=%u groups=%u\n", claimed, uid, groups);
#endif
    if (groups > 16) return false;
    (void)take(&x, 4 * groups);
    return complete(&x) && (claimed == uid || (mount_helper && claimed == 0));
}

size_t sd_rpc(SDTransport *s, const uint8_t *in, size_t length, uint8_t *out, bool *verified) {
    if (length > SD_MAX_RPC) return 0;
    Input x = {in, length, false};
    Output o = {out, 0, false};
    uint32_t xid = get32(&x);
    if (get32(&x) != 0 || x.invalid) return 0;
    uint32_t version = get32(&x);
    uint32_t program = get32(&x);
    uint32_t api = get32(&x);
    uint32_t method = get32(&x);
    uint32_t auth = get32(&x);
    Blob credentials = get_blob(&x, 400);
    (void)get32(&x);
    (void)get_blob(&x, 400);
    put32(&o, xid);
    put32(&o, 1); // REPLY
    if (version != 2) {
        put32(&o, 1); put32(&o, 0); put32(&o, 2); put32(&o, 2);
        return o.used;
    }
    // AUTH_SYS is a server-side check, not a secret. The random one-shot
    // mount path and unguessable handles protect access to the sole object.
    // Darwin's kernel sends UID 0 for MOUNT even on a user-owned mount.
    // Only the mounting UID may invoke operations with file handles.
    bool bootstrap = program == MOUNT || method == 0;
    bool authorized = (auth == AUTH_SYS && caller_is_owner(credentials, s->uid, bootstrap)) ||
                      (method == 0 && auth == AUTH_NONE && credentials.len == 0);
#ifdef SD_TRANSPORT_TRACE
    fprintf(stderr, "rpc %u/%u/%u auth=%u owner=%d\n", program, api, method, auth, authorized);
#endif
    if (x.invalid || !authorized) {
        put32(&o, 1); put32(&o, 1); put32(&o, 1); // DENIED, AUTH_ERROR, AUTH_BADCRED
        return o.used;
    }
    put32(&o, 0); put32(&o, AUTH_NONE); put32(&o, 0);
    size_t mark = o.used;
    put32(&o, RPC_SUCCESS);
    int error;
    if (program != NFS && program != MOUNT) error = RPC_PROGRAM;
    else if (program == MOUNT && api == 1 && method == 3) error = mount_call(s, method, &x, &o);
    else if (api != V3) error = RPC_VERSION;
    else if (program == NFS) error = nfs_call(s, xid, method, &x, &o, verified);
    else error = mount_call(s, method, &x, &o);
    if (!error && !complete(&x)) error = RPC_ARGUMENTS;
    if (o.invalid) error = RPC_SYSTEM;
    if (error) {
        o.used = mark;
        o.invalid = false;
        put32(&o, error);
        if (error == RPC_VERSION) { put32(&o, V3); put32(&o, V3); }
    }
    return o.used;
}
