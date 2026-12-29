#include "TransportInternal.h"
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

static int validate_directory(const char *path, char *canonical) {
    if (!path || path[0] != '/') return EINVAL;
    struct stat metadata;
    if (lstat(path, &metadata) < 0) return errno;
    if (!S_ISDIR(metadata.st_mode)) return ENOTDIR;
    if (metadata.st_uid != geteuid() || (metadata.st_mode & 0777) != 0700) return EACCES;
    if (!realpath(path, canonical)) return errno;
    DIR *dir = opendir(canonical);
    if (!dir) return errno;
    errno = 0;
    struct dirent *item;
    while ((item = readdir(dir))) {
        if (strcmp(item->d_name, ".") && strcmp(item->d_name, "..")) break;
    }
    int err = item ? ENOTEMPTY : errno;
    closedir(dir);
    return err;
}

static int invoke(char *const args[]) {
    posix_spawnattr_t attributes;
    int err = posix_spawnattr_init(&attributes);
    if (err) return err;
    err = posix_spawnattr_setflags(&attributes, POSIX_SPAWN_CLOEXEC_DEFAULT);
    char *env[] = {"PATH=/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL=C", NULL};
    pid_t child = -1;
    if (!err) err = posix_spawn(&child, args[0], NULL, &attributes, args, env);
    posix_spawnattr_destroy(&attributes);
    if (err) return err;
    int status;
    while (waitpid(child, &status, 0) < 0) {
        if (errno != EINTR) return errno;
    }
    if (!WIFEXITED(status) || WEXITSTATUS(status) != 0) return EIO;
    return 0;
}

// A path-based statfs() would itself enter a potentially unresponsive NFS
// mount. Read a private copy of the cached kernel table instead. A matching
// directory alone never authorizes an unmount. If the export moved, the path
// was reused, or entries conflict, keep the server and let the owner retry.
static int locate(SDTransport *s, bool *present) {
    struct statfs *table = NULL;
    int count = getmntinfo_r_np(&table, MNT_NOWAIT);
    if (count <= 0 || !table) return errno ? errno : EIO;

    char source[sizeof s->export_path + 16];
    snprintf(source, sizeof source, "127.0.0.1:%s", s->export_path);
    const struct statfs *match = NULL;
    for (int i = 0; i < count; ++i) {
        const struct statfs *entry = table + i;
        bool same_directory = strcmp(entry->f_mntonname, s->directory) == 0;
        bool same_export = strcmp(entry->f_mntfromname, source) == 0;
        if (!same_directory && !same_export) continue;
        if (match || !same_directory || !same_export || strcmp(entry->f_fstypename, "nfs") ||
            (s->known_fsid && memcmp(&s->mount_id, &entry->f_fsid, sizeof s->mount_id))) {
            free(table);
            return EBUSY;
        }
        match = entry;
    }
    *present = match != NULL;
    if (match) {
        s->mount_id = match->f_fsid;
        s->known_fsid = true;
    }
    free(table);
    return 0;
}

int sd_transport_mount(SDTransport *s, const char *directory) {
    if (!s) return EINVAL;
    if (s->mounted) return EBUSY;
    if (s->attempted) return EALREADY;
    if (!sd_transport_healthy(s)) return EIO;
    int err = validate_directory(directory, s->directory);
    if (err) return err;
    char options[256], endpoint[sizeof s->export_path + 16];
    // One 512 KiB read ahead limits extra decoding on sparse APFS lookups.
    // Keep writes at 1 MiB to avoid fragmenting linker output. DiskImages
    // uses client-local locks.
    snprintf(options, sizeof options,
             "vers=3,tcp,inet,locallocks,noquota,nobrowse,nosuid,nodev,noexec,retrycnt=0,"
             "readahead=1,rsize=524288,wsize=%u,port=%u,mountport=%u", (unsigned)SD_PAYLOAD, s->port, s->port);
    snprintf(endpoint, sizeof endpoint, "127.0.0.1:%s", s->export_path);
    char *args[] = {"/sbin/mount_nfs", "-o", options, endpoint, s->directory, NULL};
    s->attempted = true;
    s->mounted = true; // conservative until we have positive evidence
    atomic_store(&s->accepting_mount, true);
    err = invoke(args);
    atomic_store(&s->accepting_mount, false);
    bool present = false;
    int lookup = locate(s, &present);
    if (lookup) return lookup;
    if (err || !present || !atomic_load(&s->issued_handle) || !sd_transport_healthy(s)) {
        // A failed helper may have mounted successfully before exiting.
        // Keep the issued handle valid for cleanup, without enabling data I/O.
        return err ? err : EIO;
    }
    atomic_store(&s->serving_image, true);
    return 0;
}

int sd_transport_unmount(SDTransport *s) {
    if (!s) return EINVAL;
    if (!s->mounted) return 0;
    bool present = false;
    int err = locate(s, &present);
    if (err) return err;
    if (present) {
        if (!sd_transport_healthy(s)) return EIO;
        int result = unmount(s->directory, 0) == 0 ? 0 : errno;
        err = locate(s, &present);
        if (err) return err;
        if (present) return result ? result : EBUSY;
    }
    atomic_store(&s->serving_image, false);
    atomic_store(&s->issued_handle, false);
    s->mounted = false;
    return 0;
}
