# Measuring time from command launch to return

Use this trial to measure the wait at the terminal, including work that a launcher performs outside Cargo. [Paired builds](PAIRED.md) separate compiler time and verification and also run core tests. The command trial restores the source, compares output trees across remount and requires Cargo to reuse the executable. It measures retained space before any test build.

## Run

Follow the [trusted local project prerequisites](README.md). Set `PROJECT` to an Otto checkout, `CARGO_BIN` to the installed toolchain's Cargo executable, `SCRATCH` to an APFS directory outside the checkout and registry, and `HELPER` to the absolute path of one app's volume helper. Choose a private scratch folder with room for the native control and all requested candidates together. The trial runs build scripts and the resulting executables.

```sh
private=$(mktemp -d "$SCRATCH/commands.XXXXXXXX")
clang -O3 -Wall -Wextra -Werror bench/relink/patch.c -o "$private/patch"
python3 -B bench/real/commands.py \
  --repo "$PROJECT" --revision "$(git -C "$PROJECT" rev-parse HEAD)" \
  --registry "$HOME/.cargo/registry" --cargo "$CARGO_BIN" --scratch "$private" \
  --tool "$HELPER" --jobs 4 --incremental --edits 8 --varied-edits \
  --codec lzmesh --block-kib 128 --dedup on \
  --mode volume --mode package --mode active --mode units --mode native-final \
  --mode compressed-final --patch "$private/patch" > "$private/result.json"
```

Choose one or more modes. Direct Cargo on APFS always runs as the control. Cargo and rustc 1.100.0 support all modes in this experiment. Omit `units`, `package` and `active` with 1.99.1. Supply `--patch` only when requesting `compressed-final`. The command above uses LZMesh on macOS 27 or later. Use `--codec lzbitmap --block-kib 64` for the builds preset. Keep the same toolchain, commit, edits, flags and job count when comparing engines.

| Candidate | Placement | Work included in the command |
| --- | --- | --- |
| `volume` | All Cargo output on SmartDisk | Helper setup and Cargo |
| `package` | One package and the public target on native storage | Built-in helper checks the session, runs Cargo and verifies output identities and APFS clone identity or byte equality before returning |
| `active` | Same placement plus the binary’s incremental compiler files on native storage | The same checks with `cargo rustc` and a managed incremental directory. Requires `--incremental` |
| [`units`](../cargo_units/) | One package's unit folder and the target directory on the host | Helper, Python launcher, session checks, Cargo and validation of fresh hits |
| [`native-final`](../cargo_edits/) | Final link on native APFS | Helper, launcher, compiler wrapper, Cargo and automatic output check |
| [`compressed-final`](../cargo_edits/) | Native temporary link, verified changed ranges published on SmartDisk | Helper, launcher, compiler wrapper, Cargo, publication and automatic output check |

## Compare both app helpers in the same rotation

Use the Rust build for `--tool` and the Blood build for `--compare-active`. This experiment measures the built-in `active` placement using LZMesh and LZBitmap at 128 KiB with sharing. Each of the four combinations has its own cache, mount and checkout. All four use the same one native control. Run on macOS 27 or later with Cargo and rustc 1.100.0.

```sh
python3 -B bench/real/commands.py \
  --repo "$PROJECT" --revision "$(git -C "$PROJECT" rev-parse HEAD)" \
  --registry "$HOME/.cargo/registry" --cargo "$CARGO_BIN" --scratch "$private" \
  --tool "$PWD/.build/SmartDisk-Rust.app/Contents/MacOS/smartdisk-volume" \
  --compare-active "$PWD/.build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume" \
  --jobs 4 --incremental --edits 10 --varied-edits --mode active > "$private/paired-active.json"
```

Ten edits complete one rotation. Each participant takes each position twice. Twenty edits repeat the rotation. The five clean builds run once in fixed order. Each edit and its unchanged follow-up use the same order. One JSON record preserves the complete five-way schedule. Include this record **once** in the report plan's `commands` array. The report checks both helper hashes against the measured app binaries and keeps a single control for all four comparisons. Host allocation includes the native package, binary and incremental files. Source preparation, independent checks and remount probes stay outside the primary command time.

