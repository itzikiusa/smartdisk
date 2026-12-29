#ifndef SMARTDISK_FAULTS_H
#define SMARTDISK_FAULTS_H

#include "ImageStore.h"
#include <errno.h>
#include <inttypes.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

enum {
    block_sizes = 6, base_policies = 4, max_policies = 6,
    max_geometries = 2 * max_policies * block_sizes,
    slots = 13, max_threads = 4
};
typedef struct {
    uint64_t seed;
    unsigned steps, threads, crashes;
} Options;

typedef struct {
    uint64_t reads, writes, invalid, compared, reopens, lane_writes;
    unsigned partial, before, after, race_pre, race_post, race_ack;
} Stats;

extern Options options;
extern Stats totals;
extern unsigned geometry_id, geometries;
extern _Thread_local const char *phase;
extern _Thread_local unsigned lane_id, step;

_Noreturn void failure(const char *file, int line, const char *expression, int error);
#define REQUIRE(expr) do { if (!(expr)) failure(__FILE__, __LINE__, #expr, 0); } while (0)
#define OK(expr) do { int rc_ = (expr); if (rc_) failure(__FILE__, __LINE__, #expr, rc_); } while (0)
#define SYS(expr) do { if (!(expr)) failure(__FILE__, __LINE__, #expr, errno); } while (0)

SDImageConfig geometry(unsigned id);
uint64_t draw(uint64_t *state);
void noise(uint64_t *state, uint8_t *dst, size_t length);
void *allocate(size_t n);
void remove_fixture(void);
void check_config(SDImageConfig expected);
void exercise_operations(void);
void exercise_crash(const char *executable, unsigned trial);
_Noreturn void crash_writer(void);
#endif
