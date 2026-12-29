# Compiler workload

The mounted command test also checks rule selection with two settings and three real volumes. It rejects ambiguity, offline destinations and native exclusions before launch. Ten builds use an explicit folder and ten use a folder override. All releases must still pass executable tag and cache location checks after remount.

Measure actual Rust and Go builds on an existing local baseline and a candidate mount. Use isolated writable directories with enough space for both checkouts. The harness leaves existing projects and system caches intact and never mounts a volume. Python 3.9+, an installed Rust toolchain with Cargo, and Go 1.20+ are sufficient for the small workload. Choose one language with `--language rust` or `--language go`.

```sh
python3 bench/builds/run.py --baseline "$TMPDIR" --candidate /Volumes/SmartDisk \
  --jobs 2 --rounds 4 --edits 5 --git-worktrees --require-distinct-device --output builds.json
```

Use `--quick` for a one-pair smoke test. Passing the same root twice is useful as an APFS control. It does not measure SmartDisk. Add `--require-distinct-device` when comparing with a mounted volume to reject a same-device control. Progress goes to stderr. JSON goes to stdout unless a new output file is requested.

- Each side gets a fresh, temporary pair of checkouts, isolated compiler state, scratch files and homes. The Go fixture tests an HTTP handler in memory and uses standard packages only. Small Rust builds one local library and a command. No external requests are needed.
- Use `--rust-profile medium` for a heavier Rust binary that uses serde, serde_json, clap, regex, syn and toml. The harness checksums and copies 28 locked crate archives and their sparse index entries from the existing local Cargo cache into a temporary registry under the baseline. Offline Cargo prepares those dependencies once outside timing. Both sides read the same registry. Use the small profile if the locked versions are unavailable. The original Cargo cache stays untouched.
- With `--git-worktrees`, a temporary bare repository hosts two linked worktrees on separate unborn branches. The inputs are staged so common files share Git objects. This option requires Git with `worktree add --orphan`. There are no commits. Each checkout has an independent build directory. Without the flag the checkouts are ordinary directories.
- Every round builds checkout A from an empty output cache, edits and relinks A repeatedly, checks unchanged builds, builds B for the first time, then returns to A. The script runs and verifies the executable after each build, including a unique source tag to catch stale outputs. Build and filesystem errors abort the run. Both sides are cleaned up on exit. A failed workload returns a nonzero status and an error in the JSON, omitting its summary. Keep unsuccessful reports local if error text includes machine paths.
- The order alternates between baseline first and candidate first by round. A cold build has empty compile outputs. OS file caches may still be warm. Report multiple pairs under comparable system load. These fixtures are small compared with a full production workspace.

## Choosing placement

Use `python3 -B bench/builds/commands.py --tool "$HELPER" --scratch "$TMPDIR"` for an end-to-end check of runner placement. It launches the actual volume helper with deliberately conflicting environment variables and checks both compilers, edited binaries, independent Rust output folders and a shared Go cache across remounts. The comparison harness below sets the equivalent environment directly to isolate compiler time.

Each round creates fresh output directories on both sides. The two checkouts within one side of a round use the following layouts.

| `--placement` | Sources, Git, temporary home and scratch | Rust | Go |
| --- | --- | --- | --- |
| `workspace` (default) | Measured root | Per-checkout `target` for all outputs | Separate caches and executables on the measured root |
| `outputs` | Native baseline | Per-checkout `target` for all outputs | Separate caches on the measured root, native executables |
| `runner` | Native baseline | Each checkout gets `cargo/<cwd hash>/target` and `cargo/<cwd hash>/intermediates` | Both checkouts share one `go-build` cache on the measured root, native executables |

Runner placement mirrors the build environment in `Sources/VolumeCLI/Run.swift` under a private scratch root. It uses the first 16 bytes of the SHA-256 digest of the absolute checkout path as lowercase hexadecimal. Each pair starts with a fresh Go cache isolated from other rounds. The second checkout can reuse the first checkout's compiled standard library. Both sides get the same policy. The harness traverses the measured root once per checkpoint, so a shared Go cache counts once.

