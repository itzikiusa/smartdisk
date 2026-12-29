#include "VolumeSupport.h"
#include <crt_externs.h>
#include <errno.h>
#include <spawn.h>
#include <sys/wait.h>

int sd_run_cargo(char **arguments) {
    pid_t pid;
    int error = posix_spawn(&pid, arguments[0], NULL, NULL, arguments, *_NSGetEnviron());
    if (error) {
        errno = error;
        return -1;
    }
    int status;
    pid_t result;
    do {
        result = waitpid(pid, &status, 0);
    } while (result < 0 && errno == EINTR);
    if (result < 0) return -1;
    if (WIFEXITED(status)) return WEXITSTATUS(status);
    if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
    errno = EIO;
    return -1;
}
