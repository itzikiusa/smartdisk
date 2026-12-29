# File lifecycle integrity on macOS

Run the control tests without mounting anything.

```sh
python3 -B bench/integrity/test_files.py -v
```

Run the differential test after building the macOS volume helper. Provide an existing local APFS parent. It may contain unrelated folders. The test makes a new private directory there and only operates on fixtures inside that directory.

The companion `large.py` accepts the same `--tool` and `--scratch` arguments. It checks windows of bytes around eight offsets in a 180 GB sparse file, before and after remounts, memory-mapped changes, truncation and regrowth. It also checks neighboring holes and EOF. The file has about 1 MiB of written data. This test exercises 64-bit addressing and does not measure a compression ratio.

```sh
python3 -B bench/integrity/files.py \
  --tool "$PWD/.build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume" --scratch "$TMPDIR" \
  --seed 1729 --operations 2048
```

The default runs 2,048 actions per profile, 6,144 in total. The three profiles run serially. Each uses a newly created 2 GiB logical store. A separate native APFS tree receives exactly the same seeded sequence. The harness regenerates the sequence for each profile so their results can be compared. Use `--profiles builds` to isolate one failure, or run with a different seed to vary the sequence. Every 26 consecutive actions starting at a shuffle boundary cover all 26 cases. Eight complete shuffles reach every configured block boundary, from 512 bytes through 256 KiB.

## What is checked

- The corpus includes empty files, 1-byte files, random bytes, repeated records, zero runs and files immediately below, at and above block boundaries. Paths include deep directories, long names, whitespace, quotes, combining marks, Hebrew, Chinese and emoji.
- Operations include buffered replacement, atomic rename over an open file, append, truncate, shrink and regrow, sparse holes, zero-length writes, overlapping positional writes, cross-boundary edits, random range reads and fsync.
- The sequence also creates independent duplicates, APFS clones modified after creation, hard links, relative and dangling symbolic links, open descriptors across unlink, directory moves, private and shared writable mappings, binary extended attributes, permission changes and explicit nanosecond timestamps.
- After every action, the native and mounted paths touched by that action are compared. Every 64 steps the test reads both complete trees and computes SHA-256 over their sorted manifests. Every regular file is read in full, including each hard link. The manifest includes relative names, node types, modes, file lengths, content hashes, extended attribute names and value hashes, symbolic link targets, link counts and hard-link membership. It compares explicit modification times on the clock fixture. Device IDs, raw inode numbers, access times and automatically assigned timestamps are excluded because they differ between filesystems and sequential operations.
- The harness checks refusal of duplicate mount, online verify, online compaction and eject with an open file. Three clean eject, offline verify and remount cycles repeat full comparisons immediately before and after each transition. The second cycle includes a checkpoint and offline compaction. A final clean eject and offline verify complete each profile. Set `--check-every N` or `--cycles N` to vary the cadence.

## Evidence and recovery

Standard output contains JSON with the seed, runtime versions, completed case counts, per-profile checkpoint hashes, comparison counts, busy rejections and remount counts. A failure returns a nonzero exit status with the current operation, its independent seed when available, the failing phase and the retained root path. The root is also announced on standard error before any mount. A line-buffered `operations.jsonl` in that root records each attempted action for diagnosis. To replay, use the same seed, operation count, check interval, cycle count, Python version and failing profile. Keeping the operation count unchanged preserves the remount schedule.

On success the harness verifies that mounts and attached disk images are gone before deleting only its own temporary root. On failure the harness leaves the generated root intact and never forces an unmount or signals a helper. Check the store's status and close any open files before a normal helper eject. Do not delete a root containing a mounted volume. The test covers clean lifecycle behavior. It does not simulate sudden power loss or establish a universal guarantee against data loss.
