// Bench-only staging for a caller holding exclusive ownership of its scratch
// trees. The caller handles publication and all cleanup, including failures.
// Keep the previous signed executable on its original inode. A fresh clone
// has never been executed, so no signature cache for OLD needs invalidation.
#include <sys/types.h>
#include <sys/clonefile.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/xattr.h>
#include <err.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

enum { BLOCK = 16 * 1024, WINDOW = 1024 * 1024 };
static unsigned char fresh[WINDOW], prior[WINDOW];
static const int safety = O_CLOEXEC | O_NONBLOCK | O_NOFOLLOW_ANY;
static uint64_t changed_bytes, write_calls, compare_ns, copy_ns;

static uint64_t now(void) { return clock_gettime_nsec_np(CLOCK_UPTIME_RAW); }

static int checked(int result, const char *operation) {
    if (result < 0) err(1, "%s", operation);
    return result;
}

static void require(bool condition, const char *message) {
    if (!condition) errx(1, "%s", message);
}

static bool same(const struct stat *a, const struct stat *b) {
    return a->st_dev == b->st_dev && a->st_ino == b->st_ino;
}

static bool unchanged(const struct stat *a, const struct stat *b) {
    return same(a, b) && a->st_size == b->st_size && a->st_mode == b->st_mode &&
           a->st_nlink == b->st_nlink && a->st_uid == b->st_uid && a->st_gid == b->st_gid &&
           a->st_flags == b->st_flags &&
           a->st_mtimespec.tv_sec == b->st_mtimespec.tv_sec &&
           a->st_mtimespec.tv_nsec == b->st_mtimespec.tv_nsec &&
           a->st_ctimespec.tv_sec == b->st_ctimespec.tv_sec &&
           a->st_ctimespec.tv_nsec == b->st_ctimespec.tv_nsec;
}

// Mode bits alone cannot prove a directory private when it has an ACL.
static struct stat inspect(int fd, bool directory) {
    struct stat s;
    filesec_t security = filesec_init();
    if (!security) err(1, "filesec_init");
    checked(fstatx_np(fd, &s, security), "fstatx_np");
    int acl = 0;
    checked(filesec_query_property(security, FILESEC_ACL, &acl), "query ACL");
    filesec_free(security);
    require(!acl && s.st_uid == geteuid() && s.st_nlink > 0 &&
            !(s.st_flags & (SF_DATALESS | UF_COMPRESSED)) && !(s.st_mode & 07000),
            "unsupported ownership, ACL, flags or mode");
    if (directory) {
        require(S_ISDIR(s.st_mode) && (s.st_mode & 0777) == 0700, "expected private staging directory");
    } else {
        require(S_ISREG(s.st_mode), "expected regular file");
        // Darwin may attach provenance automatically. Refuse all other
        // xattrs, including quarantine, external signatures and forks.
        static const char allowed[] = "com.apple.provenance";
        char names[sizeof allowed];
        ssize_t n = flistxattr(fd, names, sizeof names, XATTR_SHOWCOMPRESSION);
        if (n < 0) err(1, "list extended attributes");
        require(n == 0 || (n == (ssize_t)sizeof allowed && !memcmp(names, allowed, sizeof allowed)),
                "unsupported extended attributes");
    }
    return s;
}

static int read_only(const char *path) {
    return checked(open(path, O_RDONLY | safety), "open input");
}

static struct stat executable(int fd, bool allow_links) {
    struct stat s = inspect(fd, false);
    require(s.st_size > 0 && (s.st_mode & 0500) == 0500 && (allow_links || s.st_nlink == 1),
            "expected a nonempty executable with the permitted link count");
    return s;
}

static void recheck(int fd, const char *path, const struct stat *original) {
    struct stat pinned = inspect(fd, false);
    int named = read_only(path);
    struct stat current = inspect(named, false);
    checked(close(named), "close check");
    require(unchanged(original, &pinned) && unchanged(original, &current), "file changed or replaced");
}

