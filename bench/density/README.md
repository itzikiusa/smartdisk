# Read-only compression sweep

Measure the payload size and codec speed for an idle local directory on a Mac. This tool opens the selected files for reading, keeps buffers in memory and writes a JSON report to stdout. It creates no volume or temporary copies. Save the report outside the source tree.

From the repository root, set `TARGET` to a disposable build output directory.

```sh
python3 -B bench/density/run.py --source "$TARGET" > density.json
```

The default compares Apple's LZ4, LZBITMAP and LZFSE, plus LZMESH and LZRAVEN on macOS 27 or later. If the local Homebrew library at `/opt/homebrew/lib/libzstd.dylib` loads, levels 3 and 15 of Zstandard are also included. The default block sizes are 64, 128 and 1024 KiB. Explicitly requesting an unavailable algorithm fails. The default sweep lists missing optional algorithms in `unavailable`.

For a smaller selection or a complete scan with specific settings, use one of these commands.

```sh
python3 -B bench/density/run.py --source "$TARGET" --sample-mib 16 \
  --algorithms lz4 lzfse lzmesh lzraven --block-kib 128
python3 -B bench/density/run.py --source "$TARGET" --full \
  --algorithms lzfse zstd3 --block-kib 64 128 1024
```

## Results by file type

Set `SOURCE_TREE` to a trusted, extracted source archive. Use an idle build output directory and save the report outside both trees.

```sh
python3 -B bench/density/bytype.py --builds "$TARGET" --sources "$SOURCE_TREE" \
  --sample-mib 16 > types.json
```

Each group gets its own sampling budget. Build groups cover `.rlib`, `.rmeta`, suffixless executables, `.dylib`, `.a` and `.o` files. The source group combines `.rs`, `.swift` and `.ts`. The CLI omits empty build groups. The full comparison report requires all six. macOS 26 supports LZ4, LZBITMAP and LZFSE at 64 and 128 KiB. macOS 27 adds LZMESH and LZRAVEN.

Add `--go-cache "$GO_CACHE"` for a local Go build cache. The read-only scanner visits one hash bucket at a time, including action records, data records and cached executables. It checks metadata on two passes and rejects a changing cache. Keep Go builds idle during this scan. These measurements exclude filesystem and backing-store overhead.

### Optional dependency samples

Choose either or both of the dependency roots below. Supply the Go module directory reported by `go env GOMODCACHE` and a trusted, idle Cargo registry copy, such as the `cache/registry` directory from an isolated project benchmark. Keep the report outside all input directories.

```sh
python3 -B bench/density/bytype.py --builds "$TARGET" --sources "$SOURCE_TREE" \
  --go-modules "$GO_MODULES" --cargo-registry "$CARGO_REGISTRY" > types.json
```

Each option adds two independent groups. Each group receives up to 16 MiB by default. `--sample-mib` changes that budget for every group.

| Option | Unpacked source | Downloaded archive |
| --- | --- | --- |
| `--go-modules ROOT` | `.go` files in versioned `module@v…` directories outside `ROOT/cache` | `.zip` files beneath `ROOT/cache/download` |
| `--cargo-registry ROOT` | `.rs` files beneath `ROOT/src` | `.crate` files beneath `ROOT/cache` |

The scanner reads archives as stored, without extraction or package manager calls. It skips hidden entries, version control folders, configuration and credential names, linked files, placeholders and other devices. It never enters the Go `cache/vcs` tree or the Cargo index. Use trusted caches only because the scanner cannot detect secrets embedded in code or archives. A requested group with no eligible bytes, an invalid scope or a metadata change between its two passes invalidates the report. Omitting these options preserves the original groups.

Source and archive rows may cover different packages and file counts. The ratio divides sampled logical bytes by modeled payload bytes. ZIP and crate downloads already contain compressed data. A ratio near 1× means little further compression in the sample. These rows cannot predict space reclaimed from a complete cache. Use a mounted-volume trial to measure actual storage and build times.

## Sampling and validation

The [corpus selector](../corpus/records.py) orders regular files by path bytes, skips links, dataless entries, other devices and special files, and counts each inode once. It checks file identity and timestamps before and after reading. Keep the input idle throughout the sweep.

The files form a single logical stream with no separators or padding. The default divides its complete 1 MiB windows into 64 equal strata and takes one aligned window near each midpoint. Windows can span file boundaries. A source fitting in the sample budget is read in full. `--full` includes every eligible byte, including a short final block. Every algorithm sees the same input during a single pass. The JSON omits file names, source paths, contents and content hashes.

Each library encodes every block, including zeros, duplicates and incompressible data. A separate destination with one spare byte catches expanded output that would otherwise be truncated to the expected length. The harness requires the exact decoded length and compares every byte to the input before counting the block. Only use results with `verified: true` and exit status zero.

## Reading a result

Each entry of `rows` covers one algorithm and block size. The byte counts are a **lower bound on storage for this payload model**. A higher ratio means fewer payload bytes for the same logical data.

- `all_encoded_bytes` includes every codec stream, even those that would be discarded.
- Each nonzero block uses the smaller of its raw size and its compressed stream plus 32 digest bytes. Ties stay raw. `payload_bytes` equals `compressed_stream_bytes + digest_bytes + raw_bytes`.
- Zero blocks become holes. `zero_logical_bytes` counts the source zeros. `zero_saved_bytes` is the extra saving beyond storing those blocks with the same compression and raw fallback.
- `logical_per_payload_byte` counts compression and holes. `logical_per_unique_payload_byte` additionally models perfect sharing of repeated, aligned nonzero blocks. `unique_payload_bytes` equals `payload_bytes - dedup_saved_bytes`. Equal length and SHA-256 identify repeated blocks within this run only. An all-zero sample has zero payload bytes and null ratios.
- `encode` and `decode` report wall time, process CPU time and logical MiB per wall second. These timers include the Python-to-native call and exclude file reads, hashing, byte comparisons and accounting. Total times cover the entire sweep.
- `scratch` reports the Apple API's workspace sizes and the shared allocation for serial calls. For Zstandard it reports observed peak sizes of the retained compression and decompression contexts. These figures exclude the separate source, destination and validation buffers, the in-memory duplicate index and any hidden library allocations.

The model omits APFS placement, directories, metadata, indexes, allocation rounding and journals. Sampled duplicates count only when both occurrences appear in the sample. A full scan improves that estimate, though real volume boundaries can differ. Some codecs and 1 MiB blocks are experimental comparisons outside the mounted format. Use the [corpus benchmark](../corpus/) to measure complete backing storage and the [compiler benchmark](../builds/) for day-to-day build costs.

Run the small offline tests from the repository root.

```sh
python3 -B -m unittest discover -s bench/density -v
```
