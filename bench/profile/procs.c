// procs ROOT_PID INTERVAL_MS [PRIVATE_WAL_PATH] > processes.csv [2> journal.csv]
// Sample only a caller-selected, same-user build tree. Each sweep starts
// with its root. Children too short-lived to be observed have no rows.
#ifndef _DARWIN_C_SOURCE
#define _DARWIN_C_SOURCE
#endif
#include <sys/types.h>
#include <sys/proc.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <err.h>
#include <errno.h>
#include <inttypes.h>
#include <libproc.h>
#include <limits.h>
#include <mach/mach_time.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

typedef struct {
    pid_t pid, parent;
} Candidate;

static Candidate *queue;
static pid_t *children;
static size_t length, capacity, child_capacity;
static mach_timebase_info_data_t timebase;
static pid_t self;
static uid_t owner;

static uint64_t nanoseconds(uint64_t ticks) {
    return (uint64_t)((__uint128_t)ticks * timebase.numer / timebase.denom);
}

static int number(const char *text) {
    char *end;
    errno = 0;
    long value = strtol(text, &end, 10);
    if (*text < '0' || *text > '9' || *end || errno || value < 1 || value > INT_MAX)
        errx(2, "expected a positive integer");
    return (int)value;
}

static const char *label(const struct proc_bsdinfo *info) {
    static const char *const names[] = {"cargo", "rustc", "clang", "ld", "rust-objcopy"};
    const char *name = info->pbi_name[0] ? info->pbi_name : info->pbi_comm;
    size_t limit = info->pbi_name[0] ? sizeof info->pbi_name : sizeof info->pbi_comm;
    for (size_t i = 0; i < sizeof names / sizeof names[0]; ++i)
        if (!strncmp(name, names[i], limit)) return names[i];
    return "other";
}

static void *grow(void *buffer, size_t *count, size_t width) {
    if (*count > INT_MAX / width / 2) errx(1, "process tree too large");
    *count = *count ? *count * 2 : 32;
    void *next = realloc(buffer, *count * width);
    if (!next) err(1, "grow sample buffer");
    return next;
}

static void enqueue(pid_t pid, pid_t parent) {
    if (pid <= 1 || pid == self) return;
    for (size_t i = 0; i < length; ++i)
        if (queue[i].pid == pid) return;
    if (length == capacity) queue = grow(queue, &capacity, sizeof *queue);
    queue[length++] = (Candidate){pid, parent};
}

static int list_children(pid_t pid) {
    // This libproc wrapper accepts a byte capacity but returns a PID count.
    if (!child_capacity) children = grow(children, &child_capacity, sizeof *children);
    for (;;) {
        int n = proc_listchildpids(pid, children, (int)(child_capacity * sizeof *children));
        if (n < 0) {
            if (errno == EINTR) continue;
            if (errno == ESRCH) return 0;
            err(1, "list children");
        }
        if ((size_t)n < child_capacity) return n;
        children = grow(children, &child_capacity, sizeof *children);
    }
}

static bool read_info(pid_t pid, int flavor, void *result, int size) {
    int n;
    do {
        errno = 0;
        n = proc_pidinfo(pid, flavor, 0, result, size);
    } while (n <= 0 && errno == EINTR);
    return n == size;
}

static bool matches(Candidate process, const struct proc_bsdinfo *info) {
    return info->pbi_pid == (uint32_t)process.pid &&
           (!process.parent || info->pbi_ppid == (uint32_t)process.parent) &&
           info->pbi_uid == owner && info->pbi_ruid == owner &&
           info->pbi_status != SZOMB && !(info->pbi_flags & PROC_FLAG_INEXIT);
}

static uint64_t generation(const struct proc_bsdinfo *info) {
    return info->pbi_start_tvsec * UINT64_C(1000000) + info->pbi_start_tvusec;
}

