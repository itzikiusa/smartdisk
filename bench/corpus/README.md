# Measuring storage with real files

This benchmark measures a fixed set of local files on a new SmartDisk volume. Use an idle build output tree as the source. The first set estimates the cost of those bytes on their own. Later sets contain identical bytes and show how much repeated content the engine can share. Real worktrees diverge, so their savings can be lower. For compiler and linker timings use the [build benchmark](../builds/README.md).

From the repository root on macOS 26 or newer, with the release helper built, set `TARGET` to an existing source directory. Choose an existing local scratch parent outside the source tree. Keep the JSON output outside the source as well.

```sh
python3 -B bench/corpus/run.py \
  --tool .build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume \
  --scratch "$TMPDIR" --source "$TARGET" \
  --profile builds --copies 3 --capacity 4 --limit-mib 512 --churn \
  > corpus-results.json
```

`--capacity` sets the logical size in GiB. Leave room for every copy plus APFS metadata. Reserve host space for one full native copy and for the store, including temporary writes during compaction. The benchmark removes the native copy before creating the store. Set `--codec` to `lz4`, `lzbitmap`, `lzfse` or `raw`, and `--block-kib` to 4, 8, 16, 32, 64 or 128 to override profile defaults. Use the same sample and options for comparisons across engines.

For a cross-engine readback pass `--reopen-with` pointing to the other variant's helper. After the first eject, the other engine must verify the original store, mount it with exactly the original settings, and recheck every file. Supply `--reserve-gib 25` for large trials. Before starting each set the harness checks for space for one uncompressed set plus that reserve. Metadata growth, compaction and other processes may consume additional space.

## What happens

1. Enumerate regular files on the source device in bytewise path order. Skip symbolic links, dataless entries, other devices, special files and repeated hard links. A file exceeding the remaining per-set budget is skipped whole. Later small files can still fit. Without `--limit-mib` the entire eligible tree is used.
2. Stream one native copy into a private directory. Hash the source with SHA-256, reopen the copy and compare its bytes directly with the source. Recheck source identity and modification times while reading.
3. Create and mount a fresh store. Stream the same files into numbered sets, checking each source digest. Writes copy bytes without cloning, hard links or metadata preservation. A sparse file's holes become explicit zero bytes.
4. After each set, checkpoint the mounted volume, measure the full backing files and hash the set again. Eject, verify the store offline, remount and rehash every file.
5. With `--churn` and at least two sets, atomically replace every twentieth nonempty file in the last set, starting with the first. Each replacement flips one bit in its middle byte. Checkpoint and verify all sets, remove the first set, checkpoint and verify the survivors. Eject, measure, compact, verify, remount and rehash the survivors.
6. Eject and verify once more. The harness removes its private directory only after checking the original directory identity, mount table and attached images. Failure retains the private directory and prints its path on stderr. It can contain copies of sensitive data. Check for a live mount and eject the store before examining or removing a retained run.

## Reading the JSON

Use only runs with `verified: true` and exit status zero. JSON omits source paths, contents, file names and file digests. Stderr contains local diagnostics including the private scratch path.

- `source` reports the selected files, logical sizes, allocation from `st_blocks × 512`, and skip counts. `original_allocation.apfs_unique_bytes` subtracts the extra data forks of full APFS clones. This is the baseline for a single existing build tree. Partially shared extents and snapshots still affect free space.
- `native.byte_comparison.allocated_bytes` is the measured allocation for the streamed native copy, excluding directory metadata. The projected native allocation for multiple sets is that number times the live copy count.
- `copies[].checkpoint.physical_bytes`, `first_eject.physical_bytes`, `churn.after_compact.physical_bytes` and `final.physical_bytes` include the whole backing database and allocated side files. Each ratio uses the full backing size including creation overhead. `logical_per_physical_byte` uses logical file bytes. `projected_native_per_physical_byte` uses projected native allocation. `used_bytes` is the inner APFS usage while mounted.
- `stream` includes reads, hashing, buffered writes and file close. `stream_vs_native_percent` is the signed elapsed-time change, with positive values indicating a slowdown. The native reference runs first, so later reads can benefit from the host cache. It has no durability barrier. The separate `stream_and_checkpoint_mib_per_s` includes the candidate checkpoint.
- `through_remount` and `through_final_verify` divide the original copied payload by elapsed time since store creation began. They include readback and lifecycle costs. The latter includes optional churn. `total_seconds` additionally includes source selection, the native reference and cleanup.
- Where available, `config.engine` and `config.engine_build` identify the engine. `metrics` contains cumulative helper process counters for that mount. A remount starts a new process.

Run the small unit suite without mounting a volume.

```sh
python3 -B -m unittest discover -s bench/corpus -v
```
