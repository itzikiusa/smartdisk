# SmartDisk

SmartDisk is a local macOS storage experiment. The first app previews how much space your files could take after compression. It reads a folder you choose, compresses blocks in memory and discards them. Your original files stay in place.

Our goals are **2× effective storage** on developer workloads and **at most 5% additional time** on everyday builds. Both need testing on a mounted filesystem. A preview cannot establish either result.

## Run on a Mac

Requires macOS 14 or later and Swift 6. No external packages, account or kernel extension required.

```sh
./scripts/build-app.sh
open .build/SmartDisk.app
```

Choose a folder, switch on any combination of extensions and click **Estimate savings**. All start off. The app remembers your choices locally. Scans run on demand and can be cancelled.

| Extension | ID | Files | Preview method |
| --- | --- | --- | --- |
| Development files | `development` | Source, project settings, documentation | LZFSE |
| Dependencies and duplicated builds | `builds` | Cargo targets, Go build and module caches, node_modules, compiled artifacts | LZ4 with identical blocks counted once |
| Databases and logs | `databases` | SQLite, dumps, log files and JSONL | LZFSE |

To include multiple worktrees in the duplicate estimate choose a common parent. The inspector walks directory metadata to classify files. Each file has one owner, with databases and logs first, then builds, then development. Switching off an owner excludes its files even if another rule would match. Unrecognized files are ignored.

## Command line

```sh
swift run -j 4 smartdisk-inspect ./Sources development
swift run -j 4 smartdisk-inspect "$HOME/go/pkg/mod" builds
swift run -j 4 smartdisk-inspect ./my-workspace development builds databases
swift test -j 4
```

The JSON report gives byte counts. `logical` is the sum of file lengths, `payload` is the estimated stored content and `repeated` is the logical size of repeated build blocks already excluded from payload. Do not subtract repeats twice. The scan stores no filenames or file contents in the report.

- Blocks are 128 KiB or smaller. The encoder keeps the original bytes if a compressed block would be larger.
- The builds extension compares SHA-256 digests within this scan. Its in-memory index holds up to two million distinct blocks. The report flags when tracking is limited.
- Hard links are counted once. APFS clones, existing filesystem compression, allocation units, sparse holes, headers and indexes can all affect actual disk usage. A file with a small estimated payload might already occupy less physical space.
- The scan skips symbolic links, Git metadata, other devices and dataless files. Unreadable entries and files detected changing while read are skipped. Use a database snapshot for repeatable estimates. A scan is not a consistent backup.
- The app does not mount a volume or change how applications write files.

## Add an extension

Each built-in is a separate Swift package target. Implement `StorageExtension` from `SmartDiskKit` with a stable ID, display text, path matcher, codec and optional block sharing. Add the target to `Package.swift` and register it in `Registry.standard` in priority order. Both clients discover it from that list. Test ownership overlaps and disabled behavior. Extensions compile into the app. It does not load third-party binaries at runtime.

## Storage experiment

`BlockStore` is an internal prototype for inline writes, exercised in temporary directories by `swift test --filter BlockStoreTests`. Each slot holds one versioned record with a codec identifier, logical length, encoded bytes and a checksum. A reader can retrieve one slot without expanding its neighbors. Tests reopen the data and check that a one-byte edit replaces only the affected record.

The experiment uses one file per block for inspection. The app never writes to it. A production volume still needs a space-efficient index, durable transactions, recovery testing and a macOS filesystem adapter. The performance gate should compare fresh builds, edits, warm rebuilds and worktree switches with ordinary APFS, including all write costs.
