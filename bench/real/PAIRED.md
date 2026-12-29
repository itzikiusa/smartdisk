# Paired Otto builds

Run one native APFS control and at least one candidate in the same session. Each gets its own copy of the same commit, cloned offline registry, Cargo home, temporary directory, target and intermediate outputs. Each mounted candidate gets a separate 128 GiB virtual image. Source and registry stay on the host.

Use the [project benchmark prerequisites](README.md). Choose a trusted checkout and helpers, an installed Cargo binary with rustc and rustdoc beside it, and a local APFS scratch directory outside the checkout and registry. Builds execute project code. Allow space for **all** output trees at once. The existing builder checks for 50 GiB free during preparation and 32 GiB before each command. A failure retains the private trial directory.

Set `PROJECT`, `CARGO_BIN` and `SCRATCH` to your local paths. Run from the SmartDisk repository root.

```sh
python3 -B bench/real/paired.py \
  --repo "$PROJECT" --revision "$(git -C "$PROJECT" rev-parse HEAD)" \
  --registry "$HOME/.cargo/registry" --cargo "$CARGO_BIN" --scratch "$SCRATCH" \
  --jobs 4 --edits 6 --incremental \
  --candidate "rust=$PWD/.build/SmartDisk-Rust.app/Contents/MacOS/smartdisk-volume" \
  --candidate "blood=$PWD/.build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume" \
  > paired.json
```

Supply a distinct absolute helper path for each `--candidate NAME=/abs/helper`. Labels appear in the JSON. Use short nonpersonal labels. The harness reserves `native` for direct APFS. Jobs default to four and edits default to six. Omitting `--incremental` disables incremental builds. Optional `--codec`, `--block-kib` and `--dedup on|off` apply to every candidate. The effective settings must match across mounts, including when defaults are used.

To test the cost of stripping the executable, repeat the command with `--keep-debug-info` and a different report filename. This sets `profile.dev.package.ottod.strip = "none"` only in each disposable Cargo home, including the native control. It leaves the existing debug generation settings intact. Both runs enable verbose Cargo output. The harness checks the effective strip flags on each ottod link and rejects a rust-objcopy failure. Read `strip` and `binary_bytes` on the cold, edit and restore samples. A change in stripping can change both build time and executable size.

## Optional native executable

The [native final link experiment](../hotlink/) keeps the executable on the host and intermediates on the chosen filesystem. Use the [small compatibility check](README.md) first. The wrapper depends on Cargo's internal directory layout. Add these flags before output redirection for six participants, or use them alone with the shared project and compiler options.

```sh
--split-candidate host=native \
--split-candidate "rustSplit=$PWD/.build/SmartDisk-Rust.app/Contents/MacOS/smartdisk-volume" \
--split-candidate "bloodSplit=$PWD/.build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume"
```

The regular `native` control always runs. Compare each split candidate against it for the overall slowdown. The extra `host=native` control measures wrapper costs on APFS. You may use up to four distinct helpers per layout and one split APFS control. The same helper can run once per layout.

Split trials have `layout: native-binary`. Their storage summaries include `native_bytes` for the executable and its supporting files, `cache_bytes` for intermediates or their backing store, and the sum in `host_bytes`. Logical bytes also include both locations. Wrapper startup and publishing are timed within Cargo. Independent generation and file checks have their own `wrapper_verify_seconds` and per-phase medians. They happen before the closing checkpoint.

After digest verification on a remounted split volume, the runner verifies and executes the binary, asks Cargo for a locked offline build and requires a fresh cache hit. It verifies and executes the same generation again. The `reopen-reuse` sample records Cargo time and both verification times. Cargo messages and wrapper metadata stay private.

## Optional delta publication and synthetic code size edits

The [delta link experiment](../deltalink/) stages the link on native scratch, clones the previous executable on the measured filesystem and publishes a verified replacement. The first generation requires a full copy. After the small compatibility check, set `PATCH` to the absolute path of the trusted patch helper and add the desired candidates before output redirection.

