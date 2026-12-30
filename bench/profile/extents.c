// extents ROOT > map.tsv  (use a quiescent, disposable APFS tree)
// Physical byte offset, contiguous data bytes, relative name. Device offsets
// are exactly those reported by Darwin. An enclosing raw image may have an
// additional partition offset. Distinct APFS clones can share physical ranges.
#ifndef _DARWIN_C_SOURCE
#define _DARWIN_C_SOURCE
#endif
#include <dirent.h>
#include <err.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <unistd.h>

static struct {
    uint64_t files, links, skipped, extents, bytes, holes, unmapped, missing;
    int last_error;
} totals;
static char relative[PATH_MAX];
static dev_t device;
static off_t block_size;

// Only multiply linked files need a table. Every accepted inode belongs to
// the same device. Keep the first name encountered for each hard link set.
static ino_t *links;
static size_t capacity, used;

static bool seen(ino_t inode) {
    if (!inode) errx(1, "invalid APFS inode");
    if (used == capacity / 2) {
        size_t old = capacity;
        ino_t *previous = links;
        if (old > SIZE_MAX / 2) errx(1, "hard link table overflow");
        capacity = old ? old * 2 : 1024;
        links = calloc(capacity, sizeof *links);
        if (!links) err(1, "hard link table");
        used = 0;
        for (size_t i = 0; i < old; ++i)
            if (previous[i]) (void)seen(previous[i]);
        free(previous);
    }
    uint64_t key = inode;
    key = (key ^ (key >> 32)) * UINT64_C(0x9e3779b97f4a7c15);
    size_t i = (key ^ (key >> 29)) & (capacity - 1);
    while (links[i]) {
        if (links[i] == inode) return true;
        i = (i + 1) & (capacity - 1);
    }
    links[i] = inode;
    ++used;
    return false;
}

static void emit(off_t physical, off_t length) {
    if (!length) return;
    if (printf("%lld\t%lld\t%s\n", (long long)physical, (long long)length, relative) < 0)
        err(1, "extent output");
    ++totals.extents;
    totals.bytes += (uint64_t)length;
}

static void unmapped(off_t length, int error) {
    ++totals.unmapped;
    totals.missing += (uint64_t)length;
    if (error) totals.last_error = error;
}

static int query(int fd, off_t offset, off_t length, struct log2phys *result) {
    int rc;
    do {
        // F_LOG2PHYS_EXT uses both members as input and output. The Darwin
        // SDK supplies the packed layout. It does not use the file cursor.
        *result = (struct log2phys){.l2p_devoffset = offset, .l2p_contigbytes = length};
        rc = fcntl(fd, F_LOG2PHYS_EXT, result);
    } while (rc == -1 && errno == EINTR);
    return rc == -1 ? errno : 0;
}

static void map_file(int fd, off_t length) {
    off_t start = 0, pending = 0;
    for (off_t pos = 0; pos < length;) {
        off_t left = length - pos;
        off_t ask = left < (1LL << 30) ? left : (1LL << 30);
        struct log2phys extent;
        int error = query(fd, pos, ask, &extent);
        // Give the filesystem a full block for short final runs if needed.
        if (ask < block_size && (error || extent.l2p_contigbytes <= 0 || extent.l2p_devoffset < 0))
            error = query(fd, pos, block_size, &extent);
        off_t run = extent.l2p_contigbytes;
        off_t physical = extent.l2p_devoffset;
        if (run > left) run = left; // exclude allocation beyond EOF
        if (!error && run > 0 && physical >= 0 && physical <= INT64_MAX - run) {
            if (pending && start + pending != physical) {
                emit(start, pending);
                pending = 0;
            }
            if (!pending) start = physical;
            pending += run;
            pos += run;
            continue;
        }
        emit(start, pending);
        pending = 0;
        // A device offset of -1 denotes unbacked bytes. Confirm holes with
        // SEEK_DATA only on this slow path. Ordinary files may have no holes.
        off_t next;
        do { next = lseek(fd, pos, SEEK_DATA); } while (next < 0 && errno == EINTR);
        if (next < 0 && errno == ENXIO) next = length;
        if (next > pos && next <= length) {
            totals.holes += (uint64_t)(next - pos);
            pos = next;
        } else if (!error && run > 0) {
            unmapped(run, physical < 0 ? 0 : EOVERFLOW);
            pos += run;
        } else {
            // A failed query or zero run provides no safe next boundary.
            // Avoid inventing an address or spinning on an unsupported file.
            unmapped(left, error);
            break;
        }
    }
    emit(start, pending);
}