## Read the numbers

Use the default `--edit-order interleaved` for matched comparisons under changing system load. To model staying in one checkout, add `--edit-order consecutive`. The second option runs every edit and its unchanged follow-up on native APFS, then does the same for each candidate in order. This can keep dependencies in memory between builds. Compare trial types separately. The consecutive schedule is more vulnerable to a change in load between candidates.

Each candidate has a private archive, Cargo home, registry clone and output roots. The clean builds run serially in the listed order. They start with empty output trees and can benefit from operating system caches. The interleaved experiment alternates the order of matched edits using the same design as the paired build trial. It records a follow-up unchanged command for each edit. Use an edit count divisible by the number of participants, or twice that number for an odd participant count, for a complete cycle. The `--varied-edits` flag changes code and literal sizes. The `--keep-debug-info` flag disables stripping for ottod in every participant's private Cargo config.

- **First use** adds the required launcher initialization to the first command. The Python modes have separate `init` and `cold` samples. In the report, `cold_s` is the sum of `init_s` and `first_build_s`. The built-in package command performs its setup during the first build. Preparing the private sources and mounting the volume are separate.
- **Command time** starts immediately before launching the subprocess and ends on its return. The command's `seconds` include any automatic checks. The built-in package mode requires a new `Verified native target` receipt from each command, including cache hits. The benchmark records only `builtin_verified` from that receipt. Its cost is included in the command time. The two final-link launchers also measure their automatic checks separately in `included_check_s`.
- **Independent package checks** run after each package build. For `units`, the harness times a separate Python `verify` command with a digest and byte comparison. For `package` and `active`, it times a direct comparison of both files. The report's optional edit timing adds `external_check_s` once to each package edit before calculating medians. First use, warm builds, CPU and helper measurements stay fixed.
- **Compiler cache placement** in `active` adds an independent check of the dependency graph and query cache for the final binary. The trial checks that they exist on the host and no matching directory is on the volume. It records their combined file length. The native inventory includes the entire incremental directory. Never add the two file lengths a second time when computing physical cost.
- **Resource use** covers different intervals. Command CPU counts the process and its children from launch through return. The persistent helper counters span the edit and the independent probes through the closing checkpoint. Peak RSS is a process high-water mark through the edits.
- **Helper reads and writes** count requested virtual disk bytes, including APFS metadata and read-ahead. Read timing covers SQLite lookup, payload verification and decoding. Encoding excludes the separately timed prior-block reads and database saves. Commit and checkpoint measure the backing database. These intervals can overlap compiler work. Adding their individual medians cannot reconstruct terminal wait time.
- Percentage changes use the median of matched edit percentages. The 5% count compares each edit to the same native edit. Ratios of the displayed median times can differ from the median percentage.
- The offline report can apply the 5% budget to the total wait, the median edit or the worst edit. Total wait includes one cache hit per edit. Cold builds, preparation, restoration and remount costs are separate. The consecutive schedule can reveal a particularly expensive first edit when returning to a checkout.
- On Apple Silicon, the harness checks the linker's executable signature with `codesign --verify --strict` outside the command clock before each execution. It executes the expected binary, hashes complete output trees before and after reopening, and requires a fresh final Cargo hit. The report checks the restored file counts, logical sizes and executable size against the readback evidence.
- The built-in package command includes the cost of flushing the compressed cache before accepting the native output. Other launchers rely on the independent checkpoints. Helper counters can include the separate signature and byte checks.
- **Retained storage** includes the entire mounted store at checkpoint plus native files retained by the selected configuration, with full APFS clones counted once per inventory. Temporary scratch, source archives, registry clones and compiler logs are separate.
- **Changed ranges** uses native staging during each link. The report takes the largest sampled logical size of temporary files across the initial build, edits and restoration. This peak can miss short-lived files. `changed_bytes` and `patch_seconds` report medians for edits only. The patch is inside Cargo time. Earlier captures without these counters show the measurement as unavailable.
- Successful runs remove their own scratch after checking the mount table. On failure the retained private fixture may contain source and logs. Check for live mounts before handling it.
