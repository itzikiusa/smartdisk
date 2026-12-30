#ifndef SMARTDISK_BENCH_TRACE_H
#define SMARTDISK_BENCH_TRACE_H

#include <errno.h>
#include <stddef.h>
#include <stdint.h>
#include <time.h>

// Matches procs.c and Python clock_gettime_ns(CLOCK_UPTIME_RAW).
// Time the whole request, including lock contention, excluding CSV output.
typedef struct {
    uint64_t start_ns, offset;
    size_t length;
    char op;
} SDTraceRequest;

#define SD_TRACE_BEGIN(kind, off, len) \
    const SDTraceRequest sd_request = {clock_gettime_nsec_np(CLOCK_UPTIME_RAW), (off), (len), (kind)}
#define SD_TRACE_END(result) sd_trace_end(sd_request, (result))

// Only this fixed classification crosses the VFS boundary. xSync receives
// exactly the original flags and returns its unmodified SQLite result.
typedef enum { SD_TRACE_OTHER, SD_TRACE_WAL, SD_TRACE_MAIN } SDTraceFile;
static inline uint64_t sd_barrier_clock(void) {
    int saved = errno;
    uint64_t now = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    errno = saved;
    return now;
}
void sd_trace_xsync(uint64_t start, SDTraceFile file, int flags, int rc);

#endif
