# SmartDisk

SmartDisk is an experimental Mac app for keeping developer files compressed **while you use them**. It creates a separate, writable APFS volume. Finder, compilers and databases see ordinary files there. You choose which volumes to create and which commands use them. Existing folders and system settings stay in place.

Start with a disposable build cache. Keep the original source and independent backups on a different volume. The goal is twice the effective space with less than 5% extra build time. The outcome depends heavily on the workload. Repeatedly linking a very large executable or waiting for database syncs can cost substantially more.

**Download for Apple Silicon** · [Rust app](https://github.com/itzikiusa/smartdisk/releases/download/v0.2.0/SmartDisk-Rust.zip) · [Blood app](https://github.com/itzikiusa/smartdisk/releases/download/v0.2.0/SmartDisk-Blood.zip) · [Release notes and checksums](https://github.com/itzikiusa/smartdisk/releases/tag/v0.2.0)

## Benchmarks

**For everyday Rust edits, start with Cargo → Dependencies.** [Keep the active package and its incremental files on native APFS](docs/CACHES.md#keep-a-frequently-linked-rust-package-on-native-apfs). Compress the dependencies. On a Mac with an M3 Max, 48 GiB of RAM and macOS 27.3, this cut disk use from **10.42 GB to 4.52–5.05 GB**. That includes the files left on native storage.

![Native APFS used 10.42 GB and took 109.54 seconds. Rust and Blood used 4.52 to 5.05 GB and took 97.74 to 101.30 seconds for the same ten edits and ten unchanged builds.](docs/benchmarks/rust-builds.svg)

Each setup built the same Rust project with four jobs and incremental compilation. We rotated the order across ten synthetic edits. Each edit was followed by an unchanged build. The totals exclude the initial cold build. Native APFS used `cargo build` and the split layouts used `cargo rustc` with Rust 1.100.0, 128 KiB blocks and sharing enabled. The results compare these workflows. They cannot isolate the effect of compression alone.

### How often did an edit take longer?

**36 of 40 edits finished within 5% of the matching APFS time or faster.** Each compressed setup missed the target once. The largest delay was 4.02 seconds, from 11.19 to 15.21 seconds. The unchanged builds met the target in 26 of 40 attempts.

![Each compressed setup met the 5% slowdown target for nine of ten edits. The four exceptions took 12.7% to 36.0% longer than native APFS.](docs/benchmarks/rust-edits.svg)

| Setup | Cold build | Edit | Unchanged | Build CPU per edit | Helper CPU per edit | Peak helper RAM |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Native APFS | 265.22 s | 10.108 s | 0.898 s | 14.71 s | — | — |
| Rust · LZMesh | 285.08 s | 8.612 s | 0.857 s | 15.06 s | 0.30 s | 91.1 MiB |
| Blood · LZMesh | 270.97 s | 8.364 s | 0.815 s | 15.03 s | 0.13 s | 90.4 MiB |
| Rust · LZBitmap | 264.96 s | 8.456 s | 0.841 s | 15.18 s | 0.15 s | 87.7 MiB |
| Blood · LZBitmap | 267.96 s | 8.452 s | 0.731 s | 15.00 s | 0.07 s | 87.4 MiB |

Edit, unchanged and CPU times are medians. Each setup had one cold build. CPU seconds add up across cores. Helper CPU includes checkpoints and peak helper RAM includes the cold build. The compiler and desktop app use additional memory.

### Where does compression pay off?

![Disk savings on Go and Rust workloads ranged from 46% to 76%. Small samples of compressed video, photos and game assets used 3.7% to 9.4% more space.](docs/benchmarks/workloads.svg)

| Separate workload | Native APFS | Rust | Blood | Time tradeoff |
| --- | ---: | ---: | ---: | --- |
| Go standard library and tools | 623.4 MB | 151.1 MB | 151.1 MB | **4.12×**. Median paired cold builds took 3.7% longer with Rust and 6.3% longer with Blood. Both met the 5% target in five of six warm rounds. |
| 15 retained Rust builds | 156.40 GB | 46.42 GB | 46.47 GB | **3.37×**. Median cold builds took 14.8% and 21.9% longer. Reopening the caches after a full read took about 4.08 s per build versus 0.65 s on APFS. |
| One Rust checkout, all outputs compressed | 11.06 GB | 5.99 GB | 5.82 GB | **1.85–1.90×** after tests. Median edit time rose from 6.74 s to 11.38 s with Rust and 10.89 s with Blood. |

Space gain divides the native disk allocation by the total host space used. The retained builds used LZMesh with 128 KiB blocks. Go and the fully compressed checkout used LZBitmap with 64 KiB blocks. These runs used different projects or compiler settings. A 4× gain on a Go cache says little about a whole drive.

Leave already compressed movies, photos and game packages on native storage. Small synthetic samples of H.264, JPEG, PNG and ZIP assets grew by 3.7–9.4% once the volume overhead was included. A [one-time APFS copy](bench/real/CACHE-TOOLS.md) can help with rarely changed caches. A packed file can expand on opening for write.

<details>
<summary>Rust and Blood implementation size, launch and heap allocations</summary>

| Measured build | Engine code | Test code | Functions | Decision points | App size | Launch | Idle RAM |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Rust | 390 lines | 299 lines | 13 | 76 | 7.10 MB | 201.8 ms | 109.4 MiB |
| Blood | 168 lines | 30 lines | 14 | 66 | 6.72 MB | 197.4 ms | 109.4 MiB |

Both engines share the Swift interface, C storage layer and Apple codecs. Decision points are syntax estimates. Sizes refer to the unzipped local benchmark apps. Launch and idle values are medians over six alternating rounds.

The two engines produced identical encoded sizes across 2,520 paired cases. With the reusable buffers used by the mounted helper, each engine made **zero measured heap calls after setup in 282,624 operations**. With fresh buffers for every request, Rust made 847,872 calls and Blood made 823,296. The counter covers the engine only.

</details>

[Download the offline HTML report](https://github.com/itzikiusa/smartdisk/releases/download/v0.2.0/SmartDisk-Live.html) to explore individual edits, storage projections, CPU, memory, codecs and recovery checks. The [benchmark methods](bench/profile/), [source measurements](bench/profile/results.json.gz) and [chart generator](bench/profile/charts.py) let you check the figures.

## Try it

Use Apple Silicon with macOS 26 or later to mount volumes. The preview runs on macOS 15 or later. These builds use Swift 6, the macOS SDK, Apple Compression, SQLite and either [Blood 0.0.26](https://github.com/anomalyco/blood/releases/tag/v0.0.26) or Rust 1.100.0. The build scripts use installed compilers. For Blood set `BLOOD` to the compiler path if needed. For Rust use the matching installed toolchain. The two apps share a disk format. Each has a separate preference domain.

```sh
./scripts/build-app.sh both
open .build/SmartDisk-Rust.app
# Or open .build/SmartDisk-Blood.app
```

To build only one variant, pass `rust` or `blood` in place of `both`. Development builds use ad hoc signatures. They have no installer, kernel extension, login item or privileged helper.

1. Open **Storage rules** to choose general file types and folder overrides. On macOS 27+, try the [developer cache preset](docs/RULES.md#start-with-the-developer-cache-preset) beside the app zips. Export existing rules before importing. The longest matching suffix wins within the deepest matching folder. [See the rules, file format and build examples](docs/RULES.md).
2. Select **Storage preview**, enable the extensions you want and choose a folder. **Estimate savings** reads the files and discards compressed samples. A list of matching paths and content hashes stays in memory for review. **Compare codecs** tests the same sample with every available codec. Change the block size to compare savings and processing speed on your Mac. Cancel any scan without changing the source.
3. Select **New volume** from a match or the sidebar. Enable the extension and choose the codec, block size, capacity, name and location. Choose **Create and mount**. For a 70 GB build start with 128 GiB or more of virtual capacity. Leave room for concurrent builds, replacements and worktrees.
4. Use **Show in Finder** or copy a build command. Choose **Build only**, **Downloads only** or **Both**. With Cargo 1.100.0, [**Cargo → Dependencies**](docs/CACHES.md#keep-a-frequently-linked-rust-package-on-native-apfs) keeps the active package on native APFS. A separate checkbox keeps that binary’s incremental compiler files there too. Turn on **Choose a mounted volume using storage rules** to select a cache at launch from your project path and a representative file suffix. Everything written on a volume uses that volume’s settings. No existing cache is migrated or removed.
5. For static files, return to **Storage preview** and choose **Review files**. Check the subset to copy to a matching volume. Copies keep the originals and use additional disk space. After ejecting, verifying and remounting, use **Compare existing copy** to check the file list and contents against the preview again. [Read the copy limitations](docs/RULES.md#copy-selected-files) for metadata, links, databases and interrupted copies.
6. Use **Refresh** for the actual backing allocation and remaining host space. Close active jobs and **Eject** before copying or moving the backing folder. The app can quit while the helper keeps serving the volume.
7. When ejected, **Verify** reads and checks the stored blocks. **Export recovery image** writes a new, plain APFS disk image after verification. This optional export needs extra space. Ordinary reads and writes never export the volume.

### Apple signing

For an Apple Developer ID build, use an existing, unlocked signing identity with its private key. Run `security find-identity -v -p codesigning` to see the identities available to your build process. Set `SMARTDISK_DEVELOPER_ID` to the exact **Developer ID Application** name or its certificate SHA-1 as listed. If necessary set `SMARTDISK_SIGN_KEYCHAIN` to an absolute path to a dedicated keychain. Run `./scripts/build-app.sh both` in that environment. No keychain search list or trust settings are changed.

The script signs both helpers first, then the enclosing app, with stable identifiers, the hardened runtime and an Apple timestamp. It checks each identifier, authority and team before installing into `.build/developer-id/`. Requesting Developer ID with an empty, missing or ambiguous identity fails the build. An ad hoc rebuild leaves that directory alone. This step contacts the timestamp service. [Apple notarization](https://developer.apple.com/documentation/security/notarizing-macos-software-before-distribution) is a separate submission for distribution. The script does not submit an app.

To package both builds locally, keep the same signing environment and run `./scripts/package-apps.sh "$HOME/Downloads/SmartDisk-local"` with a new folder name. The script verifies the signatures, archives and extracts both apps, compares the files and writes `BUILD.txt` and `SHA256SUMS`. It includes the [optional Python cache tools](bench/real/CACHE-TOOLS.md) in a separate zip for one-time APFS compression. Add `--with-report` to include a validated offline comparison when the measured executable hashes match the extracted apps. Run `shasum -a 256 -c SHA256SUMS` from that folder to check it later. Packaging never uploads an app.

### Selectable extensions

| Extension | CLI ID | Intended files | Default blocks | Sharing |
| --- | --- | --- | --- | --- |
| Development files | `development` | Source, settings, docs | 16 KiB LZBITMAP | Off |
| Dependencies and duplicated builds | `builds` | Cargo targets, Go caches, node_modules, compiled artifacts | 64 KiB LZBITMAP | Exact encoded blocks in one volume |
| Go caches | `go` | Shared Go module downloads and compiled packages | 64 KiB LZBITMAP | Within one volume |
| Rust caches | `rust` | Separate build directories per checkout, optional shared Cargo home | 64 KiB LZBITMAP | Within one volume |
| Databases and logs | `databases` | SQLite, dumps, logs, JSONL | 8 KiB LZ4 | Off |

All extensions start disabled. One volume uses one extension, set at creation. Disabling an extension excludes its files from previews and prevents the app from creating or remounting its volumes. You can still eject, verify and export existing volumes. Only the CLI’s explicit `run-build --saved` option reads the matching app’s settings.

**Deduplication runs by default** on Go, Rust and general builds volumes. Use a single volume across projects to reuse matching blocks. In **New volume** or **Storage rules**, choose Automatic, On or Off. Choose **Verify** after ejecting to see the number of reused blocks and the encoded payload bytes saved. [See the cache options and actual paths](docs/CACHES.md) before changing Cargo home.

The preview checks folder overrides, then general rules, then built-in extensions in the order databases, enabled language caches, general builds, development. Disabled Go or Rust extensions leave their previous generic builds classification in place. A disabled owner in an explicit rule excludes the file. A wildcard can classify an otherwise unrecognized file. Git metadata, SmartDisk backing folders, other filesystems, symlinks and dataless files are skipped. Hard links count once. The estimator treats files as independent byte streams and tracks up to two million unique build block hashes across policies. Placement, allocation units, metadata, clones, deletion history and database side files affect real disk use.

### Choose the storage settings

| Choice | Good starting point | Tradeoff |
| --- | --- | --- |
| Leave on native disk | Photos, videos, packed games or latency-sensitive writes | Excludes matches from preview and copy. A build rule that excludes its artifact stops the launcher. |
| Raw | Control for measuring volume overhead | No codec. Metadata still costs space. Holes and build sharing still work. |
| LZ4 | Frequently edited files | Fast compression. Usually needs more storage. |
| LZBitmap | General build caches | The default for builds. Check edit times when linking large binaries. |
| LZFSE | Less active files on earlier Macs | More time spent encoding. |
| LZMesh | Large build outputs on macOS 27 or later | Every Mac opening the volume needs macOS 27 or later. |
| LZRaven | Rarely changed, compressible data on macOS 27 or later | Slow writes. Requires macOS 27 or later even for recovery. |

Smaller blocks limit work when a write changes a few bytes. Larger blocks give a codec more context and can reduce bookkeeping. Exact repeated blocks can share storage inside a builds volume. Sharing depends on how APFS places the files. A rule change affects subsequent previews and build selection. Existing geometry stays fixed.

### Command line

Start from this repository after building the app. Set the two shell variables once. Choose a new folder on a local APFS drive. The example creates no changes to shell startup files.

```sh
bin="$PWD/.build/SmartDisk-Rust.app/Contents/MacOS"
tool="$bin/smartdisk-volume"
store="$HOME/SmartDisk Builds"
"$bin/smartdisk-inspect" ./Sources development builds databases
"$tool" create "$store" builds 256
"$tool" mount "$store"
```

From the root of a Rust project or Go module, run the relevant command.

```sh
"$tool" run "$store" -- cargo build
"$tool" run "$store" -- go build ./...
```

For rule-based selection, use one of these from the same project root. The example path chooses the volume. The helper never creates it.

```sh
"$tool" run-build --saved target/example.rlib --rust-caches build -- cargo build
"$tool" run-build --saved go-build/example.a --go-caches both -- go build ./...
```

`run` preserves the working directory, arguments and exit status. It sets `SMARTDISK_VOLUME` for every profile. On a general builds volume it also sets `CARGO_TARGET_DIR` and `CARGO_BUILD_BUILD_DIR` using separate subdirectories per working directory, and `GOCACHE` shared within that volume. On a Go volume it sets `GOCACHE` and `GOMODCACHE`. On a Rust volume it sets the two Cargo output directories. [Select the cache scope](docs/CACHES.md) to override these defaults. Source checkouts, downloaded dependencies, the Go executable and any paths overridden by tools may remain on the host. Run Cargo consistently from the same directory. The volume stays pinned for the command's lifetime if it keeps inherited descriptors open.

```sh
"$tool" status "$store"
"$tool" checkpoint "$store"
"$tool" eject "$store"
"$tool" verify "$store"
"$tool" compact "$store"
# Optional. Pick a new .raw file outside the backing folder.
"$tool" export "$store" "$HOME/SmartDisk Recovery.raw"
```

A checkpoint asks APFS to flush the volume, then commits and checkpoints the backing database. It exits with an error if the service recorded a failed request earlier in the session, even when this flush succeeds. Use it before relying on new files or measuring physical allocation. To compare settings on fresh volumes, append `--codec lz4|lzbitmap|lzfse|lzmesh|lzraven|raw`, `--block-kib 4|8|16|32|64|128` or `--dedup on|off` to the create command with one value for each option. Capacity ranges from 1 to 4096 GiB in the CLI.

## How it works

The SwiftUI app and command line share the same native volume helper. The Rust and Blood versions implement equivalent block reads, sparse writes, partial overwrites, compression and round-trip validation. Both use the same codecs, C storage layer and local transport. The two builds compare the impact of the block-engine language. They do not measure two independently implemented operating systems.

The helper exposes one virtual `disk.raw` file by NFSv3 over loopback. macOS attaches it as APFS under `Volume` in the private storage folder. A sparse empty image seeds a new volume and is removed before use. A read fetches only the relevant blocks, plus any operating-system read-ahead. A partial edit decodes its boundary blocks, changes the requested bytes and recompresses them. RAM holds working buffers, filesystem caches and the active data. The host holds a compressed SQLite block store and its journal files.

A zero block becomes a hole. An incompressible block stays raw. SmartDisk/3 compressed blocks carry the original data's SHA-256. Both engines decode and compare new records before storage and verify the checksum on every decode. The store verifies encoded bytes and slot bindings, checks the allocation map on open and keeps one allocation bit per logical slot. Independent full build blocks can compress concurrently. A single writer applies their results in order inside one request savepoint. Stable writes and commit barriers wait for SQLite with full synchronization. See the [recovery probe](bench/recovery/), [fault matrix](bench/iofault/) and [transport checks](bench/transport/).

When compression produces a new stream that fails its byte check, both engines discard the stream and store the original block with the usual storage checksum. The mounted helper counts these attempts in `metrics.encoding_fallbacks`. An existing compressed record that fails verification still prevents the read or partial edit. See the [build incident and regression checks](docs/INTEGRITY.md).

For reads spanning two or more blocks of at least 32 KiB, the helper can verify and decode up to four records at once. The owner checks the allocation map and slot binding and copies the records out of SQLite in order. Each worker verifies the stored payload and checks the entire decoded block before copying the requested bytes. The helper reuses its write buffers. A short read, verification pass or partial overwrite can still use the serial path. [Read measurements](bench/live_read/) compare mapped allocation, scattered access, repeated scans and a separate scan after remount.

Large writes use the same four workers for compression and the transport checksum. With deduplication enabled, a 2 MiB table in RAM suggests previous blocks. SmartDisk loads each candidate from the current image, validates it and compares every decoded byte before reusing it. A stale suggestion or a sampling collision can cause extra work. A damaged record causes an error. `metrics.reuse_checks` and `metrics.reused_blocks` count attempts and matches during this mount, including later rollbacks. Use offline **Verify** for actual savings. [See how the write options were compared](bench/relink/EXPERIMENTS.md).

### Limits and recovery

- Virtual capacity is a ceiling. Actual available storage depends on free host space. The store checks a reserve of 2 GiB or 5% of the host volume, whichever is smaller, before starting a batch. Other apps can still exhaust free space.
- Deleting a file frees space inside APFS. The block layer can retain the old sectors until APFS reuses them. **Compact** only reclaims unused SQLite pages. Repeated large replacements can grow the backing store even when the visible file sizes stay constant.
- Video, photos and game packages that are already compressed may grow slightly with metadata. No codec or deduplication ratio is guaranteed. There is no lossy conversion.
- Keep the backing folder private and local. Never edit the database, its side files, hidden transport or marker. Avoid syncing a live volume through a cloud drive. The format provides integrity checks, with no independent encryption layer.
- Close applications using the volume if eject reports busy. Retry Eject without forcing anything. After an I/O failure or unexpected shutdown, stop using the volume. Once ejected, copy the **entire** backing folder, including journals and hidden files, **before** Verify, Compact or Export.
- The status check leaves a pending journal in place. SQLite may recreate empty side files. A warning about absent journal data can reflect a normal checkpoint or lost data. A consistent older database can survive a missing WAL and pass verification. Compare recent work against an independent reference even if Verify succeeds.
- A killed helper cannot resume an existing live mount. A hard network mount can stall applications. Do not kill the helper or remove the mount directory. If it has already died, stop using the volume and restart macOS, then verify before mounting. Never treat a successful check as proof that every recent write reached storage.
- The tests exercise process interruptions, corrupted records, I/O failures and round trips. They do not certify recovery from physical power loss, lost journal files or kernel crashes. Keep irreplaceable originals and live production databases elsewhere.

## Test and compare

```sh
./scripts/check.sh
./scripts/check.sh --mounted --stress
python3 -B bench/compare.py --scratch "$TMPDIR" \
  --blood .build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume \
  --rust .build/SmartDisk-Rust.app/Contents/MacOS/smartdisk-volume \
  --rounds 6 --edits 8 > .build/comparison.json
```

The first command runs offline checks. The second also creates disposable mounted images and runs the extended fault matrix. The paired compiler benchmark needs Go and locally cached [locked Rust dependencies](bench/builds/fixtures/Cargo.medium.lock). See the [compiler fixture](bench/builds/), [real project](bench/real/), [data workloads](bench/data/), [engine timings](bench/engines/), [allocation probe](bench/allocations/), [corpus comparison](bench/corpus/), [file integrity](bench/integrity/FILES.md), [SQLite crash tests](bench/transactions/) and [engine handoffs](bench/interop/).

### Add an extension

Implement `StorageExtension` from `SmartDiskKit` as a separate Swift package target. Give it a stable ID, display text, path matcher, codec, block size and optional block sharing. Assign a unique nonzero persistent volume number to make it mountable. Add it to `Package.swift` and register it in `Registry.standard` in priority order. Test overlaps and disabled behavior. Existing volume numbers must keep their meaning. Extensions compile into the app.
