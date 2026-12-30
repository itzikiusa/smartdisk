// macOS experiment. Run only on an idle, disposable, user-owned APFS cache.
// advise /canonical/path/to/cargo/<32-lowercase-hex> BUDGET_MiB < ranges.tsv
// Each line is RELATIVE_PATH<TAB>OFFSET_BYTES<TAB>LENGTH_BYTES<LF>, no header.
// Offsets and positive lengths are unsigned decimal. See valid_path for the
// allowed filename characters. stdin order sets priority. Repeated ranges
// consume budget again. A successful hint does not prove a disk read or a hit.
#ifndef _DARWIN_C_SOURCE
#define _DARWIN_C_SOURCE 1
#endif
#include <sys/types.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <err.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

enum { MIB = 1024 * 1024, MAX_ROWS = 32768, SD_PLAN_CAPACITY = 4 * MIB };
static const int read_flags = O_RDONLY | O_CLOEXEC | O_NOFOLLOW_ANY | O_NONBLOCK;

struct range {
    const char *path;
    uint64_t offset, length;
    ino_t inode;
    off_t size;
    struct timespec mtime, ctime;
};

static char input[SD_PLAN_CAPACITY + 1];
static struct range rows[MAX_ROWS];
static struct range *ordered[MAX_ROWS];

static void require(bool valid, const char *message) {
    if (!valid) errx(2, "%s", message);
}

static int checked(int result, const char *message) {
    if (result < 0) err(2, "%s", message);
    return result;
}

static uint64_t decimal(const char *s) {
    uint64_t value = 0;
    require(*s != '\0', "empty number");
    for (; *s; ++s) {
        require(*s >= '0' && *s <= '9', "expected unsigned decimal");
        unsigned digit = (unsigned)(*s - '0');
        require(value <= ((uint64_t)INT64_MAX - digit) / 10u, "number too large");
        value = value * 10u + digit;
    }
    return value;
}

