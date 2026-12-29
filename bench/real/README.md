# Local project check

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

Successful runs remove their own scratch directory after checking the mount table. A failed run leaves its private scratch directory and prints its path on stderr. It can contain source, compiler output and logs. Check for an attached image and eject it before handling that directory.
