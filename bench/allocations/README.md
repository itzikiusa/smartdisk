# Where heap requests come from

Build both release libraries with `scripts/build-blood.sh` and `scripts/build-rust.sh` first. Run the probe on macOS.

```sh
python3 -B bench/allocations/run.py --operations 2048 > allocations.json
```

Each row comes from a new single-threaded C process linked to exactly one archive. Each case uses the same four static in-memory blocks, request stream and final byte oracle. The three phases measure one-time setup, the first operation and a loop following 16 warm-up operations. The read cases cover both raw blocks and independently encoded blocks with a checksum. Writes exercise the selected codec, including the decode-and-compare guard. A partial write crosses a block boundary. The final readback checks the entire logical image.

The `request` variant lets each engine obtain its own temporary buffers. The `reuse` variant lends it the same aligned C buffer arrangement used by an open volume. Per-operation counts equal the corresponding phase totals divided by `operations`. Include the `setup` row when comparing startup costs.

The probe defines local Mach-O symbols for malloc, calloc, realloc, posix_memalign, aligned_alloc, free, mmap and munmap. The wrappers forward to the system allocation zone or mapping functions. A calibration checks the counts, requested bytes, free calls and mapping sizes, followed by a one-allocation control in the actual reuse path. They exist only in the probe. No code is injected into apps. Counted requests include those from the static archive while the counters are active. The two-level namespace of Apple shared libraries excludes their internal allocations. Runtime pools can service many logical buffers from one allocation.

- `requested_bytes` includes every observed request, with the new size counted at realloc. Summing these amounts measures allocation traffic. It does not measure live RAM, allocator size classes or retained pool memory.
- `mapped_bytes` is a separate count of virtual mapping requests. The OS can reserve address space without backing every page.
- `peak_rss_bytes` is the process high-water mark from Darwin getrusage, including the C fixture and runtime. Use the uninstrumented engine and mounted benchmarks for timing and memory comparisons.
- A warmed result of zero means no observed calls to those allocator entry points for those operations. It makes no claim about Swift, SQLite, macOS, compression-library internals or either language in general.

Use `--smoke` for one LZ4 block size and 32 warmed operations. A full run covers every supported block size from 4 to 128 KiB and adds LZMesh and LZRaven on macOS 27 or later. Changing an engine runtime or toolchain warrants a fresh symbol check with `nm -u` and calibration.

For a separate view of whole-process memory, `smartdisk-volume status` and `checkpoint` query Darwin's `malloc_zone_statistics` across allocator zones in the mounted helper. The paired workload measurements record bytes and blocks in use and reserved allocator bytes at the final checkpoint. They include the Swift and C host, SQLite and engine allocations still live at that point. They cannot tell how often an allocator was called or attribute a live block to an individual library. The helper's peak resident memory is a separate process high-water mark.
