# Live measurements on macOS

The [reference results](results.json.gz) contain aggregate measurements, including 2,520 entries for the operation explorer. They contain no source files, per-file maps, user paths or raw process traces.

## Check the README benchmarks

From the repository root, run `python3 -B bench/profile/charts.py --check` to compare all three [README graphs](../../README.md#benchmarks) with the reference results. To regenerate them after reviewing new measurements, omit `--check`. The generator checks the session totals, matched edit counts and storage ratios before drawing the figures. It never starts a build or mounts a volume.

The graphs use host allocation. A positive saving means fewer bytes used than on native APFS. A negative edit time change means a faster build. The 5% limit applies to each edit compared with its own control. A fast total can hide a slow edit.

## Open a single HTML report

Run these commands from the root of this repository. Choose a new file name to preserve an existing report.

```sh
page="$HOME/Downloads/SmartDisk-Measurements.html"
previous_digest=$(python3 -B bench/profile/publish.py bench/profile/results.json.gz "$page")
open -a 'Google Chrome' "$page"
```

The page needs no server, external scripts, remote fonts or network access. It checks the same file every 15 seconds while idle. Select text, edit a field or use **Pause updates** to keep the current view. A verified report shows the measurement time. Reloading the file does not rerun any benchmark or inspect your disk. The publisher prints a SHA-256 digest. Supply the previous digest with `--replace-sha256` to refresh an unchanged file. A replacement must be a regular single-link file owned by the caller.

To follow a running five-way [Cargo comparison](../real/COMMANDS.md#compare-both-app-helpers-in-the-same-rotation), give the viewer the benchmark's PID and redirected stderr. Use a new output name or add the previous digest. The viewer stays in the foreground and exits with the benchmark. It shows known phases, sample times and counts. Without a result file it restores the last verified page when the process exits.

```sh
python3 -B bench/profile/publish.py bench/profile/results.json.gz "$page" \
  --replace-sha256 "$previous_digest" --live-pid "$benchmark_pid" --progress-log "$log"
```

For a repeat on this Mac, add `--result-json "$result"` to the same command. Use a fresh private directory for the log and the JSON. Redirect the benchmark's standard error to `"$log"` and standard output to `"$result"`. Start the viewer while the result file is still empty. The benchmark writes its JSON only after the run. The viewer accepts a result only from the same file after the process exits. It checks the counts, build, configuration, schedule, executable checks and readback after remount. Failed verification restores the last verified page and returns an error. The viewer leaves edited files alone.

The repeat uses `--compare-active` with the original revision, both original helper binaries, Cargo 1.100.0, four jobs, incremental builds, varied edits and ten rounds. The settings and tool identities are bound to `REPEAT` in `publish.py`. A successful repeat replaces the matched comparison and calculator values. The remaining measurements stay labeled as reference data. To compare a different machine or different builds, review the settings and report text first.

## How to read the results

The most useful result for interactive Rust work was to compress dependencies while leaving the active package and its incremental files on native APFS. The table uses ten edits and ten unchanged builds per setup on one Mac. Each setup occupied every position in the rotation twice. All five output trees passed readback.

| Setup | Host GB | Space ratio | Median edit | Total wait | Edits within 5% |
| --- | ---: | ---: | ---: | ---: | ---: |
| Native APFS | 10.42 | 1.00× | 10.108 s | 109.54 s | Reference |
| Rust with LZMesh | 4.52 | 2.31× | 8.612 s | 101.30 s | 9/10 |
| Blood with LZMesh | 4.52 | 2.31× | 8.364 s | 99.18 s | 9/10 |
| Blood with LZBitmap | 5.05 | 2.06× | 8.452 s | 101.21 s | 9/10 |
| Rust with LZBitmap | 5.05 | 2.06× | 8.456 s | 97.74 s | 9/10 |

The mounted setups use sharing and 128 KiB blocks. The control uses `cargo build` and the package workflow uses `cargo rustc` with Cargo 1.100.0. This compares complete workflows. Cache pressure and system load vary, and a repeat can give different times. The slowest matched edit took 15.207 seconds against 11.185 on native storage. Only 6 to 8 of the 10 unchanged commands per setup met the 5% limit.

- **Space** compares native allocation with actual backing files plus any native output still needed. A file sample's payload ratio excludes filesystem metadata. Count separately retained originals and space for migration when planning a move.
- **Daily use** uses the arithmetic mean per type of command. Ten edits and ten unchanged builds reproduce the recorded session total. The ten individual pairs expose the variation hidden by that total. Percentage changes in the edit column are medians of paired differences. One cold build per setup has limited predictive value.
- **Placement** matters. The five-way test keeps the selected executable, its build unit and its incremental cache native. The separate whole-build test puts all outputs on the mounted volume. A one-time native copy has a different lifetime and a preparation cost.
- **Language** comparisons share components and codecs. Reuse mode matches the running helper. Fresh-buffer mode intentionally allocates per operation. CPU seconds can exceed elapsed seconds. Peak helper memory is cumulative over a mount. The process sampler can miss short-lived tools.
- **File types** shows the smallest encoded sample that met both of your speed limits. That comparison covers codec time only. For 128 KiB Rust libraries, LZMesh encoded at about 293 MiB/s with a 5.17× payload ratio. LZRaven reached 6.50× at about 10 MiB/s. The generator verified every decoded block.
- **Media and source files** behave differently. Generated H.264 video, PNG and JPEG images and ZIP assets took 3.7–9.4% more space than APFS on small fresh volumes. The source workload saved space, but a batch of 103 small writes took 61–72 ms against 5.7 ms on native APFS. Keep frequently edited source files and live databases on native storage.
- **Integrity** is tested on disposable data. Preserve originals and backups. See [limits and recovery](../../README.md#limits-and-recovery) and [the previous encoding failure](../../docs/INTEGRITY.md).

## Trace a disposable edit

Use a trusted source archive with the expected Otto probe entrypoint, an offline Cargo registry and Cargo 1.100.0. The commands create a new private scratch folder. They never adopt an existing project cache. The test executes code from the selected revision. Keep all captures private. Maps and build logs can contain paths. Use a quiet local APFS drive with room for new builds, closed images and logs. Stop on an eject error and preserve both copies.

```sh
umask 077
lab=$(mktemp -d "${TMPDIR%/}/smartdisk-profile.XXXXXXXX")
lab=$(cd "$lab" && pwd -P)
cargo=$(rustup which cargo)
./scripts/build-app.sh rust
tool="$PWD/.build/SmartDisk-Rust.app/Contents/MacOS/smartdisk-volume"
bash bench/profile/build.sh "$lab/probes"
python3 -B bench/profile/capture.py init --work "$lab/work" --tool "$tool" \
  --cargo "$cargo" --repo "$repo" --registry "$registry" --revision "$revision"
python3 -B bench/profile/capture.py capture --frozen --work "$lab/work" \
  --tools "$lab/probes" --tool "$lab/probes/volume" --cargo "$cargo" \
  --edits 2 --output "$lab/control"
python3 -B bench/profile/barriers.py "$lab/control" > "$lab/barriers.json"
python3 -B bench/profile/analyze.py "$lab/control" --replay "$lab/probes/replay" > "$lab/analysis.json"
```

The tracing build uses `SMARTDISK_PROFILE` in a separate copy. It logs request start time, operation, offset, length, error and elapsed time. It also records SQLite COMMIT and nested disk sync intervals. Disk synchronization, verification and return values stay unchanged. The ordinary app excludes these probes. Instrumentation has a cost. Use whole-command comparisons with the normal app to estimate day-to-day impact.

The sampler targets 10 ms. The analyzer rejects a gap over 100 ms, coverage below 95%, unmatched checkpoint deltas or failed requests. Attempts that passed readback but exceeded the gap limit are reported separately with their command times, sync waits and total through flush. An innermost-process label means the tool was active when an I/O request began. Deferred writes can come from an earlier stage. File class estimates use APFS extent maps and preserve unknown or conflicting ownership. The cache replay starts empty and compares 1,320 policies plus one control. Whole reads that could be served from cache are an estimate of avoided I/O, never a measured build speedup.

Frozen runs use a private clone of the same closed image, swap it into the original location, preserve the source modification time and compare the entire seed database digest before and after. Every edit checks the expected output and signature. Each run verifies the store, remounts the volume and checks the restored executable again. The experimental decoder patch applies only to the temporary copy created with `bash bench/profile/build.sh "$lab/direct" --decode-direct`. Read-ahead trials use a plan from `ranges.py` and pass `--advice PLAN --advice-mib 1024` to capture. Only relative library ranges are accepted. Validation and issuing the hints count against the first edit.

## Verify or publish measurements

The checkpoint experiment uses `bash bench/profile/build.sh "$lab/checkpoint" --checkpoint-large`. It changes the automatic SQLite threshold in that copy from 4,096 pages to 65,536. It keeps full synchronization, the journal size limit and explicit checkpoints. Measure time through the closing checkpoint as well as time to Cargo exit. The journal can grow larger between checkpoints.

For the repeated comparison, add `--journal-samples` to each frozen capture and run the original, larger, larger and original settings in that order. Use the same source and seed for each capture. The process sampler records journal length and allocated bytes once per sweep. These sampled maxima provide lower bounds on transient space. Compare the two orders separately. An application under memory pressure can have very different times on consecutive runs.

On this Mac, time through flush fell from 62.099 to 49.349 seconds in the first pair. In reverse order the larger journal took 54.935 seconds and the original took 56.319. The larger setting reduced storage sync waits in both pairs, but its maximum observed allocation rose from 23 to 273 MiB. The apps retain the original setting. The dashboard also shows the first attempt at each position, including commands that passed readback but exceeded the process sampling gap limit.

Unchanged-build read estimates use the last file map before the command. The report shows the first build after mounting and whichever of the two subsequent cache hits read more bytes. Unmapped bytes can include filesystem metadata and read ahead. A block overlapping a library does not prove that Cargo opened that library.

```sh
SMARTDISK_REPLAY="$lab/probes/replay" SMARTDISK_ADVISE="$lab/probes/advise" \
  python3 -B -m unittest discover -s bench/profile -v
node bench/profile/browser.cjs "$page"
```

The browser check uses a local Playwright installation with Chrome. It tests light and dark modes, five viewport widths, both calculators, all 12 file types, all direct operation settings and refresh controls in isolated offline contexts. It replaces a disposable test page and waits for Chrome to pick up that change on its own.

`snapshot.py` assembles the reviewed experiment suite from the original private captures, mounted stress checks and status strings. Reproduce the report from the supplied aggregate bundle with `publish.py`. The reference digest binds the fixed introductory examples to their four original result groups. Review those examples and update the digest when replacing the reference suite. A new five-way trial, workload comparison or profile experiment is validated separately.
