#include "faults.h"
#include <pthread.h>

typedef struct {
    SDImageStore *store;
    uint8_t *model, *input, *output;
    size_t capacity, block;
    uint64_t state;
    Stats counts;
} Test;

static void check_bytes(Test *t, size_t at, size_t n) {
    memset(t->output, 0xcc, n + 2);
    OK(sdi_read(t->store, at, t->output + 1, n));
    REQUIRE(t->output[0] == 0xcc && t->output[n+1] == 0xcc);
    if (memcmp(t->model + at, t->output + 1, n)) {
        size_t i = 0;
        while (i < n && t->model[at+i] == t->output[1+i]) i++;
        fprintf(stderr, "first different byte at %zu, read [%zu,%zu)\n", at+i, at, at+n);
        REQUIRE(false);
    }
    t->counts.reads++;
    t->counts.compared += n;
}

// The reference is a flat array. Copy before entering the store so even an
// accidental mutation of the input cannot contaminate the expected result.
static void update(Test *t, size_t at, size_t n) {
    memcpy(t->model + at, t->input, n);
    OK(sdi_write(t->store, at, t->input, n));
    REQUIRE(!memcmp(t->model + at, t->input, n));
    t->counts.writes++;
    check_bytes(t, at, n);
}

static void reopen(Test *t) {
    check_bytes(t, 0, t->capacity);
    OK(sdi_close(t->store));
    check_config(geometry(geometry_id));
    OK(sdi_open("image", &t->store));
    OK(sdi_verify(t->store));
    check_bytes(t, 0, t->capacity);
    t->counts.reopens++;
}

static void invalid(Test *t, uint64_t at, size_t n, bool null) {
    uint8_t sentinel[16];
    memset(sentinel, 0x5a, sizeof sentinel);
    uint8_t *p = null ? NULL : sentinel;
    REQUIRE(sdi_read(t->store, at, p, n) == EINVAL);
    REQUIRE(sdi_write(t->store, at, p, n) == EINVAL);
    for (size_t i = 0; i < sizeof sentinel; i++) REQUIRE(sentinel[i] == 0x5a);
    t->counts.invalid += 2;
    check_bytes(t, 0, t->capacity);
}

static void boundaries(Test *t) {
    const size_t b = t->block, n = t->capacity;
    check_bytes(t, 0, n);
    OK(sdi_read(t->store, n, NULL, 0));
    OK(sdi_write(t->store, n, NULL, 0));
    invalid(t, n, 1, false);
    invalid(t, n - 1, 2, false);
    invalid(t, n + 1, 0, false);
    invalid(t, UINT64_MAX - 1, 3, false);
    invalid(t, 1, SIZE_MAX, false);
    invalid(t, 0, 1, true);

    // Three slots initially share the same content. Change one, discard
    // another, reopen, and finally discard the last reference to the original.
    memset(t->input, 0x66, b);
    for (unsigned i = 1; i <= 3; i++) update(t, i * b, b);
    t->input[0] = 0x42;
    update(t, 2*b + 11, 1);
    memset(t->input, 0, b);
    update(t, b, b);
    reopen(t);
    update(t, 3*b, b);
    update(t, 2*b, b);
    check_bytes(t, 0, n);
    OK(sdi_verify(t->store));
}

static void random_step(Test *t) {
    const size_t b = t->block, cap = t->capacity;
    size_t at = draw(&t->state) % cap, n = draw(&t->state) % (3*b + 1);
    if (n > cap - at) n = cap - at;
    switch (draw(&t->state) % 12) {
        case 0:
            invalid(t, cap - (draw(&t->state) % 8), 9 + draw(&t->state) % 8, false);
            return;
        case 1:
            invalid(t, UINT64_MAX - (draw(&t->state) % 8), 1 + draw(&t->state) % 16, false);
            return;
        case 2:
        case 3:
            check_bytes(t, at, n);
            return;
        case 4:
            at -= at % b;
            memcpy(t->input, t->model + (draw(&t->state) % slots) * b, b);
            update(t, at, b);
            return;
        case 5:
            at -= at % b;
            n = b;
            break;
        case 6:
            at = (1 + draw(&t->state) % (slots - 1)) * b - 1;
            n = 2;
            break;
        case 7:
            at = draw(&t->state) & 1 ? cap-1 : 0;
            n = 1;
            break;
        case 8:
            at = (draw(&t->state) % (slots - 1)) * b;
            memset(t->input, 0, 2*b);
            update(t, at, 2*b);
            return;
        default:
            break;
    }
    switch (draw(&t->state) % 4) {
        case 0: noise(&t->state, t->input, n); break;
        case 1: memset(t->input, 0, n); break;
        case 2: memset(t->input, (int)(draw(&t->state) & 255), n); break;
        default:
            noise(&t->state, t->input, n / 2);
            memset(t->input + n/2, 0x7e, n - n/2);
    }
    update(t, at, n);
}

