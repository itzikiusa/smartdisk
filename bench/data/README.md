# Development, log and SQLite probes

Use Python 3.9 or newer on a Mac. The benchmark creates deterministic synthetic files only in new, private temporary directories under the two roots. It does not inspect existing files or create a mount. The separate lifecycle test creates its own volumes.

## Quick control and tests

```sh
python3 -B bench/data/test_benchmark.py -v
python3 -B bench/data/benchmark.py --baseline "$TMPDIR" --candidate "$TMPDIR" --quick --rounds 1
```

This deliberately compares the native filesystem against itself. It checks that the harness works. Cache and scheduler effects can easily move short measurements by more than 5%.

## Mounted comparison

From the repo root, set `STORE` to the absolute path of a new, mounted SmartDisk store. Choose a development store for `development` and a databases store for each of `logs`, `wal` and `delete`. Keep the store idle apart from the benchmark. Select the matching app build in `TOOL`.

```sh
TOOL="$PWD/.build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume"
python3 -B bench/data/benchmark.py \
  --baseline "$TMPDIR" --candidate "$STORE/Volume" --require-distinct-device \
  --workloads logs --rounds 6 --fresh-image \
  --usage-command "\"$TOOL\" checkpoint \"$STORE\"" \
  --output data-results.json
```

The optional counter runs without a shell on the candidate side, before each sample when its temporary folder is empty and again after file verification, before cleanup. It must print a byte count as a JSON integer or as an object with an integer `physical_bytes` property. If given, `{path}` in a command argument stands for the sample folder. The counter runs outside timed phases. The output file must be new. Omit `--output` for JSON on standard output.

The default runs five paired rounds. Every other round starts with the candidate. `--quick` reduces fixture sizes, and `--seed` controls the synthetic data. All work runs sequentially apart from a separate SQLite client used to test process locking while the first writer holds its transaction.

| Workload | Default fixture and checks |
| --- | --- |
| `development` | 1,024 generated Rust files in 64 folders. Buffered creation, directory and size queries, 2,048 random reads, atomic saves and in-place edits with fsync, including an edit crossing 128 KiB. Verifies every final byte. |
| `logs` | 30,720 structured lines in five segments. Repeated append, flush, fsync and close, numbered rotation, tail reads and full per-segment verification. |
| `wal`, `delete` | Separate SQLite journal modes, 8,192 rows in 32 transactions, 1,024 updates and 1,024 indexed reads. Uses synchronous FULL, checks reader isolation and writer exclusion across processes, rollback, WAL checkpointing where applicable, close, reopen, integrity check and every final row. |

Read `workloads.<name>.samples` for raw pairs, order, timings, validation and sizes. Each `summary` compares medians and also reports the median of paired deltas. A positive percentage means slower. `total` adds measured phases only. Fixture generation, verification, worker startup for the lock check, backing counters and cleanup stay outside the timers. Reads follow writes, with normal system caching. No cache purge, simulated power loss or durability guarantee is implied.

`logical_bytes` sums visible file sizes after closing the workload. `file_blocks_bytes` sums allocated blocks reported to the client for these regular files. Shared APFS clones and filesystem metadata can affect actual device usage. `backend_delta_bytes` measures observed growth, including allocator and metadata effects. Reusing existing blocks can keep growth near zero even when many bytes are stored.

In schema 2, `--fresh-image` declares that the whole backing image is new, dedicated to one workload and measured by `--usage-command`. The script relies on the caller for these conditions. The `checkpoint` command flushes APFS and the backing store before measurement. Only the first pair contributes to `summary.fresh_image`. Both ratios use the full post-workload backing allocation, including initial storage overhead. The numerator is the candidate's logical file size or the native files' allocated bytes. A zero denominator or incomplete run suppresses ratios. Later rounds contribute timing and size statistics only.

For a timing-only run with multiple workloads, omit `--fresh-image` and specify `--workloads logs,wal,delete`. For new images on every round and both engines, use [the three-way comparison](../compare.py). A failed run exits 1 and preserves the error in JSON. A verified run confirms the correctness checks.

## Volume lifecycle integration

```sh
python3 -B bench/data/test_mounted.py --tool .build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume
```

This opt-in macOS test runs separately from benchmark unit tests. By default it creates a new 2 GiB logical volume for each extension. Use `--extensions development` for one volume, or `--root DIRECTORY` to choose an existing local parent. It checks invalid arguments, occupied directories, mount identity, busy operations, empty files, replacement, hard and symbolic links, executable scripts, writable memory mapping, SQLite integrity and exact content after a clean eject and remount.

The test checks the OS mount table, attached disk images and directory identity before removing its scratch directory. An error preserves the root and reports its path. If a store is still mounted, close open files and eject it with the helper before considering cleanup. Never recursively delete a directory containing an active volume.
