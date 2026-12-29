#include "faults.h"
#include <fcntl.h>
#include <signal.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>

enum Cut { partial, before, race, after };
typedef struct {
    uint64_t seed;
    unsigned id, trial;
    enum Cut cut;
} Plan;

static void transfer(int fd, void *buf, size_t n, bool writing) {
    uint8_t *p = buf;
    while (n) {
        ssize_t count = writing ? write(fd, p, n) : read(fd, p, n);
        if (count < 0 && errno == EINTR) continue;
        SYS(count >= 0);
        REQUIRE(count > 0);
        n -= (size_t)count;
        p += count;
    }
}

// A flat, fully flushed before/after pair is the authority, independent of
// the store, backing schema and codecs. The writer gets a read-only copy.
static uint8_t *oracle(size_t capacity) {
    uint8_t *states = allocate(2 * capacity);
    int fd = open("oracle", O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    SYS(fd >= 0);
    transfer(fd, states, 2 * capacity, false);
    SYS(close(fd) == 0);
    return states;
}

static void prepare(SDImageConfig c, uint64_t *state) {
    const size_t n = c.capacity, b = c.block_size;
    uint8_t *pre = allocate(2 * n), *post = pre + n;
    noise(state, pre, n);
    memset(pre + b, 0, b);
    memcpy(pre + 2*b, pre, b);
    memcpy(pre + 3*b, pre, b);
    memset(pre + 6*b, 0x71, 2*b);
    memcpy(post, pre, n);
    post[0] ^= 0xff;
    memcpy(post + b, pre, b);
    memset(post + 2*b, 0, b);
    noise(state, post + 3*b + 5, 3*b + 7);
    memset(post + 7*b, 0xab, 3*b);
    post[n-1] ^= 0xff;
    int fd = open("oracle", O_CREAT | O_EXCL | O_WRONLY | O_CLOEXEC, 0600);
    SYS(fd >= 0);
    transfer(fd, pre, 2*n, true);
    SYS(fcntl(fd, F_FULLFSYNC) == 0);
    SYS(close(fd) == 0);
    free(pre);
}

// The child cannot proceed from this point. If the parent goes away, EOF
// also releases the child without closing the DB or committing pending data.
static _Noreturn void paused(char marker) {
    transfer(STDOUT_FILENO, &marker, 1, true);
    char unused;
    while (read(STDIN_FILENO, &unused, 1) < 0 && errno == EINTR) {}
    _exit(3);
}

_Noreturn void crash_writer(void) {
    Plan plan;
    transfer(STDIN_FILENO, &plan, sizeof plan, false);
    phase = "crash_writer";
    options.seed = plan.seed;
    geometry_id = plan.id;
    step = plan.trial;
    SDImageConfig c = geometry(plan.id);
    uint8_t *pre = oracle(c.capacity), *post = pre + c.capacity;
    SDImageStore *store;
    OK(sdi_create("image", c, &store));
    OK(sdi_write(store, 0, pre, c.capacity));
    OK(sdi_sync(store));

    // Both writes fit in one transaction, below ImageStore's 8 MiB limit.
    const size_t split = c.block_size + 19;
    OK(sdi_write(store, 0, post, split));
    if (plan.cut == partial) paused('P');
    OK(sdi_write(store, split, post + split, c.capacity - split));
    if (plan.cut == before) paused('B');
    if (plan.cut == race) {
        char marker = 'R';
        transfer(STDOUT_FILENO, &marker, 1, true);
    }
    if (sdi_sync(store)) paused('E');
    paused('D');
}

static bool interrupt_writer(const char *executable, Plan plan, unsigned delay_us) {
    int control[2], events[2];
    SYS(pipe(control) == 0);
    SYS(pipe(events) == 0);
    REQUIRE(control[0] > STDERR_FILENO);
    pid_t pid = fork();
    SYS(pid >= 0);
    if (pid == 0) {
        // Only async-signal-safe operations before exec. No live SQLite
        // handle crosses fork, even after running the threaded test cases.
        if (dup2(control[0], STDIN_FILENO) < 0 || dup2(events[1], STDOUT_FILENO) < 0) _exit(4);
        close(control[0]);
        close(control[1]);
        close(events[0]);
        close(events[1]);
        execl(executable, "smartdisk-private-crash-writer", (char *)NULL);
        _exit(5);
    }
    SYS(close(control[0]) == 0);
    SYS(close(events[1]) == 0);
    transfer(control[1], &plan, sizeof plan, true);
    char marker;
    transfer(events[0], &marker, 1, false);
    REQUIRE(marker == "PBRD"[plan.cut]);
    if (delay_us) {
        struct timespec delay = {.tv_nsec = (long)delay_us * 1000L};
        while (nanosleep(&delay, &delay)) SYS(errno == EINTR);
    }

    // Only our freshly forked, unreaped child can be signalled here.
    SYS(kill(pid, SIGKILL) == 0);
    int status;
    pid_t waited;
    do { waited = waitpid(pid, &status, 0); } while (waited < 0 && errno == EINTR);
    SYS(waited == pid);
    REQUIRE(WIFSIGNALED(status) && WTERMSIG(status) == SIGKILL);
    SYS(close(control[1]) == 0);

    // A racing sync could have returned before SIGKILL. A queued success
    // acknowledgement requires the entire post-state to be recoverable.
    char extra;
    ssize_t count;
    do { count = read(events[0], &extra, 1); } while (count < 0 && errno == EINTR);
    REQUIRE(count == 0 || (count == 1 && plan.cut == race && extra == 'D'));
    SYS(close(events[0]) == 0);
    return count == 1 || marker == 'D';
}

void exercise_crash(const char *executable, unsigned trial) {
    phase = "crash";
    step = trial;
    // 17 is coprime to both 48 and 72. The cut rotates on each full sweep.
    geometry_id = (trial * 17u) % geometries;
    Plan plan = {options.seed, geometry_id, trial, (trial + trial / geometries) % 4};
    SDImageConfig c = geometry(geometry_id);
    uint64_t state = options.seed ^ ((uint64_t)trial << 32) ^ UINT64_C(0x3387b62a);
    char work[] = "crash.XXXXXXXX";
    SYS(mkdtemp(work));
    SYS(chdir(work) == 0);
    prepare(c, &state);
    unsigned delay = 0;
    if (plan.cut == race && (trial / 4) % 3 != 0) delay = 1 + draw(&state) % 1200;
    bool ack = interrupt_writer(executable, plan, delay);

    uint8_t *pre = oracle(c.capacity), *post = pre + c.capacity, *recovered = allocate(c.capacity);
    REQUIRE(memcmp(pre, post, c.capacity));
    SDImageStore *store;
    OK(sdi_open("image", &store));
    OK(sdi_verify(store));
    OK(sdi_read(store, 0, recovered, c.capacity));
    bool old = !memcmp(recovered, pre, c.capacity), fresh = !memcmp(recovered, post, c.capacity);
    REQUIRE(old || fresh);
    REQUIRE(!ack || fresh);
    switch (plan.cut) {
        case partial: REQUIRE(old); totals.partial++; break;
        case before: REQUIRE(old); totals.before++; break;
        case after: REQUIRE(ack && fresh); totals.after++; break;
        case race:
            if (old) totals.race_pre++;
            else totals.race_post++;
            if (ack) totals.race_ack++;
            break;
    }
    check_config(c);
    OK(sdi_close(store));
    // Require every (geometry, cut) pair exactly once per full matrix.
    static unsigned cuts[max_geometries];
    unsigned bit = 1u << plan.cut;
    REQUIRE(!(cuts[geometry_id] & bit));
    cuts[geometry_id] |= bit;
    if ((trial + 1) % (4 * geometries) == 0) {
        for (unsigned i = 0; i < geometries; i++) REQUIRE(cuts[i] == 0xf);
        memset(cuts, 0, sizeof cuts);
    }
    totals.reads++;
    totals.reopens++;
    totals.compared += c.capacity;
    printf("{\"event\":\"crash_pass\",\"trial\":%u,\"id\":%u,\"cut\":\"%s\","
           "\"delay_us\":%u,\"ack\":%s,\"state\":\"%s\"}\n", trial, geometry_id,
           (const char *[]){"partial","before","race","after"}[plan.cut],
           delay, ack ? "true" : "false", old ? "pre" : "post");
    free(pre);
    free(recovered);
    SYS(unlink("oracle") == 0);
    remove_fixture();
    SYS(chdir("..") == 0);
    SYS(rmdir(work) == 0);
}