static bool valid_path(const char *path) {
    if (!*path || strlen(path) >= PATH_MAX) return false;
    const char *part = path;
    for (;;) {
        size_t length = strspn(part, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-.+ ");
        if (!length || length > NAME_MAX || part[0] == ' ' || part[length - 1] == ' ' ||
            (length == 1 && part[0] == '.') || (length == 2 && !memcmp(part, "..", 2))) return false;
        if (!part[length]) return length > 5 && !strcmp(part + length - 5, ".rlib");
        if (part[length] != '/') return false;
        part += length + 1;
    }
}

static size_t read_rows(void) {
    size_t bytes = fread(input, 1, sizeof input, stdin);
    require(!ferror(stdin) && feof(stdin) && bytes && bytes <= SD_PLAN_CAPACITY &&
            input[bytes - 1] == '\n' && !memchr(input, '\0', bytes), "invalid or oversized TSV");
    size_t count = 0;
    for (char *line = input; line < input + bytes;) {
        require(count < MAX_ROWS, "too many ranges");
        char *end = strchr(line, '\n');
        *end = '\0';
        char *offset = strchr(line, '\t');
        require(offset != NULL, "missing offset field");
        *offset++ = '\0';
        char *length = strchr(offset, '\t');
        require(length != NULL, "missing length field");
        *length++ = '\0';
        require(valid_path(line), "expected a relative .rlib path without redirection");
        struct range *r = &rows[count];
        r->path = line;
        r->offset = decimal(offset);
        r->length = decimal(length);
        require(r->length && r->length <= (uint64_t)INT64_MAX - r->offset, "invalid byte range");
        ordered[count++] = r;
        line = end + 1;
    }
    return count;
}

static bool cargo_root(const char *path) {
    const char *leaf = strrchr(path, '/');
    return leaf && leaf - path >= 6 && !memcmp(leaf - 6, "/cargo", 6) &&
           strlen(leaf + 1) == 32 && strspn(leaf + 1, "0123456789abcdef") == 32;
}

static struct stat inspect(int fd, bool directory) {
    struct stat s;
    checked(fstat(fd, &s), "stat cache entry");
    require(s.st_uid == geteuid() && !(s.st_mode & 07022) && !(s.st_flags & SF_DATALESS),
            "unsafe cache ownership, permissions or flags");
    if (directory) {
        require(S_ISDIR(s.st_mode), "expected directory");
    } else {
        require(S_ISREG(s.st_mode) && s.st_nlink == 1 && s.st_size > 0,
                "expected nonempty single-link regular archive");
    }
    return s;
}

static int open_root(const char *path, dev_t *device) {
    require(path[0] == '/' && path[1] != '\0' && strlen(path) < PATH_MAX, "expected absolute cache root");
    int fd = checked(open(path, read_flags | O_DIRECTORY), "open cache root");
    struct stat root = inspect(fd, true);
    char canonical[PATH_MAX];
    checked(fcntl(fd, F_GETPATH, canonical), "resolve cache root");
    require(!strcmp(canonical, path) && (cargo_root(path) || (root.st_mode & 0777) == 0700),
            "expected a canonical Cargo cache or private smoke directory");
    struct statfs fs;
    checked(fstatfs(fd, &fs), "inspect filesystem");
    require((fs.f_flags & MNT_LOCAL) && !strcmp(fs.f_fstypename, "apfs"), "expected local APFS");
    *device = root.st_dev;
    return fd;
}

// Walk from the pinned root on both passes. Each intermediate directory
// must remain owned, non-writable by others and on the same filesystem.
static int archive(int root, dev_t device, const char *path, struct stat *info) {
    char name[PATH_MAX];
    memcpy(name, path, strlen(path) + 1);
    int parent = root;
    char *part = name;
    for (;;) {
        char *slash = strchr(part, '/');
        if (slash) *slash = '\0';
        int fd = checked(openat(parent, part, read_flags | (slash ? O_DIRECTORY : 0)), "open cache entry");
        if (parent != root) checked(close(parent), "close cache directory");
        *info = inspect(fd, slash != NULL);
        require(info->st_dev == device, "unexpected cache device");
        if (!slash) return fd;
        parent = fd;
        part = slash + 1;
    }
}

static int by_path(const void *left, const void *right) {
    const struct range *a = *(const struct range *const *)left;
    const struct range *b = *(const struct range *const *)right;
    return strcmp(a->path, b->path);
}

static bool unchanged(const struct range *row, const struct stat *s) {
    return row->inode == s->st_ino && row->size == s->st_size &&
           row->mtime.tv_sec == s->st_mtimespec.tv_sec && row->mtime.tv_nsec == s->st_mtimespec.tv_nsec &&
           row->ctime.tv_sec == s->st_ctimespec.tv_sec && row->ctime.tv_nsec == s->st_ctimespec.tv_nsec;
}

int main(int argc, char **argv) {
    uint64_t started = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    require(argc == 3, "usage: advise CACHE_ROOT BUDGET_MiB < ranges.tsv");
    uint64_t mib = decimal(argv[2]);
    require(mib >= 1 && mib <= 1024, "budget must be 1 through 1024 MiB");
    uint64_t budget = mib * MIB;
    long page_size = sysconf(_SC_PAGESIZE);
    require(page_size > 0 && budget % (uint64_t)page_size == 0, "unsupported page size");
    uint64_t page = (uint64_t)page_size;
    dev_t device;
    int root = open_root(argv[1], &device);
    size_t count = read_rows(), files = 0;
    uint64_t requested = 0, aligned = 0;

    // Validate every row, even those beyond the budget, before issuing
    // any advice. Sorting pointers saves repeated opens during validation.
    qsort(ordered, count, sizeof ordered[0], by_path);
    struct stat file = {0};
    for (size_t i = 0; i < count; ++i) {
        struct range *r = ordered[i];
        if (i == 0 || strcmp(r->path, ordered[i - 1]->path)) {
            int fd = archive(root, device, r->path, &file);
            checked(close(fd), "close validated archive");
            ++files;
        }
        r->inode = file.st_ino;
        r->size = file.st_size;
        r->mtime = file.st_mtimespec;
        r->ctime = file.st_ctimespec;
        require(r->offset < (uint64_t)r->size && requested <= UINT64_MAX - r->length,
                "invalid file offset or range total");
        requested += r->length;
        uint64_t end = r->offset + r->length;
        if (end > (uint64_t)r->size) end = (uint64_t)r->size;
        r->offset -= r->offset % page;
        r->length = ((end + page - 1) / page) * page - r->offset;
        require(aligned <= UINT64_MAX - r->length, "aligned byte count overflow");
        aligned += r->length;
    }

    uint64_t ready = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    uint64_t charged = 0, advised = 0;
    size_t hints = 0, errors = 0;
    int first_errno = 0, fd = -1;
    for (size_t i = 0; i < count && charged < budget; ++i) {
        const struct range *r = &rows[i];
        if (i == 0 || strcmp(r->path, rows[i - 1].path)) {
            if (fd >= 0) checked(close(fd), "close archive");
            fd = archive(root, device, r->path, &file);
            require(unchanged(r, &file), "archive changed after validation");
        }
        uint64_t charge = r->length < budget - charged ? r->length : budget - charged;
        uint64_t available = (uint64_t)r->size - r->offset;
        uint64_t bytes = charge < available ? charge : available;
        struct radvisory hint = {.ra_offset = (off_t)r->offset, .ra_count = (int)bytes};
        charged += charge;  // Charge all touched pages, including partial EOF and failed requests.
        ++hints;
        if (fcntl(fd, F_RDADVISE, &hint) < 0) {
            if (!errors) first_errno = errno;
            ++errors;
        } else {
            advised += bytes;
        }
    }
    if (fd >= 0) checked(close(fd), "close archive");
    checked(close(root), "close root");
    uint64_t ended = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    checked(printf("{\"files\":%zu,\"ranges\":%zu,\"requested_bytes\":%" PRIu64
                   ",\"aligned_bytes\":%" PRIu64 ",\"budget_bytes\":%" PRIu64
                   ",\"issued_bytes\":%" PRIu64 ",\"advised_bytes\":%" PRIu64
                   ",\"hints\":%zu,\"errors\":%zu,\"first_errno\":%d"
                   ",\"preflight_ns\":%" PRIu64 ",\"elapsed_ns\":%" PRIu64 "}\n",
                   files, count, requested, aligned, budget, charged, advised, hints, errors,
                   first_errno, ready - started, ended - started), "write counters");
    checked(fflush(stdout), "flush counters");
    return errors ? 1 : 0;
}