static int stage(int dir, dev_t device, const char *name, int old, const struct stat *before,
                 const struct stat *source, uint64_t *clone_ns) {
    int out;
    if (old < 0) {
        out = checked(openat(dir, name, O_RDWR | O_CREAT | O_EXCL | safety, 0600), "create stage");
    } else {
        require(before->st_dev == device && !same(before, source), "unexpected clone source");
        uint64_t start = now();
        checked(fclonefileat(old, dir, name, CLONE_NOOWNERCOPY), "clone into stage");
        *clone_ns = now() - start;
        // Even a read-only prior generation can be cloned. Change permissions
        // only on its new, private, single-linked inode before opening for write.
        int pin = checked(openat(dir, name, O_RDONLY | safety), "pin clone");
        struct stat clone = inspect(pin, false);
        require(clone.st_dev == device && clone.st_nlink == 1 && clone.st_size == before->st_size &&
                !same(&clone, before) && !same(&clone, source), "unexpected clone");
        checked(fchmod(pin, 0600), "protect clone");
        clone = inspect(pin, false);
        out = checked(openat(dir, name, O_RDWR | safety), "open clone");
        struct stat opened = inspect(out, false);
        require(unchanged(&clone, &opened), "clone replaced");
        checked(close(pin), "close clone pin");
    }
    struct stat s = inspect(out, false);
    require(s.st_dev == device && s.st_nlink == 1 && s.st_size == before->st_size &&
            (s.st_mode & 0777) == 0600, "unexpected staging file");
    return out;
}

// A concurrent truncation gives a short read instead of a mapped-page fault.
static void read_exact(int fd, unsigned char *data, size_t n, off_t offset) {
    ssize_t got = pread(fd, data, n, offset);
    if (got < 0) err(1, "pread");
    require((size_t)got == n, "short read");
}

static void write_range(int fd, off_t offset, size_t start, size_t end) {
    if (start == end) return;
    uint64_t began = now();
    ssize_t n = pwrite(fd, fresh + start, end - start, offset + (off_t)start);
    if (n < 0) err(1, "pwrite");
    require((size_t)n == end - start, "short write");
    copy_ns += now() - began;
    changed_bytes += (uint64_t)n;
    write_calls++;
}

static size_t window(off_t remaining) {
    return remaining <= 0 ? 0 : remaining < WINDOW ? (size_t)remaining : WINDOW;
}

static void transfer(int input, int old, int out, off_t size, off_t previous) {
    uint64_t started = now();
    for (off_t off = 0; off < size;) {
        size_t n = window(size - off);
        size_t overlap = window(previous - off);
        if (overlap > n) overlap = n;
        read_exact(input, fresh, n, off);
        if (overlap) read_exact(old, prior, overlap, off);
        // Each equal block terminates the preceding dirty run. A growing
        // tail joins the last run. A seed writes one complete window.
        size_t start = 0;
        for (size_t i = 0; i < overlap; i += BLOCK) {
            size_t bytes = overlap - i < BLOCK ? overlap - i : BLOCK;
            if (!memcmp(fresh + i, prior + i, bytes)) {
                write_range(out, off, start, i);
                start = i + bytes;
            }
        }
        write_range(out, off, start, n);
        off += (off_t)n;
    }
    if (previous > size) {
        uint64_t began = now();
        checked(ftruncate(out, size), "shrink clone");
        copy_ns += now() - began;
    }
    uint64_t elapsed = now() - started;
    if (old < 0) copy_ns = elapsed;
    else compare_ns = elapsed - copy_ns;
}

static void verify(int input, int out, off_t size) {
    for (off_t off = 0; off < size;) {
        size_t n = window(size - off);
        read_exact(input, fresh, n, off);
        read_exact(out, prior, n, off);
        require(!memcmp(fresh, prior, n), "staged bytes differ");
        off += (off_t)n;
    }
}