static bool sample(Candidate process, uint64_t stamp) {
    static uint64_t root_generation;
    struct proc_taskallinfo all;
    const struct proc_bsdinfo *info = &all.pbsd;
    if (!read_info(process.pid, PROC_PIDTASKALLINFO, &all, sizeof all) || !matches(process, info))
        return false;
    uint64_t birth = generation(info);
    if (!process.parent) {
        if (root_generation && birth != root_generation) return false;
        root_generation = birth;
    }

    struct rusage_info_v2 io = {0};
    bool available = proc_pid_rusage(process.pid, RUSAGE_INFO_V2, (rusage_info_t *)&io) == 0;
    uint64_t start = available ? nanoseconds(io.ri_proc_start_abstime) : 0;
    // A child born during this sweep belongs in the next snapshot.
    if (start > stamp || (available && io.ri_proc_exit_abstime)) return false;
    int count = list_children(process.pid);
    struct proc_bsdinfo after;
    // Never follow children or combine counters across a PID reuse or reparent.
    if (!read_info(process.pid, PROC_PIDTBSDINFO, &after, sizeof after) ||
        !matches(process, &after) || generation(&after) != birth) return false;

    const struct proc_taskinfo *task = &all.ptinfo;
    printf("%" PRIu64 ",%d,%" PRIu32 ",%s,%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",",
           stamp, process.pid, info->pbi_ppid, label(info), nanoseconds(task->pti_total_user),
           nanoseconds(task->pti_total_system), task->pti_resident_size);
    if (available) printf("%" PRIu64 ",%" PRIu64, io.ri_diskio_bytesread, io.ri_diskio_byteswritten);
    else putchar(',');
    printf(",%" PRIu32 ",%" PRIu32 ",", (uint32_t)task->pti_faults, (uint32_t)task->pti_pageins);
    if (start) printf("%" PRIu64, start);
    putchar('\n');
    for (int i = 0; i < count; ++i) enqueue(children[i], process.pid);
    return true;
}

// No open or checkpoint. Observe the journal's allocation once per process sweep.
static void observe_journal(const char *path, uint64_t stamp) {
    struct stat st;
    if (lstat(path, &st)) {
        if (errno != ENOENT) err(1, "journal metadata");
        memset(&st, 0, sizeof st);
    } else if (!S_ISREG(st.st_mode) || st.st_uid != owner || st.st_nlink != 1 ||
               st.st_size < 0 || st.st_blocks < 0 || (uint64_t)st.st_blocks > UINT64_MAX / 512) {
        errx(1, "unexpected journal metadata");
    }
    if (fprintf(stderr, "%" PRIu64 ",%" PRIu64 ",%" PRIu64 "\n", stamp, (uint64_t)st.st_size,
                (uint64_t)st.st_blocks * 512) < 0)
        err(1, "write journal sample");
}

int main(int argc, char **argv) {
    if (argc != 3 && argc != 4) errx(2, "usage: procs ROOT_PID INTERVAL_MS [PRIVATE_WAL_PATH]");
    self = getpid();
    owner = geteuid();
    pid_t root = number(argv[1]);
    if (root <= 1 || root == self) errx(2, "expected a separate build process");
    uint64_t interval = (uint64_t)number(argv[2]) * UINT64_C(1000000);
    if (mach_timebase_info(&timebase) != KERN_SUCCESS || !timebase.denom)
        errx(1, "cannot determine clock timebase");

    puts("timestamp_ns,pid,ppid,name,user_ns,system_ns,rss_bytes,read_bytes,written_bytes,"
         "faults,pageins,start_ns");
    bool observed = false;
    if (argc == 4) fputs("timestamp_ns,logical_bytes,allocated_bytes\n", stderr);
    for (;;) {
        uint64_t stamp = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
        length = 0;
        enqueue(root, 0);
        if (!sample(queue[0], stamp)) break;
        observed = true;
        for (size_t i = 1; i < length; ++i) sample(queue[i], stamp);
        if (argc == 4) observe_journal(argv[3], stamp);
        if (fflush(stdout) || ferror(stdout)) err(1, "write samples");
        uint64_t elapsed = clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - stamp;
        uint64_t wait = interval - elapsed % interval;
        struct timespec delay = {(time_t)(wait / 1000000000), (long)(wait % 1000000000)};
        while (nanosleep(&delay, &delay) < 0)
            if (errno != EINTR) err(1, "sleep between samples");
    }
    free(queue);
    free(children);
    if (!observed) errx(1, "root unavailable, exited or owned by another user");
    return 0;
}
