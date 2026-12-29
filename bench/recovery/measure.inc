// Single-threaded synthetic direct-image measurements, intentionally excluding
// the operating system mount path. Times include the backing transaction costs.
enum { MIB = 1024 * 1024, VOLUME = 32 * MIB, BATCH = 4 * MIB, REQUEST = 128 * 1024 };

static uint64_t allocated(const char *path) {
    struct stat st;
    if (stat(path, &st) != 0) {
        CHECK(errno == ENOENT);
        return 0;
    }
    return (uint64_t)st.st_blocks * 512;
}

static uint64_t footprint(const char *path) {
    char wal[100], shm[100];
    snprintf(wal, sizeof(wal), "%s-wal", path);
    snprintf(shm, sizeof(shm), "%s-shm", path);
    return allocated(path) + allocated(wal) + allocated(shm);
}

static double now_ms(void) {
    struct timespec t;
    OK(clock_gettime(CLOCK_MONOTONIC, &t));
    return t.tv_sec * 1000.0 + t.tv_nsec / 1e6;
}

static void make_data(uint8_t *data) {
    for (unsigned offset = 0; offset < VOLUME; offset += BLOCK) {
        uint8_t *p = data + offset;
        if (offset % (4 * BLOCK) == 3 * BLOCK) {
            memcpy(p, p - BLOCK, BLOCK);
        } else {
            // Half of each unique block is high entropy. The other half is
            // repetitive tabular data. Every fourth block repeats its neighbor.
            set_pattern(p, BLOCK / 2, 77 + offset);
            for (size_t at = BLOCK / 2; at < BLOCK; at += 128) {
                memset(p + at, ' ', 128);
                snprintf((char *)p + at, 128,
                         "event=build,target=library,revision=%u,part=%zu,result=success",
                         offset / BLOCK, at / 128);
            }
        }
    }
}

static void measure(const uint8_t *data, const char *name, unsigned policy, bool shared, unsigned round) {
    test_name = name;
    bool native = !strcmp(name, "native");
    char path[64];
    snprintf(path, sizeof(path), "timing-%u-%s", round, name);
    SDImageStore *s = NULL;
    SDImageConfig cfg = {VOLUME, BLOCK, policy, shared ? 1u : 0u, shared ? 2u : 1u};
    int fd = -1;
    if (native) {
        fd = open(path, O_RDWR | O_CREAT | O_EXCL, 0600);
        CHECK(fd >= 0);
    } else {
        OK(sdi_create(path, cfg, &s));
    }
    double write_ms = 0, sync_ms = 0;
    for (size_t offset = 0; offset < VOLUME; offset += BATCH) {
        double start = now_ms();
        for (size_t pos = offset; pos < offset + BATCH; pos += REQUEST) {
            if (native) CHECK(pwrite(fd, data + pos, REQUEST, (off_t)pos) == REQUEST);
            else OK(sdi_write(s, pos, data + pos, REQUEST));
        }
        double wrote = now_ms();
        if (native) CHECK(fcntl(fd, F_FULLFSYNC) == 0);
        else OK(sdi_sync(s));
        write_ms += wrote - start;
        sync_ms += now_ms() - wrote;
    }
    uint64_t journaled = footprint(path);
    double start = now_ms();
    if (!native) OK(sdi_checkpoint(s));
    double checkpoint_ms = now_ms() - start;
    uint64_t checkpointed = footprint(path);
    double seq_ms = 0, random_ms = 0;
    for (size_t pos = 0; pos < VOLUME; pos += REQUEST) {
        start = now_ms();
        if (native) CHECK(pread(fd, buffer, REQUEST, (off_t)pos) == REQUEST);
        else OK(sdi_read(s, pos, buffer, REQUEST));
        seq_ms += now_ms() - start;
        CHECK(!memcmp(buffer, data + pos, REQUEST));
    }
    for (size_t i = 0; i < 1024; i++) {
        size_t pos = ((i * 2909u) % (VOLUME / 4096)) * 4096;
        start = now_ms();
        if (native) CHECK(pread(fd, buffer, 4096, (off_t)pos) == 4096);
        else OK(sdi_read(s, pos, buffer, 4096));
        random_ms += now_ms() - start;
        CHECK(!memcmp(buffer, data + pos, 4096));
    }
    if (native) OK(close(fd));
    else {
        OK(sdi_verify(s));
        OK(sdi_close(s));
    }
    uint64_t closed = footprint(path);
    int64_t payload = native ? VOLUME : scalar(path, shared ?
        "SELECT sum(length(payload)) FROM objects" : "SELECT sum(length(payload)) FROM blocks");
    printf("{\"case\":\"%s\",\"round\":%u,\"logical_bytes\":%d,\"payload_bytes\":%" PRId64
           ",\"with_journal_bytes\":%" PRIu64 ",\"checkpoint_bytes\":%" PRIu64
           ",\"closed_bytes\":%" PRIu64 ",\"write_ms\":%.3f,\"sync_ms\":%.3f,"
           "\"checkpoint_ms\":%.3f,\"sequential_ms\":%.3f,\"random_4k_1024_ms\":%.3f",
           name, round, VOLUME, payload, journaled, checkpointed, closed,
           write_ms, sync_ms, checkpoint_ms, seq_ms, random_ms);
    if (!native) {
        OK(sdi_open(path, &s));
        start = now_ms();
        for (size_t pos = 0; pos < VOLUME / 2; pos += REQUEST) OK(sdi_write(s, pos, zeros, REQUEST));
        OK(sdi_checkpoint(s));
        OK(sdi_close(s));
        double zero_ms = now_ms() - start;
        uint64_t after_zero = footprint(path);
        OK(sdi_open(path, &s));
        start = now_ms();
        OK(sdi_compact(s));
        double compact_ms = now_ms() - start;
        OK(sdi_close(s));
        uint64_t after_compact = footprint(path);
        OK(sdi_open(path, &s));
        OK(sdi_verify(s));
        for (size_t pos = 0; pos < VOLUME; pos += REQUEST) {
            OK(sdi_read(s, pos, buffer, REQUEST));
            CHECK(!memcmp(buffer, pos < VOLUME / 2 ? zeros : data + pos, REQUEST));
        }
        OK(sdi_close(s));
        printf(",\"zero_half_ms\":%.3f,\"after_zero_bytes\":%" PRIu64
               ",\"compact_ms\":%.3f,\"after_compact_bytes\":%" PRIu64,
               zero_ms, after_zero, compact_ms, after_compact);
    }
    puts("}");
    fflush(stdout);
    OK(unlink(path));
}

static void benchmark(void) {
    uint8_t *data = malloc(VOLUME);
    CHECK(data != NULL);
    make_data(data);
    const char *names[] = {"native", "raw", "lz4", "lz4_shared", "lzfse", "lzbitmap"};
    unsigned policies[] = {0, 0, 1, 1, 2, 3};
    size_t count = sizeof(names) / sizeof(names[0]);
    for (unsigned round = 0; round < 3; round++) {
        for (size_t i = 0; i < count; i++) {
            size_t idx = (i + round * 2) % count;
            measure(data, names[idx], policies[idx], !strcmp(names[idx], "lz4_shared"), round);
        }
    }
    free(data);
}
