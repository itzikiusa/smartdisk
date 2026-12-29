#include "VolumeSupport.h"
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/mount.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

static const struct sockaddr_un address = {
    .sun_len = sizeof(struct sockaddr_un), .sun_family = AF_UNIX, .sun_path = ".service"
};

static int fail(int fd, int error) {
    if (fd >= 0) close(fd);
    errno = error;
    return -1;
}

// Keep signal handling async-signal-safe. Only the main loop can release an
// APFS volume and it follows exactly the same busy checks as explicit Eject.
static volatile sig_atomic_t stop_requested;
static void request_stop(int unused) { (void)unused; stop_requested = 1; }

int sd_prepare_shutdown(void) {
    struct sigaction action = { .sa_handler = request_stop };
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGTERM, &action, NULL) || sigaction(SIGINT, &action, NULL) ||
        sigaction(SIGQUIT, &action, NULL)) return errno;
    return 0;
}

static const char marker[] = ".needs-verification";
static const char marker_text[] = "SmartDisk/3 pending verification\n";

int sd_recovery_state(void) {
    int fd = open(marker, O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return errno == ENOENT ? 0 : -1;
    struct stat st;
    char buf[sizeof marker_text];
    if (fstat(fd, &st) || !S_ISREG(st.st_mode) || st.st_nlink != 1 ||
        st.st_uid != geteuid() || (st.st_mode & 077) ||
        read(fd, buf, sizeof buf) != sizeof(marker_text) - 1 ||
        memcmp(buf, marker_text, sizeof(marker_text) - 1)) return fail(fd, EINVAL);
    close(fd);
    return 1;
}

static int sync_directory(void) {
    int fd = open(".", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (fd < 0) return errno;
    int result = fsync(fd) ? errno : 0;
    close(fd);
    return result;
}

int sd_mark_active(void) {
    int fd = open(marker, O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW | O_WRONLY, 0600);
    if (fd < 0) return errno;
    ssize_t n = write(fd, marker_text, sizeof(marker_text) - 1);
    int error = n < 0 ? errno : (n == sizeof(marker_text) - 1 ? 0 : EIO);
    if (!error && fcntl(fd, F_FULLFSYNC) != 0) error = errno;
    if (close(fd) != 0 && !error) error = errno;
    if (error) {
        // Only this call created the file. No volume has been exposed yet.
        unlink(marker);
        return error;
    }
    return sync_directory();
}

int sd_mark_clean(void) {
    if (sd_recovery_state() != 1) return EINVAL;
    if (unlink(marker)) return errno;
    return sync_directory();
}

int sd_owner_lock(void) {
    int fd = open(".lock", O_CREAT | O_NOFOLLOW | O_CLOEXEC | O_RDWR | O_NONBLOCK, 0600);
    if (fd < 0) return -1;
    struct stat st;
    if (fstat(fd, &st)) return fail(fd, errno);
    if (!S_ISREG(st.st_mode) || st.st_uid != geteuid() || st.st_nlink != 1) return fail(fd, EACCES);
    if (flock(fd, LOCK_EX | LOCK_NB)) return fail(fd, errno == EWOULDBLOCK ? EBUSY : errno);
    return fd;
}

static int local_socket(void) {
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return -1;
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) < 0) return fail(fd, errno);
    return fd;
}

int sd_listener(void) {
    struct stat st;
    if (lstat(address.sun_path, &st) == 0) {
        if (!S_ISSOCK(st.st_mode) || st.st_uid != geteuid()) return fail(-1, EEXIST);
        if (unlink(address.sun_path)) return -1;
    } else if (errno != ENOENT) return -1;
    int fd = local_socket();
    if (fd < 0) return -1;
    if (bind(fd, (const struct sockaddr *)&address, sizeof address) || listen(fd, 8))
        return fail(fd, errno);
    return fd;
}

