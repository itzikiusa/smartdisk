# Retaining several independent Otto builds

Use this test to measure how much additional host storage a second, third or later checkout consumes. Each checkout is an independent extraction of one trusted Git archive, with a different change to the executable. Cargo compiles each checkout from empty output directories. The test never adds Git worktrees, copies compiled outputs into another checkout or touches existing project targets.

## Run

Use a macOS APFS scratch directory outside the source repository, the original registry and any ancestor Cargo configuration. Choose an installed toolchain's Cargo executable with `rustc` beside it, an offline registry containing all locked dependencies, and a trusted Otto revision. Build scripts and the resulting executable run locally.

```sh
REV=$(git -C "$PROJECT" rev-parse HEAD)
python3 -B bench/real/worktrees.py --repo "$PROJECT" --revision "$REV" \
  --registry "$HOME/.cargo/registry" --cargo "$CARGO_BIN" --scratch "$TMPDIR" \
  --trees 3 --jobs 4 > native.json

python3 -B bench/real/worktrees.py --repo "$PROJECT" --revision "$REV" \
  --registry "$HOME/.cargo/registry" --cargo "$CARGO_BIN" --scratch "$TMPDIR" \
  --trees 3 --jobs 4 --tool "$HELPER" --capacity 256 \
  --codec lzbitmap --block-kib 64 --dedup on > mounted.json
```

Run the sides serially. Keep the revision, compiler, job count, checkout count and incremental mode identical. Use `--incremental` on both sides to enable Cargo incremental compilation. The default is off. Choose 1–16 checkouts and 1–4 jobs. The default is three checkouts and four jobs. Mounted trials create a new builds volume using the selected helper. Its default virtual capacity is 256 GiB.

- Native trials require at least 50 GiB free and budget 12 GiB per checkout plus a 32 GiB reserve. A 15-checkout native run requires 212 GiB initially.
- Mounted trials require at least 50 GiB free initially and 12 GiB per checkout plus 4 GiB in virtual capacity. Before every cold build the harness checks for 44 GiB free on the host and 12 GiB free inside the image. It checks the 32 GiB host reserve before every reuse check.
- These checks estimate space before commands. A large build can exceed the estimate. Successful trials remove only their private scratch after checking mount state and directory identities. Failures retain the private fixture and report its path on stderr. Check for live mounts before handling it. The fixture may contain code, logs and a cloned registry.

## Method

On Apple Silicon, the harness runs `codesign --verify --strict` before each pair of executable probes. This includes every old executable after remount and every reuse check. The check is outside the Cargo clock. A failure aborts the trial before executing that file.

The harness extracts one exact commit into separate native source directories. Each has a private home, temporary folder and Cargo home. All Cargo homes use one disposable APFS clone of the registry. The serial builds use `--locked --offline` and distinct target and intermediate paths on a single test filesystem. New tags are inserted only into the disposable copies.

For each checkout the harness builds and runs the tagged `ottod`, repeats the build unchanged, confirms Cargo reused every emitted artifact, then records a cumulative storage sample. All earlier outputs remain present. It hashes filenames, modes, regular file contents, symbolic link targets and hard link relationships across the output trees. The mounted trial ejects, performs offline verification and remounts. The native control repeats the readback on the same filesystem. The two manifests must match. Every existing executable must return its own tag before any further Cargo invocation. Every checkout must then pass another unchanged build. Mounted trials end with another checkpoint, eject and offline verification.

## Interpreting the record

- `samples` uses one-based `tree` numbers. `cold`, `warm` and `reopen-reuse` report Cargo elapsed and child CPU seconds. Source edits, executable checks, storage scans and volume operations occur outside those timers. Cold means the target and intermediate directories were empty. Registry and OS memory caches may already be warm.
- Each `built` sample counts all retained outputs through that checkout. Hard links count once across directories. `logical_bytes` sums file lengths and `stat_allocated_bytes` sums allocated file blocks. Native `host_bytes` uses `apfs_unique_bytes`, counting fully shared data forks once. Partial sharing can still reduce actual disk use. Mounted `host_bytes` uses complete backing allocation after checkpoint, including filesystem and store overhead. Source trees, Cargo homes, registry, temporary files and logs are excluded from both sides.
- Helper CPU, peak RSS and I/O counters are cumulative within a mount. The second mount starts its own counters. `verify` and `last_verify` report block sharing after eject. The difference between `unshared_bytes` and `stored_bytes` describes encoded payload bytes saved by exact block sharing. It excludes host metadata.
- During both full readbacks, `earlier_matches` counts nonempty regular files in each checkout with the same length and SHA-256 as a file from a previous checkout. It counts each inode once and excludes matches confined to a single checkout. The report shows cumulative counts. Matching logical bytes can include APFS clones and data the volume already compresses or shares. Never add them to the measured savings.
- The JSON contains the selected Git revision and validated compiler metadata. Source paths, logs, filenames and output digests stay private. Results apply to serial builds of this revision with small code changes. Independent branches, unrelated projects and simultaneous builds can differ substantially.

Run the isolated unit tests with `python3 -B -m unittest discover -s bench/real -p test_worktrees.py -v`. They simulate the compiler, archive tools and mount operations.
