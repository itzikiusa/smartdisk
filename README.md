# SmartDisk

SmartDisk is an experimental Mac app for keeping developer files compressed **while you use them**. It creates a separate, writable APFS volume. Finder, compilers and databases see ordinary files there. You choose which volumes to create and which commands use them. Existing folders and system settings stay in place.

Start with a disposable build cache. Keep the original source and independent backups on a different volume. The goal is twice the effective space with less than 5% extra build time. The outcome depends heavily on the workload. Repeatedly linking a very large executable or waiting for database syncs can cost substantially more.

## Try it

Use Apple Silicon with macOS 26 or later to mount volumes. The preview runs on macOS 15 or later. These builds use Swift 6, the macOS SDK, Apple Compression, SQLite and either [Blood 0.0.26](https://github.com/anomalyco/blood/releases/tag/v0.0.26) or Rust 1.100.0. The build scripts use installed compilers. For Blood set `BLOOD` to the compiler path if needed. For Rust use the matching installed toolchain. The two apps share a disk format. Each has a separate preference domain.

```sh
./scripts/build-app.sh both
open .build/SmartDisk-Rust.app
# Or open .build/SmartDisk-Blood.app
```

To build only one variant, pass `rust` or `blood` in place of `both`. Development builds use ad hoc signatures. They have no installer, kernel extension, login item or privileged helper.

1. Select **Storage preview**, enable the extensions you want and choose a folder. **Estimate savings** reads the files and discards the compressed samples. You can cancel the scan.
2. Select **New volume**, choose an extension, enable it, choose the size, name and location, then select **Create and mount**. For a 70 GB build start with 128 GiB or more of virtual capacity. Leave room for concurrent builds, replacements and worktrees.
3. Use **Show in Finder** or copy a build command. Files created under the mounted folder use the chosen policy, including unrecognized file types. No preexisting cache is migrated or removed.
4. Use **Refresh** for the actual backing allocation and remaining host space. Close active jobs and **Eject** before copying or moving the backing folder. The app can quit while the helper keeps serving the volume.
5. When ejected, **Verify** reads and checks the stored blocks. **Export recovery image** writes a new, plain APFS disk image after verification. This optional export needs extra space. Ordinary reads and writes never export the volume.

### Apple signing

For an Apple Developer ID build, use an existing, unlocked signing identity with its private key. Run `security find-identity -v -p codesigning` to see the identities available to your build process. Set `SMARTDISK_DEVELOPER_ID` to the exact **Developer ID Application** name or its certificate SHA-1 as listed. If necessary set `SMARTDISK_SIGN_KEYCHAIN` to an absolute path to a dedicated keychain. Run `./scripts/build-app.sh both` in that environment. No keychain search list or trust settings are changed.

The script signs both helpers first, then the enclosing app, with stable identifiers, the hardened runtime and an Apple timestamp. It checks each identifier, authority and team before installing into `.build/developer-id/`. Requesting Developer ID with an empty, missing or ambiguous identity fails the build. An ad hoc rebuild leaves that directory alone. This step contacts the timestamp service. [Apple notarization](https://developer.apple.com/documentation/security/notarizing-macos-software-before-distribution) is a separate submission for distribution. The script does not submit an app.

### Selectable extensions

| Extension | CLI ID | Intended files | Default blocks | Sharing |
| --- | --- | --- | --- | --- |
| Development files | `development` | Source, settings, docs | 16 KiB LZBITMAP | Off |
| Dependencies and duplicated builds | `builds` | Cargo targets, Go caches, node_modules, compiled artifacts | 64 KiB LZBITMAP | Exact encoded blocks in one volume |
| Databases and logs | `databases` | SQLite, dumps, logs, JSONL | 8 KiB LZ4 | Off |

All extensions start disabled. One volume uses one extension, set at creation. Disabling an extension excludes its files from previews and prevents the app from creating or remounting its volumes. You can still eject, verify and export existing volumes. The CLI explicitly selects a profile. It does not read app preferences.

The preview classifies each path once, in the order databases, builds, development. A disabled owner excludes its files, even if another rule matches. Unrecognized files, Git metadata, other filesystems, symlinks and dataless files are skipped. Hard links count once. The estimator treats files as independent byte streams and tracks up to two million unique build block hashes. Placement, allocation units, metadata, clones, deletion history and database side files affect real disk use. The estimate cannot predict all of them.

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

`run` preserves the working directory, arguments and exit status. It sets `SMARTDISK_VOLUME` for every profile. On a builds volume it also sets `CARGO_TARGET_DIR` and `CARGO_BUILD_BUILD_DIR` using separate subdirectories per working directory, and `GOCACHE` shared within that volume. The source checkout, downloaded dependencies, Go executable and any paths overridden by tools may remain on the host. Run Cargo consistently from the same directory. The volume stays pinned for the command's lifetime if it keeps inherited descriptors open.

```sh
"$tool" status "$store"
"$tool" checkpoint "$store"
"$tool" eject "$store"
"$tool" verify "$store"
"$tool" compact "$store"
# Optional. Pick a new .raw file outside the backing folder.
"$tool" export "$store" "$HOME/SmartDisk Recovery.raw"
```

A checkpoint asks APFS to flush the volume, then commits and checkpoints the backing database. Use this before measuring physical allocation. To compare settings on fresh volumes, append `--codec lz4|lzbitmap|lzfse|raw` or `--block-kib 4|8|16|32|64|128` to the create command with one value for each option. Capacity ranges from 1 to 4096 GiB in the CLI.

## How it works

The SwiftUI app and command line share the same native volume helper. The Rust and Blood versions implement equivalent block reads, sparse writes, partial overwrites, compression and round-trip validation. Both use the same codecs, C storage layer and local transport. The two builds compare the impact of the block-engine language. They do not measure two independently implemented operating systems.

The helper exposes one virtual `disk.raw` file by NFSv3 over loopback. macOS attaches it as APFS under `Volume` in the private storage folder. A sparse empty image seeds a new volume and is removed before use. A read fetches only the relevant blocks, plus any operating-system read-ahead. A partial edit decodes its boundary blocks, changes the requested bytes and recompresses them. RAM holds working buffers, filesystem caches and the active data. The host holds a compressed SQLite block store and its journal files.

A zero block becomes a hole. An incompressible block stays raw. SmartDisk/3 compressed blocks carry the original data's SHA-256. Both engines decode and compare new records before storage and verify the checksum on every decode. The store verifies encoded bytes and slot bindings, checks the allocation map on open and keeps one allocation bit per logical slot. Independent full build blocks can compress concurrently. A single writer applies their results in order inside one request savepoint. Stable writes and commit barriers wait for SQLite with full synchronization. See the [recovery probe](bench/recovery/), [fault matrix](bench/iofault/) and [transport checks](bench/transport/).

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