static int check_peer(int fd) {
    uid_t uid;
    gid_t gid;
    if (getpeereid(fd, &uid, &gid)) return errno;
    return uid == geteuid() ? 0 : EACCES;
}

int sd_accept_command(int listener, char *request) {
    struct pollfd event = { .fd = listener, .events = POLLIN };
    while (!stop_requested) {
        int rc = poll(&event, 1, 1000);
        if (rc > 0) break;
        if (rc < 0 && errno != EINTR) return -1;
    }
    if (stop_requested) {
        stop_requested = 0;
        *request = 3;
        return -2;
    }
    int fd = accept(listener, NULL, NULL);
    if (fd < 0) return -1;
    int err = check_peer(fd);
    if (err) return fail(fd, err);
    struct timeval tv = { .tv_sec = 5 };
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) < 0 ||
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv) ||
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof tv)) return fail(fd, errno);
    ssize_t result;
    do result = read(fd, request, 1); while (result < 0 && errno == EINTR);
    if (result != 1) return fail(fd, result == 0 ? EPIPE : errno);
    return fd;
}

int sd_control_call(char request) {
    int fd = local_socket();
    if (fd < 0) return -1;
    if (connect(fd, (const struct sockaddr *)&address, sizeof address)) return fail(fd, errno);
    int err = check_peer(fd);
    if (err) return fail(fd, err);
    struct timeval tv = { .tv_sec = request == 1 ? 10 : 180 };
    if (setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv) ||
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof tv)) return fail(fd, errno);
    if (write(fd, &request, 1) != 1) return fail(fd, errno);
    return fd;
}

void sd_finish_listening(int listener) {
    close(listener);
    unlink(address.sun_path);
}

// The parent only waits for an explicit startup reply on a pipe. No inherited
// terminal, output capture or shell job lifetime controls the mounted volume.
int sd_launch(const char *executable, const char *path) {
    int fds[2];
    if (pipe(fds)) return -1;
    posix_spawnattr_t attr;
    posix_spawn_file_actions_t io;
    int err = posix_spawnattr_init(&attr);
    if (!err) {
        err = posix_spawn_file_actions_init(&io);
        if (!err) {
            err = posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETSID | POSIX_SPAWN_CLOEXEC_DEFAULT);
            if (!err) err = posix_spawn_file_actions_adddup2(&io, fds[1], STDOUT_FILENO);
            if (!err) err = posix_spawn_file_actions_addopen(&io, STDIN_FILENO, "/dev/null", O_RDONLY, 0);
            if (!err) err = posix_spawn_file_actions_addopen(&io, STDERR_FILENO, "/dev/null", O_WRONLY, 0);
            char *args[] = {(char *)executable, "serve", (char *)path, NULL};
            char *env[] = {"PATH=/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL=C", NULL};
            pid_t child;
            if (!err) err = posix_spawn(&child, executable, &io, &attr, args, env);
            posix_spawn_file_actions_destroy(&io);
        }
        posix_spawnattr_destroy(&attr);
    }
    close(fds[1]);
    return err ? fail(fds[0], err) : fds[0];
}

// Use the cached mount table to avoid touching a stale network mount.
int sd_mount_kind(const char *path) {
    struct statfs *mounts = NULL;
    int n = getmntinfo(&mounts, MNT_NOWAIT);
    if (!n) return -1;
    for (int i = 0; i < n; i++) {
        if (strcmp(mounts[i].f_mntonname, path)) continue;
        if (!strcmp(mounts[i].f_fstypename, "nfs")) return 1;
        if (!strcmp(mounts[i].f_fstypename, "apfs")) return 2;
        return 3;
    }
    return 0;
}

int sd_flush_volume(const char *path) {
    return sync_volume_np(path, SYNC_VOLUME_WAIT | SYNC_VOLUME_FULLSYNC) == 0 ? 0 : errno;
}

int sd_exclusive_rename(const char *from, const char *to) {
    return renamex_np(from, to, RENAME_EXCL) == 0 ? 0 : errno;
}
