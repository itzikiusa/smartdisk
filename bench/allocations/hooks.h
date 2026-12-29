#ifndef SMARTDISK_ALLOCATION_PROBE_H
#define SMARTDISK_ALLOCATION_PROBE_H

#include <stdint.h>
typedef struct {
    uint64_t mallocs, callocs, reallocs, aligned, frees, requested;
    uint64_t maps, unmaps, mapped;
} Counts;
void start_counting(void);
Counts stop_counting(void);
void calibrate(void);
#endif