static void walk(int fd, size_t prefix) {
    DIR *dir = fdopendir(fd);
    if (!dir) err(1, "open directory stream");
    for (;;) {
        errno = 0;
        struct dirent *entry = readdir(dir);
        if (!entry) {
            if (errno) err(1, "read directory");
            break;
        }
        const char *name = entry->d_name;
        if (!strcmp(name, ".") || !strcmp(name, "..")) continue;
        if (strpbrk(name, "\t\r\n")) errx(1, "invalid TSV path");
        struct stat before, actual;
        if (fstatat(dirfd(dir), name, &before, AT_SYMLINK_NOFOLLOW)) err(1, "inspect entry");
        bool directory = S_ISDIR(before.st_mode);
        if (before.st_dev != device || (!directory && !S_ISREG(before.st_mode)) ||
            (directory && (before.st_flags & SF_DATALESS))) {
            ++totals.skipped;
            continue;
        }
        size_t at = prefix + (prefix != 0);
        size_t n = strlen(name);
        if (at >= sizeof relative || n >= sizeof relative - at) errx(1, "relative path too long");
        if (prefix) relative[prefix] = '/';
        memcpy(relative + at, name, n + 1);
        if (!directory) {
            if (before.st_nlink > 1 && seen(before.st_ino)) {
                ++totals.links;
                continue;
            }
            ++totals.files;
            if (!before.st_size) continue;
            // These may be placeholders or have data stored in other forks.
            if (before.st_flags & (SF_DATALESS | UF_COMPRESSED)) {
                unmapped(before.st_size, 0);
                continue;
            }
        }
        int child = openat(dirfd(dir), name, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK |
                           (directory ? O_DIRECTORY : 0));
        if (child < 0 || fstat(child, &actual)) err(1, "open entry");
        if (actual.st_dev != device || actual.st_ino != before.st_ino ||
            (actual.st_mode & S_IFMT) != (before.st_mode & S_IFMT))
            errx(1, "entry replaced during walk");
        if (directory) walk(child, at + n);
        else {
            map_file(child, actual.st_size);
            if (close(child)) err(1, "close file");
        }
    }
    if (closedir(dir)) err(1, "close directory");
}

int main(int argc, char **argv) {
    if (argc != 2) errx(2, "usage: extents ROOT");
    if (strpbrk(argv[1], "\t\r\n")) errx(1, "invalid profiling root");
    int root = open(argv[1], O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW_ANY);
    struct stat st;
    struct statfs fs;
    if (root < 0 || fstat(root, &st) || fstatfs(root, &fs)) err(1, "open profiling root");
    if (st.st_uid != geteuid() || strcmp(fs.f_fstypename, "apfs") || !(fs.f_flags & MNT_LOCAL))
        errx(1, "expected an owned local APFS directory");
    device = st.st_dev;
    block_size = fs.f_bsize;
    walk(root, 0);
    free(links);
    if (fflush(stdout) || ferror(stdout)) err(1, "extent output");
    fprintf(stderr, "files=%" PRIu64 " hardlinks=%" PRIu64 " skipped=%" PRIu64
            " extents=%" PRIu64 " bytes=%" PRIu64 " hole_bytes=%" PRIu64
            " unmapped_extents=%" PRIu64 " unmapped_bytes=%" PRIu64 " last_errno=%d\n",
            totals.files, totals.links, totals.skipped, totals.extents, totals.bytes, totals.holes,
            totals.unmapped, totals.missing, totals.last_error);
    return 0;
}