The size counter, `{path}` substitution and optional volume sync always target the measured root. Native source saves still count toward edit latency. A candidate sync covers its output volume and makes no durability guarantee about separately stored native files. Compare the same placement across trials.

## Measuring backing storage

The optional `--usage-command` takes a command and arguments for a trusted local usage tool. The harness splits the string into arguments without running a shell. It substitutes `{path}` with the candidate temporary directory if present. With no placeholder the tool receives no extra arguments and should target a dedicated backend. The tool must emit an integer byte count or JSON such as `{"physical_bytes": 123456}`. It runs before writing and after each checkout, outside the build timers.

The storage values in the JSON have different meanings.

- `logical_bytes` sums unique regular file lengths. `stat_allocated_bytes` sums their 512-byte allocation counts. Hard links count once. On macOS, `apfs_unique_bytes` also counts a data fork shared by full clones once. Partial sharing and filesystem metadata can still affect actual disk consumption. Storage ratios use this adjusted estimate.
- `backend_delta_bytes` is the difference between the usage tool's reading after the workload and its initial reading. Use a consistent, quiescent backend including metadata. Concurrent activity, delayed writes, reuse of existing blocks or retained space after cleanup can distort that delta.
- `backend_end_bytes` records the complete usage reading, including any pre-existing allocation. In schema 2, ratios require `--fresh-image`, a usage command and a single language. This flag declares that the image was freshly created, is dedicated to this run and that the usage tool measures its entire backing allocation. The script cannot establish those conditions on its own.
- Only round one on such an image yields ratios in `summary.one_checkout.fresh_image` and `summary.two_checkouts.fresh_image`. Both divide by the absolute `backend_end_bytes` including initial metadata. The numerator is candidate logical file bytes for `logical_per_backend_byte` or baseline allocated file bytes for `apfs_allocated_per_backend_byte`. A zero end reading suppresses ratios. Later pairs reuse the backing image and contribute to timing and ordinary byte medians only. No ratio uses a delta.

For example, run the following on a dedicated newly mounted build volume. Repeat with a separate fresh image for Go, using `--language go` and another output file.

```sh
python3 bench/builds/run.py --baseline "$APFS" --candidate "$STORE/Volume" \
  --placement runner --language rust --rust-profile medium --git-worktrees \
  --jobs 2 --rounds 4 --edits 5 --require-distinct-device --fresh-image \
  --usage-command ".build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume checkpoint \"$STORE\"" --output rust.json
```

Preserve the full JSON. A true `verified` flag indicates that every executable check passed. The report records tool versions, fixture hashes, job count, worktree mode, round order, raw samples and medians. Each sample contains `build_ms` for the compiler command and `edit_and_build_ms` including the source update. Summaries use the latter and include both the change in medians and the median of paired percentage changes. The primary timer ends when the compiler returns, before binary verification. By default it measures developer wait time without a forced flush. `within_5_percent` compares medians for one phase. It does not establish a tail-latency guarantee or a whole-machine performance result.

## Optional macOS flush timing

Use `--sync-volume` to time a separate `sync_volume_np` call with `SYNC_VOLUME_WAIT | SYNC_VOLUME_FULLSYNC` immediately after every build on **both** sides. A directory argument targets the entire volume that contains it. Use dedicated, otherwise idle volumes to avoid measuring other apps’ pending writes. Fixture setup is flushed before the first build of each checkout. Preflushes and verification are outside the timers.

The original timings still end at compiler return. Each raw sample adds `sync_ms` and `edit_build_sync_ms`. The extra `summary.with_sync` section compares timings including the flush. A failed flush fails the workload. This measures the filesystem’s reported completion and cannot certify power-loss recovery or persistence through another storage layer.

Run the helper tests with `python3 -B -m unittest discover -s bench/builds -v`.
