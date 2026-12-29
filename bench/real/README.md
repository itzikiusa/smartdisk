# Local project check

For end-to-end Rust timings, see [whole commands](COMMANDS.md). For compiler-only comparisons, see [paired builds](PAIRED.md). For cumulative storage across checkouts, see [independent builds](WORKTREES.md). For a fresh Go build cache, see the [installed Go toolchain experiment](GO.md).

Use an existing trusted Otto checkout, an installed Rust toolchain and an offline Cargo registry containing all locked crates. The benchmark archives the specified commit into a new private directory. It builds and runs project code, including build scripts. Run only on an Apple Silicon Mac with at least 50 GiB free on a local APFS scratch drive. The registry is copied with APFS cloning. The project and registry stay at their original paths.

The source tree remains on native storage. Cargo writes target and intermediate output into fresh folders on the selected filesystem. The benchmark verifies a clean executable, unchanged checks, five tagged source edits, the binary produced by each edit, a source restore and the real core test suite. An uncompressed readback on the mounted volume hashes file paths, mode bits, link targets and bytes. After eject, offline Verify and remount, it repeats the same check and starts the executable again.

Set `PROJECT` to your trusted checkout and `CARGO_BIN` to the absolute path of the installed toolchain's Cargo executable, with rustc beside it. Use the same full revision, settings and compiler on all sides. Omit `--tool` for direct APFS. Choose the Blood or Rust app for each candidate.

```sh
rev=$(git -C "$PROJECT" rev-parse HEAD)
python3 -B bench/real/run.py --repo "$PROJECT" --revision "$rev" \
  --registry "$HOME/.cargo/registry" --cargo "$CARGO_BIN" --scratch "$TMPDIR" \
  --tool .build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume
```

The default uses four jobs, Cargo's dev profile, a 128 GiB virtual capacity and disabled incremental compilation. Pass `--incremental` to enable it. Cargo times end when the compiler returns. The executable check, storage checkpoints, full-tree comparisons and unmounts are separate. Each helper CPU counter is cumulative for one mount. Each compiler CPU value counts child process user or system time for one command. No source contents, absolute paths or build logs are included in the report.

The project builder records Darwin’s `wait4` peak resident size for each Cargo command. Each measurement ends when that child exits. The helper runs separately and has its own peak. The values do not measure the simultaneous memory footprint of all compiler processes and the file cache.

Each inventory counts hard links once. On APFS it also reads the data allocation and [clone ID](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/man/man2/getattrlist.2) with `getattrlist`. For equal-length files sharing a device and data stream, `apfs_unique_bytes` retains the largest reported data allocation. Clones of a linked executable can have different allocations beyond logical EOF. The inventory keeps unrelated forks and separately stored files with identical content. This is an estimate of file space. Partly shared extents, snapshots and filesystem metadata can change the actual free space. Compare this estimate on native APFS with the entire SmartDisk store at checkpoint.

On macOS the isolated builder supplies the chosen toolchain's own library directory when it contains `libLLVM.dylib`. A warning that `rust-objcopy` failed to strip debug information invalidates the run. The benchmark leaves the user's compiler and shell environment unchanged.

For compiler feedback without a final link run `feedback.py` with the same options. Each fresh snapshot goes through `cargo check -p ottod --bin ottod`, edits, unchanged checks, expected compiler errors, corrections and a full source restore. Each bad edit has a unique expected message. The test checks the compiler's JSON output and insists that changed files were rechecked and unchanged targets reused. The mounted test also requires a fresh cache hit after remount. Timing includes the Cargo invocation and diagnostic output. Source edits and validation happen outside the timer. These times describe type checking only. This command does not produce a runnable build.

For the optional [native final link experiment](../hotlink/), use `optional.py` with the same options. First run `smoke.py --tool "$HELPER" --scratch "$TMPDIR" --cargo "$CARGO_BIN"` with the same helper and toolchain. The native files stay in the disposable run directory. Use the recorded `combined_bytes` at each checkpoint to include both native and compressed output. Omit the helper for a matched native control that uses the same wrapper and intervening file reads. Compare with ordinary native builds as well, since wrapper startup has its own cost.

Successful runs remove their own scratch directory after checking the mount table. A failed run leaves its private scratch directory and prints its path on stderr. It can contain source, compiler output and logs. Check for an attached image and eject it before handling that directory.
