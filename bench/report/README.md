# Read and reproduce a SmartDisk comparison

To include the [installed Go toolchain experiment](../real/GO.md), save its result as `go-tools.json` under the runs folder and add `--go-tools go-tools.json` to the archive command. In **Daily use**, select the first build, a cache hit or a hit after readback. Go module files and personal cache contents are outside this compiler trial.

To compare Go policies, repeat `--go-tools` for each additional trial file with the standard preset first. Keep the toolchain and job count fixed. The drive planner can scale any one of these Go samples independently of the Rust workload.

Render the validated measurements locally. The HTML works offline with JavaScript enabled. It contains the charts, controls and summarized numbers in one file. These commands run no builds, mount no images, and require only Python 3 with its standard library.

```sh
python3 -B bench/report/render.py --output .build/SmartDisk-comparison.html
open .build/SmartDisk-comparison.html
python3 -B bench/report/summary.py
python3 -B bench/report/performance.py
```

Choose a new HTML filename for each export. All three commands accept `--input` and default to `bench/results`. The loader checks the complete file list, SHA-256 sums and validation rules before reporting results. The checksums catch changed files relative to the manifest. Verify the provenance of the repository separately.

With Playwright and Chromium installed, run `node bench/report/browser.cjs .build/SmartDisk-comparison.html` against a complete report. An optional second argument names a new folder for screenshots. The browser stays offline. The test exercises the five sections, the storage planner and all engine measurements in light and dark at desktop, tablet and phone widths.

## Reading the results

Under **Build speed**, expand **Estimate the wait for a day of Rust builds**. Set the counts of clean builds, rebuilds after edits and unchanged builds. The estimate uses the arithmetic mean of all the corresponding samples from each placement and its matched control. The four **Shared control** rows use one set of native commands. To reproduce an observed edit session, set clean builds to zero and both other counts to the trial's edit count. Switching the edit timing can add an independent check. Storage stays fixed at the recorded measurement.

Only built-in modes with an exact helper executable match appear in this estimate. The full selector also includes older helpers and experimental launchers. **Build and storage** changes the detailed trial. **Edit timing** also changes the day estimate. The estimate leaves out mounting, test runs and changes in background work or cache state.

| Question | Measurement |
| --- | --- |
| Will I wait longer at the terminal? | [Whole command](../real/COMMANDS.md) includes setup done on every call. Check the matched edit percentage and how often edits stayed within 5%. |
| Which part of the build slowed down? | [Paired builds](../real/PAIRED.md) split compilation, publication, optional verification and helper work. The standalone [rewrite test](../relink/) removes compilation. |
| How much space will several checkouts take? | [Worktrees](../real/WORKTREES.md) retain independent compiles with separate outputs on a single filesystem. [Corpus copies](../corpus/) instead repeat a fixed tree. |
| Does a 4× build folder mean a 4× disk? | In the drive planner, enter the space Rust and Go already use on a full drive. Select a single build stage or several independent checkouts. Switch between the Go toolchain and two-checkout cache samples. Everything outside the two entered amounts keeps its original size. |
| What happens while files are open? | [Live reads](../live_read/) sample backing allocation with the file mapped and compare first access, warm access and full scans. |
| Does the language change allocation or speed? | Compare [raw engine operations](../engines/) and [heap counts](../allocations/) separately from the shared CLI, SQLite, transport and GUI. |
| Which files should be eligible? | Compare the [real build tree](../corpus/), [file type samples](../density/), [media](../media/) and [data workloads](../data/). Sample ratios exclude filesystem and database overhead. |

Use allocated **host bytes** for a storage decision. The mounted capacity is a virtual limit. The native side discounts repeated full APFS data forks where measured. Existing snapshots and partial clones affect observed free space. Reported gains divide the comparable native allocation by the complete backing allocation plus any retained native outputs. A 4× ratio on one folder saves 75% of that folder. Files elsewhere consume their usual space.

Wall times measure elapsed time. CPU seconds add user and kernel execution across cores. The helper runs independently of Cargo. Peak RSS is a process high-water mark, which can include mapped pages and library code. Separate peaks need not coincide. Compare like phases and the same settings. A warm result can include filesystem caching. A clean Cargo run starts with an empty target and can still benefit from cached inputs.

## Create an archive from new runs

Run `./scripts/check.sh --mounted --stress` on a supported Mac. Keep its newly created evidence directory. Use the same engine archives for the checked builds, tools, comparisons, and controls. Record each command's JSON output in a separate private run directory. Keep stderr and build logs private. The benchmark READMEs give the individual invocations and required inputs.

`python3 -B bench/report/archive.py --help` lists the configurable names and trial counts. The packager reads these groups.

- `--checks` is the passing stress evidence directory. `--runs` holds JSON output. Set `--output` to a new directory.
- Use `--project`, `--feedback` and `--split` for the three [project](../real/) prefixes. Each prefix has `PREFIX-1-native.json`, `PREFIX-1-blood.json`, `PREFIX-1-rust.json` and the same pattern for every further round. Repeat `--active` for other measured codec choices.
- Use `--engines`, `--allocations`, `--builds`, `--unshared` and `--data` for the engine grid, allocation probes and three workload comparisons.
- The fixed names are `toolchains.json`, `gui.json`, `types.json`, `density.json`, `media.json`, `corpus-blood.json`, `corpus-rust.json`, `scale.json` and `dense-ENGINE-CODEC-BLOCK.json` for each mounted setting in `density.py`.
- Pass `--live NAME.json` for each independent live read trial, including the native control and both engines at all three settings. Use one input payload and reader throughout.
- Use `--replay NAME.json` with [mounted codec replay](../recovery/replay.py) results from `--expect-fallback`. Each shared and unshared volume must reject a new encoding on the initial write, survive a handoff to the other engine and return the expected bytes on the third mount.
- Optional `--performance plan.json` reads a local plan with a baseline commit and project filenames, rewrite groups with a common input digest, paired trial labels and filenames, command filenames and multi-checkout groups. See `performance.package` for the exact mapping. It embeds the measurements in place of local filenames.
- Use `--native-cargo` once per [one-time APFS cache trial](../real/NATIVE.md), plus `--native-go` and `--native-edit`. These run on the host without either volume helper. The report separates the verified copy cost from later build time.
- A member of `commands` can also be an object with a `record` filename and a short `label` to distinguish helper variants built with the same engine archive. Recent command trials hash the helper executable before and after the test. Earlier trials identify only the engine archive.
- The plan can include `read_tuning`, a list of groups with `codec` and `cases`. Each case has requested transfer size `kib`, read-ahead count `ahead`, decoder `lanes` and a list of live read trial filenames in `runs`. Start with a native control using zeros for all three settings. These experimental Rust helper variants require equal trial counts and the same executable digest as the rewrite trial.
- Set the group's `independent` flag to true for an additional set of trials with `--independent-scan`. Keep the reader build the same within each experiment.

The packager rejects missing checks, mismatched engines, invalid measurements and common local path patterns. Review the exact output for private content before sharing. Verify an archive with `python3 -B bench/report/render.py --input PATH --output NEW.html`. Run the report tests with `python3 -B -m unittest discover -s bench/report -v`.
