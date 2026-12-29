#ifndef SMARTDISK_LOCAL_TRANSPORT_H
#define SMARTDISK_LOCAL_TRANSPORT_H

#include <stdint.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct SDTransport SDTransport;

// Each callback completes the entire transfer or returns a positive errno.
// The server serializes callbacks. Keep the context alive until stop succeeds.
typedef int (*SDRead)(void *context, uint64_t offset, void *bytes, size_t length);
// A fresh large request may offer an independent read-only checksum task.
// The writer may skip it or run it once, finishing before returning.
typedef int (*SDWrite)(void *context, uint64_t offset, const void *bytes, size_t length,
                       void (*task)(void *), void *argument);
typedef int (*SDSync)(void *context);

// Returns NULL and sets errno on failure. A successful mount exposes exactly
// one fixed-length regular file, disk.raw. Never publish this server remotely.
SDTransport *sd_transport_start(uint64_t size, void *context,
                                SDRead read, SDWrite write, SDSync sync);
uint16_t sd_transport_port(const SDTransport *server);

// Atomic worker status. Does not query a path or require the mount to respond.
// As with any handle, callers must keep the transport alive through this call.
int sd_transport_healthy(const SDTransport *server);

// Call these in order from a single controlling thread. Create a new server
// for each mount so that mount tokens are never reused. A mount point must
// be an empty directory owned by the caller with no group or other access.
// Detach the disk image before unmount. A failed unmount leaves service live.
// Even when mount fails, invoke unmount to reconcile a possible live mount.
// stop returns EBUSY while ownership is unresolved and frees only on success.
int sd_transport_mount(SDTransport *server, const char *emptyDirectory);
int sd_transport_unmount(SDTransport *server);
int sd_transport_stop(SDTransport *server);

#ifdef __cplusplus
}
#endif
#endif
