#include "faults.h"
#include "SmartBlocksABI.h"
#include <limits.h>
#include <sys/stat.h>

Options options;
Stats totals;
unsigned geometry_id, geometries;
_Thread_local const char *phase = "setup";
_Thread_local unsigned lane_id, step;

_Noreturn void failure(const char *file, int line, const char *expression, int error) {
    fprintf(stderr, "FAIL %s:%d %s, %s, seed=%" PRIu64 " geometry=%u phase=%s lane=%u step=%u\n",
            file, line, expression, error ? strerror(error) : "assertion failed",
            options.seed, geometry_id, phase, lane_id, step);
    exit(1);
}

SDImageConfig geometry(unsigned id) {
    REQUIRE(id < geometries);
    // Keep the original 48 IDs and their random streams stable. Append
    // LZMesh and LZRaven in both layouts only on systems that support them.
    unsigned group = id / block_sizes;
    unsigned first = group < 2 * base_policies ? 0 : base_policies;
    unsigned count = first ? max_policies - base_policies : base_policies;
    group -= 2 * first;
    unsigned shared = group / count;
    uint32_t block = 4096u << (id % block_sizes);
    return (SDImageConfig){.capacity = slots * block, .block_size = block, .policy = first + group % count,
                           .shared = shared, .profile = shared ? 2 : 1 + 2 * (id % 2)};
}

// Closed SQLite handles can leave sidecars in the private fixture.
void remove_fixture(void) {
    SYS(unlink("image") == 0);
    SYS(unlink("image-wal") == 0 || errno == ENOENT);
    SYS(unlink("image-shm") == 0 || errno == ENOENT);
}

void check_config(SDImageConfig expected) {
    SDImageConfig got;
    OK(sdi_describe("image", &got));
    REQUIRE(got.capacity == expected.capacity && got.block_size == expected.block_size &&
            got.policy == expected.policy && got.shared == expected.shared && got.profile == expected.profile);
}

// SplitMix64 gives independent, reproducible streams even with seed zero.
uint64_t draw(uint64_t *state) {
    uint64_t n = (*state += UINT64_C(0x9e3779b97f4a7c15));
    n = (n ^ (n >> 30)) * UINT64_C(0xbf58476d1ce4e5b9);
    n = (n ^ (n >> 27)) * UINT64_C(0x94d049bb133111eb);
    return n ^ (n >> 31);
}

void noise(uint64_t *state, uint8_t *dst, size_t length) {
    while (length) {
        uint64_t word = draw(state);
        size_t n = length < sizeof word ? length : sizeof word;
        memcpy(dst, &word, n);
        dst += n;
        length -= n;
    }
}

void *allocate(size_t n) {
    void *p = calloc(1, n);
    SYS(p);
    return p;
}

static _Noreturn void usage(void) {
    fputs("Usage: bench/faults/run.sh [--smoke|--stress] [--seed N] [--steps N] "
          "[--threads 1..4] [--crashes N]\n", stderr);
    exit(2);
}

static uint64_t number(const char *text, uint64_t min, uint64_t max) {
    if (*text < '0' || *text > '9') usage();
    errno = 0;
    char *end;
    uint64_t n = strtoull(text, &end, 10);
    if (errno || *end || n < min || n > max) usage();
    return n;
}

int main(int argc, char **argv) {
    // The crash writer is a fresh executable. Establish the same matrix
    // before dispatching either process and fail if the host skips a codec.
    unsigned policies = base_policies;
    if (__builtin_available(macOS 27.0, *)) policies = max_policies;
    for (unsigned p = 0; p < max_policies; p++) REQUIRE(sd_policy_available(p) == (p < policies));
    geometries = 2 * policies * block_sizes;
    if (argc == 1 && !strcmp(argv[0], "smartdisk-private-crash-writer")) crash_writer();
    bool stress = argc > 1 && !strcmp(argv[1], "--stress");
    int start = stress || (argc > 1 && !strcmp(argv[1], "--smoke")) ? 2 : 1;
    options = (Options){.seed = 7291, .steps = stress ? 2048 : 48, .threads = stress ? 4 : 1,
                        .crashes = stress ? 4 * geometries : 4};
    for (int i = start; i < argc; i += 2) {
        if (i + 1 >= argc) usage();
        const char *arg = argv[i], *value = argv[i+1];
        if (!strcmp(arg, "--seed")) options.seed = number(value, 0, UINT64_MAX);
        else if (!strcmp(arg, "--steps")) options.steps = (unsigned)number(value, 1, 1000000);
        else if (!strcmp(arg, "--threads")) options.threads = (unsigned)number(value, 1, max_threads);
        else if (!strcmp(arg, "--crashes")) options.crashes = (unsigned)number(value, 0, 1000000);
        else usage();
    }

    char executable[PATH_MAX], work[] = "offline.XXXXXXXX";
    SYS(realpath(argv[0], executable));
    umask(077);
    SYS(mkdtemp(work));
    SYS(chdir(work) == 0);
    setvbuf(stdout, NULL, _IOLBF, 0);
    printf("{\"event\":\"start\",\"engine\":\"%s\",\"engine_build\":\"%s\","
           "\"policies\":%u,\"geometries\":%u,\"seed\":%" PRIu64 ",\"steps\":%u,\"threads\":%u,\"crashes\":%u}\n",
           sdi_engine(), sdi_revision(), policies, geometries, options.seed, options.steps, options.threads,
           options.crashes);
    bool covered[max_policies][2][block_sizes] = {0};
    for (geometry_id = 0; geometry_id < geometries; geometry_id++) {
        SDImageConfig c = geometry(geometry_id);
        REQUIRE(c.policy < policies && c.shared < 2);
        unsigned size = geometry_id % block_sizes;
        REQUIRE(c.block_size == (4096u << size) && !covered[c.policy][c.shared][size]);
        covered[c.policy][c.shared][size] = true;
        exercise_operations();
        printf("{\"event\":\"geometry_pass\",\"id\":%u,\"block\":%u,\"codec\":%u,\"shared\":%u}\n",
               geometry_id, c.block_size, c.policy, c.shared);
    }
    for (unsigned i = 0; i < options.crashes; i++) exercise_crash(executable, i);
    SYS(chdir("..") == 0);
    SYS(rmdir(work) == 0);
    printf("{\"event\":\"pass\",\"seed\":%" PRIu64 ",\"geometries\":%u,\"random_steps\":%u,"
           "\"reads\":%" PRIu64 ",\"writes\":%" PRIu64 ",\"invalid_calls\":%" PRIu64 ","
           "\"lane_writes\":%" PRIu64 ",\"reopens\":%" PRIu64 ",\"bytes_compared\":%" PRIu64 ","
           "\"crashes\":%u,\"partial\":%u,\"before\":%u,\"after\":%u,\"race_pre\":%u,"
           "\"race_post\":%u,\"race_ack\":%u}\n",
           options.seed, geometries, geometries * options.steps, totals.reads, totals.writes,
           totals.invalid, totals.lane_writes, totals.reopens, totals.compared, options.crashes,
           totals.partial, totals.before, totals.after, totals.race_pre, totals.race_post, totals.race_ack);
    return 0;
}