```sh
--patch "$PATCH" --varied-edits \
--delta-candidate deltaHost=native \
--delta-candidate "rustDelta=$PWD/.build/SmartDisk-Rust.app/Contents/MacOS/smartdisk-volume"
```

Trials with `layout: delta-link` keep all persistent output on the measured filesystem. The report separates sampled native scratch peaks from final allocation, which must return to zero. Each publication's `delta` records changed bytes, write calls and time spent staging, patching and verifying. These steps happen within Cargo. The separate wrapper verification is outside Cargo. A mounted delta trial also checks reuse, a new edit, a warm build and restoration after remount.

`--varied-edits` works with any layout. It changes `edit_mode` from `tag` to `synthetic-code-size` for all participants. The first six synthetic edits use 8, 256, 32, 512, 64 and 128 match arms with different byte strings. The executable runs every arm and checks the result against a value computed by the harness before printing its tag. Compare `synthetic_arms`, `binary_bytes` and the fraction of the executable rewritten. This workload probes sensitivity to layout changes. Keep it separate from the default tag-only timings.

## Schedule and checks

All commands run serially. Each participant finishes a cold build before the three unchanged rounds. Each edit round applies the same numbered source change to every participant, then a warm round rebuilds those unchanged sources. All participants restore the original entry point and run the real otto-core library tests. The runner requires matching core test counts.

Edit order rotates using a Williams design. For three participants the default six edits cover every permutation. A full cycle takes one round per participant for even counts and twice that many for odd counts. Shorter trials can leave positions unbalanced. This limits the influence of changing host load on nearby edits. Cold results still reflect a fixed order and possible host cache warming.

Each build launches the prewarm probe. Each edited and warm binary must also print its expected tag. Verbose command checks require a fresh ottod link on cold, edit and restore, with no extra links in warm or unchanged rounds. The harness hashes the build trees including relative names, modes, symlink targets and file contents. Each mounted tree must match its own digest, size and file count after eject, offline verification and remount. The runner launches the reopened executable and performs a second eject and offline verification. Separate builds can contain different embedded paths.

## Reading the report

- `schedule` records the actual order by phase and tag. `trials.NAME.samples` retains each measurement. `trials.NAME.summary` reports per-phase medians. Cargo elapsed time and child-process CPU cover the Cargo command only. Source changes, checkpoint commands, executable validation and readback happen outside that interval.
- Each mounted edit's `helper.metrics` measures the interval between the checkpoint before Cargo and the checkpoint after the executable probes. This includes validation I/O and the closing checkpoint. Peak RSS is a high-water mark for the serving process since mount. Heap values are end-of-interval gauges. CPU and I/O counters are differences. Compiler CPU and helper CPU cover different intervals.
- `helper.parts_ns.codec_dispatch` subtracts save and write-side fetch time from encode time. `backend` sums read, write, commit and checkpoint time, subtracting commits already counted in write. These are nested storage timings. They can overlap Cargo work and cannot be added to Cargo elapsed time. Helpers without the timing counters report null parts.
- `summary.storage` reports the logical output and host allocation after cold build, restoration and tests. Native allocation counts each inode and each fully shared APFS data fork once. Partially shared clones can still skew this estimate. Split trials add the native output once. SmartDisk allocation includes the backing store. `comparisons[].storage.tested.baseline_per_candidate` divides baseline host allocation by candidate host allocation. A value of 2 means half the host bytes on this workload.
- `comparisons` contains every pair, ordered by native control, ordinary candidates, split candidates and delta candidates. The runner subtracts baseline from candidate for each matching edit, then takes medians of those differences and percentages. Positive time deltas mean slower builds. Inspect all pairs for outliers before drawing conclusions.

Only successful, verified trials emit JSON. Cleanup checks the scratch directory identity, mount table, attached disk images and nested directories. On failure, stderr identifies the retained directory by name under `--scratch`. Its source, logs and failure details are private. Check for attached images and eject them before handling the directory.

Run the synthetic tests without building Otto or attaching images.

```sh
python3 -B -m unittest discover -s bench/real -p test_paired.py -v
```
