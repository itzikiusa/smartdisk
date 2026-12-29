# Measuring time from command launch to return

Use this trial for the wait at the terminal, especially when a launcher adds work outside Cargo. [Paired builds](PAIRED.md) separate compiler time and verification and also run core tests. The command trial ends after a restore, a manifest check across remount and a fresh build. Its space measurements omit the later core test build.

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
  --mode volume --mode units --mode native-final \
  --mode compressed-final --patch "$private/patch" > "$private/result.json"
```

Choose one or more modes. Direct Cargo on APFS always runs as the control. Cargo and rustc 1.100.0 support all modes in this experiment. Omit `units` with 1.99.1. Supply `--patch` only when requesting `compressed-final`. The command above uses LZMesh on macOS 27 or later. Use `--codec lzbitmap --block-kib 64` for the builds preset. Keep the same toolchain, commit, edits, flags and job count when comparing engines.

| Candidate | Placement | Work included in the command |
| --- | --- | --- |
| `volume` | All Cargo output on SmartDisk | Helper setup and Cargo |
| [`units`](../cargo_units/) | One package's unit folder and the target directory on the host | Helper, launcher, session checks, Cargo and validation of fresh hits |
| [`native-final`](../cargo_edits/) | Final link on native APFS | Helper, launcher, compiler wrapper, Cargo and automatic output check |
| [`compressed-final`](../cargo_edits/) | Native temporary link, verified changed ranges published on SmartDisk | Helper, launcher, compiler wrapper, Cargo, publication and automatic output check |

## Read the numbers

Each candidate has a private archive, Cargo home, registry clone and output roots. The clean builds run serially in the listed order. They start with empty output trees and can benefit from operating system caches. The experiment alternates the order of matched edits using the same design as the paired build trial. It records a follow-up unchanged command for each edit. Use an edit count divisible by the number of participants, or twice that number for an odd participant count, for a complete cycle. The `--varied-edits` flag changes code and literal sizes. The `--keep-debug-info` flag disables stripping for ottod in every participant's private Cargo config.

- `seconds` starts immediately before launching the subprocess and ends on its return. Command CPU includes child processes. The persistent helper's CPU, peak resident memory and writes are separate. Helper counters span the edit and the independent probes through the closing checkpoint.
- The two publication modes already include their output checks in `seconds`. Only the package mode has an optional separate `verify` command. The harness runs it after every successful invocation and reports its full cost in `external_check_s`. Add that once per edit to model always running both commands.
- Percentage changes use the median of matched edit percentages. The 5% count compares each edit to the same native edit. Ratios of the displayed median times can differ from the median percentage.
- The harness always executes the expected binary, hashes complete output trees before and after reopening, and requires a fresh final Cargo hit. Independent correctness probes and one-time mount and session initialization stay outside the command timer.
- Storage includes the entire mounted store at checkpoint plus native files retained by a split configuration, with full APFS clones counted once per inventory. Temporary scratch, source archives, registry clones and compiler logs are separate. Transient peaks can require more space.
- Successful runs remove their own scratch after checking the mount table. On failure the retained private fixture may contain source and logs. Check for live mounts before handling it.
