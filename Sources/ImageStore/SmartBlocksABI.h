#ifndef SMARTDISK_PORTABLE_ENGINE_ABI_H
#define SMARTDISK_PORTABLE_ENGINE_ABI_H

#include <stdint.h>
#include <stddef.h>

// Both engines take nonaliasing buffers borrowed for the duration of the call.
// A zero return indicates failure. Each volume fixes the block size and policy.
int32_t sd_image_read(uint64_t, uint64_t, uint64_t, uint64_t, uint8_t *, size_t, uint32_t);
int32_t sd_image_write(uint64_t, uint64_t, uint64_t, uint64_t, const uint8_t *, size_t, uint32_t);
int32_t sd_image_read_reuse(uint64_t, uint64_t, uint64_t, uint64_t, uint8_t *, size_t, uint32_t,
                            uint8_t *, size_t, uint8_t *, size_t, uint8_t *, size_t);
int32_t sd_image_write_reuse(uint64_t, uint64_t, uint64_t, uint64_t, const uint8_t *, size_t, uint32_t,
                            uint8_t *, size_t, uint8_t *, size_t, uint8_t *, size_t, uint8_t *, size_t);

// Fetch returns a byte count, zero for a hole or -1 on error. Store returns
// one for success and zero on error. A zero-length store discards a block.
int32_t sd_policy_available(uint32_t policy);
int32_t sd_fetch_block(uint64_t, uint64_t, uint8_t *, size_t);
int32_t sd_store_block(uint64_t, uint64_t, const uint8_t *, size_t);
// A newly encoded candidate failed verification. Only the original full
// block can be stored here. Never called for errors reading stored data.
int32_t sd_store_original(uint64_t, uint64_t, const uint8_t *, size_t);
#endif