int main(int argc, char **argv) {
    if (argc != 4) errx(2, "usage: patch NEW OLD|- STAGED");
    umask(0077);
    const char *slash = strrchr(argv[3], '/');
    const char *name = slash ? slash + 1 : argv[3];
    require(*name && strcmp(name, ".") && strcmp(name, ".."), "invalid stage name");
    char parent[PATH_MAX] = ".";
    if (slash) {
        size_t n = slash == argv[3] ? 1 : (size_t)(slash - argv[3]);
        require(n < sizeof parent, "stage directory name too long");
        memcpy(parent, argv[3], n);
        parent[n] = 0;
    }
    int dir = checked(open(parent, O_RDONLY | O_DIRECTORY | safety), "open stage directory");
    struct stat directory = inspect(dir, true);
    struct statfs volume;
    checked(fstatfs(dir, &volume), "stage filesystem");
    require((volume.f_flags & MNT_LOCAL) && !strcmp(volume.f_fstypename, "apfs"), "expected local APFS");
    int input = read_only(argv[1]);
    struct stat source = executable(input, false);
    int old = strcmp(argv[2], "-") ? read_only(argv[2]) : -1;
    struct stat before = old < 0 ? (struct stat){0} : executable(old, true);
    uint64_t clone_ns = 0;
    int out = stage(dir, directory.st_dev, name, old, &before, &source, &clone_ns);
    transfer(input, old, out, source.st_size, before.st_size);
    struct stat written = inspect(out, false);
    require(written.st_size == source.st_size && written.st_nlink == 1 &&
            (written.st_mode & 0777) == 0600, "staging file changed");
    checked(close(out), "close writer");

    uint64_t start = now();
    int ready = checked(openat(dir, name, O_RDWR | safety), "reopen stage");
    struct stat reopened = inspect(ready, false);
    require(unchanged(&written, &reopened), "stage replaced before verification");
    verify(input, ready, source.st_size);
    if (old >= 0) recheck(old, argv[2], &before);
    recheck(input, argv[1], &source);
    recheck(ready, argv[3], &written);
    uint64_t verify_ns = now() - start;
    start = now();
    checked(fchmod(ready, source.st_mode & 0777), "restore executable mode");
    checked(fsync(ready), "sync staged executable");
    checked(fsync(dir), "sync stage directory");
    uint64_t sync_ns = now() - start;
    struct stat final = inspect(ready, false);
    // chmod changes mode and ctime only.
    written.st_ctimespec = final.st_ctimespec;
    written.st_mode = source.st_mode;
    require(unchanged(&written, &final), "staged executable changed during sync");
    if (old >= 0) recheck(old, argv[2], &before);
    recheck(input, argv[1], &source);
    recheck(ready, argv[3], &final);
    int named = checked(open(parent, O_RDONLY | O_DIRECTORY | safety), "reopen stage directory");
    struct stat last = inspect(named, true);
    require(same(&directory, &last), "stage directory replaced");
    checked(close(named), "close directory check");
    checked(close(ready), "close stage");
    if (old >= 0) checked(close(old), "close old");
    checked(close(input), "close input");
    checked(close(dir), "close directory");
    checked(printf("{\"verified\":true,\"cloned\":%s,\"bytes\":%" PRId64 ",\"old_bytes\":%" PRId64
                   ",\"block_bytes\":%d,\"changed_bytes\":%" PRIu64 ",\"write_calls\":%" PRIu64
                   ",\"compare_ns\":%" PRIu64 ",\"copy_ns\":%" PRIu64 ",\"clone_ns\":%" PRIu64
                   ",\"verify_ns\":%" PRIu64 ",\"sync_ns\":%" PRIu64 "}\n",
                   old >= 0 ? "true" : "false", (int64_t)source.st_size, (int64_t)before.st_size,
                   BLOCK, changed_bytes, write_calls, compare_ns, copy_ns, clone_ns, verify_ns, sync_ns),
            "write report");
    checked(fflush(stdout), "flush report");
    return 0;
}
