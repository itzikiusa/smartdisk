// Linked ONLY into the standalone, single-threaded engine probe. Count imports
// resolved by the executable and its static archive. Calls from shared system
// libraries stay in their own two-level namespaces. No injection into any app.
#include "hooks.h"
#include <assert.h>
#include <dlfcn.h>
#include <errno.h>
#include <malloc/malloc.h>
#include <stddef.h>
#include <stdlib.h>
#include <sys/mman.h>

static Counts counts;
static volatile unsigned tracking;
static void *(*map_fn)(void *, size_t, int, int, int, off_t);
static int (*unmap_fn)(void *, size_t);

void start_counting(void) { counts = (Counts){0}; tracking = 1; }
Counts stop_counting(void) { tracking = 0; return counts; }

// Use explicit assembler names so compiler-provided typed allocation macros
// cannot redirect the wrappers themselves. Forward to the system malloc zone.
void *count_malloc(size_t) __asm__("_malloc");
void *count_malloc(size_t n) {
    if (tracking) { counts.mallocs++; counts.requested += n; }
    return malloc_zone_malloc(malloc_default_zone(), n);
}
void *count_calloc(size_t, size_t) __asm__("_calloc");
void *count_calloc(size_t objects, size_t n) {
    if (tracking) { counts.callocs++; counts.requested += objects * n; }
    return malloc_zone_calloc(malloc_default_zone(), objects, n);
}
void *count_realloc(void *, size_t) __asm__("_realloc");
void *count_realloc(void *p, size_t n) {
    if (tracking) { counts.reallocs++; counts.requested += n; }
    if (!p) return malloc_zone_malloc(malloc_default_zone(), n);
    return malloc_zone_realloc(malloc_zone_from_ptr(p), p, n);
}
void count_free(void *) __asm__("_free");
void count_free(void *p) {
    if (!p) return;
    if (tracking) counts.frees++;
    malloc_zone_free(malloc_zone_from_ptr(p), p);
}
int count_align(void **, size_t, size_t) __asm__("_posix_memalign");
int count_align(void **p, size_t alignment, size_t n) {
    if (tracking) { counts.aligned++; counts.requested += n; }
    if (alignment < sizeof(void *) || alignment & (alignment - 1)) return EINVAL;
    void *result = malloc_zone_memalign(malloc_default_zone(), alignment, n);
    if (result) *p = result;
    return result ? 0 : ENOMEM;
}
void *count_aligned_alloc(size_t, size_t) __asm__("_aligned_alloc");
void *count_aligned_alloc(size_t alignment, size_t n) {
    if (tracking) { counts.aligned++; counts.requested += n; }
    return malloc_zone_memalign(malloc_default_zone(), alignment, n);
}
void *count_map(void *, size_t, int, int, int, off_t) __asm__("_mmap");
void *count_map(void *p, size_t n, int protection, int flags, int fd, off_t offset) {
    if (!map_fn) map_fn = dlsym(RTLD_NEXT, "mmap");
    if (!map_fn) abort();
    if (tracking) { counts.maps++; counts.mapped += n; }
    return map_fn(p, n, protection, flags, fd, offset);
}
int count_unmap(void *, size_t) __asm__("_munmap");
int count_unmap(void *p, size_t n) {
    if (!unmap_fn) unmap_fn = dlsym(RTLD_NEXT, "munmap");
    if (!unmap_fn) abort();
    if (tracking) counts.unmaps++;
    return unmap_fn(p, n);
}

void calibrate(void) {
    // Resolve mapping symbols before collecting any statistics.
    map_fn = dlsym(RTLD_NEXT, "mmap");
    unmap_fn = dlsym(RTLD_NEXT, "munmap");
    assert(map_fn && unmap_fn);
    start_counting();
    void *a = count_malloc(53);
    a = count_realloc(a, 77);
    void *b = count_calloc(3, 100);
    void *c = NULL;
    assert(count_align(&c, 64, 256) == 0);
    assert(a && b && c);
    count_free(a);
    count_free(b);
    count_free(c);
    void *p = count_map(NULL, 16384, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    assert(p != MAP_FAILED && count_unmap(p, 16384) == 0);
    Counts v = stop_counting();
    assert(v.mallocs == 1 && v.reallocs == 1 && v.callocs == 1 && v.aligned == 1);
    assert(v.requested == 686 && v.frees == 3 && v.maps == 1 && v.unmaps == 1 && v.mapped == 16384);
}
