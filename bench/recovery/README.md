# Block store recovery probe

Run from the SmartDisk repository on an Apple Silicon Mac. Use a local APFS temporary directory.

```sh
./scripts/build-blood.sh --test
./bench/recovery/run.sh
./bench/recovery/run.sh --benchmark > /tmp/smartdisk-direct.jsonl
```

The script links the actual image store and selected engine. Build with `scripts/build-rust.sh --test` and set `SMARTDISK_ENGINE=rust` for the Rust variant. It creates isolated fixtures under a new private temporary directory, runs the checks serially and cleans up. It has no mount, account or live-volume dependency. Test output goes to stderr. The optional benchmark emits one JSON object per sample on stdout.

## What is covered

- Raw, LZ4, LZFSE and LZBitmap run with direct blocks and with deduplication. macOS 27 adds LZMesh and LZRaven.
- On macOS 27 a separate build simulates the earlier codec set. It must refuse to create, describe or open either new format and leave the database and its pending WAL byte-identical after a writer is killed. The regular build then checks every recovered byte. This tests the compatibility branch on a newer Mac.
- A sparse 4 TiB image exercises ten independent windows, including the 2 and 4 GiB boundaries, 70 and 180 GB, and the last byte. Check neighboring holes, retry partial writes and reopen across twelve configurations. This tests large addresses with only a small number of populated blocks.
- A child writes and syncs a known pattern, verifies a second uncommitted edit, then terminates itself with SIGKILL. The parent reopens the store and compares every byte against the synced pattern. This tests process termination between sync points. It cannot establish behavior during power loss or hardware failure.
- A separate child checkpoints a known image, queues a replacement and sets its own soft file-size limit to 8 KiB while SQLite commits the write-ahead log. The commit must fail. The child restores its limit and checks that the writer still refuses new work. The parent reopens and verifies the last checkpoint without filling the host disk.
- Each configuration takes 92 deterministic unaligned edits across four reopenings. Checks include holes, duplicated objects, final-reference deletion, bounds, an invalid configuration and protection against replacing an existing store.
- Temporary SQL triggers abort the second block of a request and roll back an entire batch. Recovery must be atomic, unreachable shared objects must disappear, and a lost batch must prevent subsequent acknowledgments until reopen.
- A direct SQL rollback outside the normal request handler tests reads, subsequent writes and sync as separate first operations after losing a pending write. Each path must report the loss until reopen.
- Moving a valid mapping to another unoccupied, in-range slot must fail verification and reading. Changing a single volume setting to another valid value must make configuration inspection and opening fail.
- A modified payload with its original checksum must be rejected. A full overwrite of that data must either repair the record or fail the operation.
- Deleting an allocated mapping or corrupting its digest or seal while the writer is open must fail reads, partial edits, full replacements, verification and reopening. Duplicated and direct records are both covered.
- An uncoordinated second writer with a stale allocation map cannot publish its own manifest over newer work.
- Raising the required reserve above available space must reject writes before opening a transaction. The old bytes remain readable. Lowering the reserve permits a subsequent write.
- A transaction aborts at every slot of a 13-block unaligned request with a previously acknowledged dirty write. All nine compressed build configurations at 32, 64 and 128 KiB must keep those earlier bytes, restore every affected allocation bit, survive reopen and accept a later complete replacement.
- A 512 MiB sparse seed is imported and reopened. The test checks the beginning, an interior hole and the end. Only two blocks are expected in the index.

## Interpreting the direct benchmark

Each of three rounds uses a 32 MiB synthetic stream. Half of each unique 16 KiB block contains generated high-entropy bytes, half contains repetitive records, and every fourth block duplicates its predecessor. The sample intentionally exposes the effect of sharing. It does not estimate an actual user workload.

The native control writes one ordinary file with full syncs. The raw image control uses the SmartDisk store with compression disabled. Other cases run the indicated codec with the same workload. Each sample uses 128 KiB sequential requests, eight 4 MiB sync boundaries and 1,024 warm 4 KiB reads at scattered offsets. The probe verifies all read bytes. It excludes fixture construction, process startup and comparison from timed I/O.

Compare total write cost by adding `write_ms`, `sync_ms` and `checkpoint_ms` within each round, then taking the median. `payload_bytes` excludes metadata. Disk usage counts allocated sectors on the backing file and its WAL and SHM sidecars at three points, immediately after writing, after checkpoint and after close. Other filesystem costs such as APFS snapshots may vary.

The final phase zeroes the first half of the image and measures offline compaction, then verifies all contents again. Zero writes explicitly release logical records. Deleting a file from a mounted volume may leave its previous data in APFS free space. A backing-store compaction cannot infer those unused blocks.

Use the [build](../builds/) and [development and database](../data/) benchmarks to evaluate day-to-day performance through the mounted filesystem.
