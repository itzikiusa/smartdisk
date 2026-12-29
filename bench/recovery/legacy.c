// Compiled with only the pre-macOS 27 policy choices. The parent has stopped
// its own writer inside a private temporary directory, leaving a pending WAL.
#include "Internal.h"
#include <assert.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

enum { Maximum = 2 * 1024 * 1024 };
static unsigned char main_bytes[Maximum], wal_bytes[Maximum], observed[Maximum];

static size_t capture(const char *name, unsigned char *out) {
    int fd = open(name, O_NOFOLLOW | O_RDONLY);
    struct stat file;
    assert(fd >= 0 && fstat(fd, &file) == 0 && S_ISREG(file.st_mode));
    assert(file.st_size > 0 && file.st_size <= Maximum);
    size_t start = 0;
    while (start < (size_t)file.st_size) {
        ssize_t n = read(fd, out + start, (size_t)file.st_size - start);
        if (n < 0 && errno == EINTR) continue;
        assert(n > 0);
        start += (size_t)n;
    }
    assert(close(fd) == 0);
    return start;
}

int main(int argc, char **argv) {
    assert(argc == 2 && strlen(argv[1]) == strlen("recovery-0-4.sqlite"));
    const char *name = argv[1];
    assert(!strncmp(name, "recovery-", 9) && strchr("01", name[9]) && name[10] == '-' &&
           strchr("45", name[11]) && !strcmp(name + 12, ".sqlite"));
    char wal[32];
    snprintf(wal, sizeof wal, "%s-wal", name);
    size_t base = capture(name, main_bytes), committed = capture(wal, wal_bytes);
    SDImageStore *store = NULL;
    SDImageConfig config = { 8 * 16384, 16384, (unsigned)(name[11] - '0'), 1, 2 };
    assert(!sd_policy_available(config.policy));
    assert(sdi_create("unsupported.sqlite", config, &store) == ENOTSUP && !store);
    assert(access("unsupported.sqlite", F_OK) == -1 && errno == ENOENT);
    assert(sdi_describe(name, &config) == ENOTSUP);
    assert(capture(name, observed) == base && !memcmp(main_bytes, observed, base));
    assert(capture(wal, observed) == committed && !memcmp(wal_bytes, observed, committed));
    assert(sdi_open(name, &store) == ENOTSUP && !store);
    assert(capture(name, observed) == base && !memcmp(main_bytes, observed, base));
    assert(capture(wal, observed) == committed && !memcmp(wal_bytes, observed, committed));
    return 0;
}
