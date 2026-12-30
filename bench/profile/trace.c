// Included by IO.c only in a -DSMARTDISK_PROFILE build. The mounted helper
// owns one image. Its launcher strips the environment and changes directory
// to the workspace, so mkdir -m 700 .smartdisk-profile there before mount.
// Use a new trace per mount. Checkpoint or eject before reading the final rows.
#include "trace.h"
#include <crt_externs.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static pthread_once_t sd_trace_once = PTHREAD_ONCE_INIT;
static FILE *sd_trace_stream, *sd_barrier_stream;
static char sd_trace_buffer[128 * 1024];
static char sd_barrier_buffer[64 * 1024];

static FILE *sd_trace_create(int dir, const char *name, char *buffer, size_t size, const char *header) {
    int fd = openat(dir, name, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) return NULL;
    FILE *stream = fdopen(fd, "w");
    if (!stream) { close(fd); return NULL; }
    if (setvbuf(stream, buffer, _IOFBF, size) || fputs(header, stream) == EOF || fflush(stream)) {
        fclose(stream);
        return NULL;
    }
    return stream;
}

static void sd_trace_open(void) {
    const char *directory = ".smartdisk-profile", *name = "requests.csv";
    const char *path = getenv("SMARTDISK_TRACE");
    char parent[PATH_MAX];
    if (path) {
        // Directly launched benchmark processes can select an absolute path.
        if (*path != '/') return;
        const char *slash = strrchr(path, '/');
        size_t n = (size_t)(slash - path);
        if (!n || n >= sizeof parent || !slash[1]) return;
        memcpy(parent, path, n);
        parent[n] = 0;
        directory = parent;
        name = slash + 1;
    } else if (*_NSGetArgc() < 2 || strcmp((*_NSGetArgv())[1], "serve")) {
        return;  // Never claim a mount's trace during seed import or export.
    }

    int dir = open(directory, O_DIRECTORY | O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (dir < 0) return;
    struct stat st;
    if (!fstat(dir, &st) && st.st_uid == geteuid() && (st.st_mode & 0777) == 0700) {
        sd_trace_stream = sd_trace_create(dir, name, sd_trace_buffer, sizeof sd_trace_buffer,
            "start_ns,op,offset,length,error,elapsed_ns\n");
        if (sd_trace_stream)
            sd_barrier_stream = sd_trace_create(dir, "barriers.csv", sd_barrier_buffer, sizeof sd_barrier_buffer,
                "start_ns,op,file,source,dirty_bytes,error,elapsed_ns,flags,commit_start_ns\n");
    }
    close(dir);
}

// One stdio call per row keeps concurrent completions intact. A trace failure
// must never change a disk request's result or leak file data into the trace.
static int sd_trace_end(SDTraceRequest r, int result) {
    int saved = errno;
    uint64_t elapsed = clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - r.start_ns;
    pthread_once(&sd_trace_once, sd_trace_open);
    if (sd_trace_stream)
        fprintf(sd_trace_stream, "%" PRIu64 ",%c,%" PRIu64 ",%zu,%d,%" PRIu64 "\n",
                r.start_ns, r.op, r.offset, r.length, result, elapsed);
    errno = saved;
    return result;
}

// SQLite runs the VFS synchronously. A thread-local scope links the nested
// xSync calls to their COMMIT without cross-attributing concurrent requests.
typedef struct {
    enum { SD_ORIGIN_OTHER, SD_ORIGIN_AUTO, SD_ORIGIN_SYNC, SD_ORIGIN_CHECKPOINT } origin;
    uint64_t commit_start;
    size_t dirty;
} SDTraceScope;
static _Thread_local SDTraceScope sd_scope;

#define SD_BARRIER_ENTER(kind) \
    const SDTraceScope sd_previous = sd_scope; \
    sd_scope = (SDTraceScope){.origin = SD_ORIGIN_##kind}
#define SD_BARRIER_LEAVE() (sd_scope = sd_previous)

// A commit duration includes any nested syncs and automatic checkpoint.
// The commit result is errno. A sync result is the raw SQLite code.
static void sd_trace_barrier(uint64_t start, int commit, SDTraceFile file, int flags, int result) {
    int saved = errno;
    uint64_t elapsed = sd_barrier_clock() - start;
    pthread_once(&sd_trace_once, sd_trace_open);
    if (sd_barrier_stream) {
        const char *type = file == SD_TRACE_WAL ? "wal" : file == SD_TRACE_MAIN ? "main" : "other";
        const char *source = sd_scope.origin == SD_ORIGIN_SYNC ? "sync" :
            sd_scope.origin == SD_ORIGIN_CHECKPOINT ? "checkpoint" :
            sd_scope.origin == SD_ORIGIN_AUTO && sd_scope.commit_start ? "auto" : "other";
        fprintf(sd_barrier_stream, "%" PRIu64 ",%s,%s,%s,%zu,%d,%" PRIu64 ",%d,%" PRIu64 "\n",
                start, commit ? "commit" : "sync", type, source, sd_scope.dirty, result, elapsed,
                flags, sd_scope.commit_start);
    }
    errno = saved;
}

void sd_trace_xsync(uint64_t start, SDTraceFile file, int flags, int rc) {
    sd_trace_barrier(start, 0, file, flags, rc);
}

static void sd_trace_commit_begin(size_t dirty) {
    sd_scope.dirty = dirty;
    sd_scope.commit_start = sd_barrier_clock();
}

static void sd_trace_commit_end(int error) {
    sd_trace_barrier(sd_scope.commit_start, 1, SD_TRACE_OTHER, 0, error);
    sd_scope.commit_start = 0;
    sd_scope.dirty = 0;
}

static void sd_trace_flush(void) {
    int saved = errno;
    pthread_once(&sd_trace_once, sd_trace_open);
    if (sd_trace_stream) fflush(sd_trace_stream);
    if (sd_barrier_stream) fflush(sd_barrier_stream);
    errno = saved;
}