typedef struct {
    pthread_mutex_t mutex;
    pthread_cond_t ready;
    unsigned waiting;
} Gate;

typedef struct {
    Test test;
    Gate *gate;
    unsigned id;
} Lane;

// Each writer owns disjoint bytes and its own reference slice. The odd
// block count places every interior lane boundary inside a physical block.
static void *writer(void *arg) {
    Lane *lane = arg;
    phase = "lane";
    lane_id = lane->id;
    Test *t = &lane->test;
    size_t begin = t->capacity * lane_id / options.threads;
    size_t end = t->capacity * (lane_id + 1) / options.threads;
    t->input = allocate(t->block);
    t->output = allocate(t->block + 2);
    Gate *gate = lane->gate;
    OK(pthread_mutex_lock(&gate->mutex));
    if (++gate->waiting == options.threads) OK(pthread_cond_broadcast(&gate->ready));
    while (gate->waiting < options.threads) OK(pthread_cond_wait(&gate->ready, &gate->mutex));
    OK(pthread_mutex_unlock(&gate->mutex));
    for (step = 0; step < 8 + options.steps / options.threads; step++) {
        size_t at = begin + draw(&t->state) % (end - begin);
        size_t n = 1 + draw(&t->state) % t->block;
        if (n > end - at) n = end - at;
        if (step % 4 < 2) {
            n = 1;
            at = ((step + lane_id) & 1) ? begin : end - 1;
        }
        noise(&t->state, t->input, n);
        update(t, at, n);
        if ((step + lane_id) % 61 == 0) OK(sdi_sync(t->store));
    }
    free(t->input);
    free(t->output);
    return NULL;
}

static void writers(Test *t) {
    Gate gate = {.mutex = PTHREAD_MUTEX_INITIALIZER, .ready = PTHREAD_COND_INITIALIZER};
    pthread_t threads[max_threads];
    Lane lanes[max_threads];
    for (unsigned i = 0; i < options.threads; i++) {
        lanes[i] = (Lane){.test = *t, .gate = &gate, .id = i};
        lanes[i].test.counts = (Stats){0};
        lanes[i].test.state = draw(&t->state);
        OK(pthread_create(&threads[i], NULL, writer, &lanes[i]));
    }
    for (unsigned i = 0; i < options.threads; i++) {
        OK(pthread_join(threads[i], NULL));
        Stats s = lanes[i].test.counts;
        t->counts.reads += s.reads;
        t->counts.writes += s.writes;
        t->counts.lane_writes += s.writes;
        t->counts.compared += s.compared;
    }
    OK(pthread_cond_destroy(&gate.ready));
    OK(pthread_mutex_destroy(&gate.mutex));
}

void exercise_operations(void) {
    phase = "boundaries";
    step = 0;
    SDImageConfig c = geometry(geometry_id);
    Test t = {.model = allocate(c.capacity), .input = allocate(c.capacity), .output = allocate(c.capacity + 2),
              .capacity = c.capacity, .block = c.block_size, .state = options.seed ^ ((uint64_t)geometry_id << 32)};
    OK(sdi_create("image", c, &t.store));
    boundaries(&t);
    phase = "random";
    for (step = 0; step < options.steps; step++) {
        random_step(&t);
        if (step % 23 == 0) check_bytes(&t, 0, c.capacity);
        if (step % 113 == 0) OK(sdi_sync(t.store));
        if (step % 251 == 250) reopen(&t);
    }
    OK(sdi_checkpoint(t.store));
    reopen(&t);
    phase = "writers";
    writers(&t);
    check_bytes(&t, 0, c.capacity);
    OK(sdi_compact(t.store));
    reopen(&t);
    OK(sdi_close(t.store));
    remove_fixture();
    totals.reads += t.counts.reads;
    totals.writes += t.counts.writes;
    totals.invalid += t.counts.invalid;
    totals.compared += t.counts.compared;
    totals.reopens += t.counts.reopens;
    totals.lane_writes += t.counts.lane_writes;
    free(t.model);
    free(t.input);
    free(t.output);
}
