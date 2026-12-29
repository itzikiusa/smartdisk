# Paired Blood and Rust block benchmark

This macOS benchmark isolates the block engine and Apple's compression routines. Both implementations receive identical C callbacks that copy block payloads in memory. There is no volume mount or database. Times exclude APFS, SQLite, transport, persistent storage and build tools. Use the mounted workload benchmarks to judge day-to-day performance.

## Run

From the repository root, build both optimized archives and run a small verification pass.

```sh
scripts/build-blood.sh --test
scripts/build-rust.sh --test
python3 bench/engines/run.py --smoke
```

A focused comparison on LZ4 and an existing local executable can use the following command. Change the sample path to select another file.

```sh
python3 bench/engines/run.py --codecs lz4 --payloads file \
    --file .build/SmartDisk-Blood.app/Contents/MacOS/SmartDisk --include-rounds > engine-binary.jsonl
```

For a complete synthetic sweep, run the script without options. The default matrix has 672 cases and runs 5,376 short, sequential child processes. Keep the machine otherwise idle. Use an even number of rounds so each engine goes first equally often. Build both archives from the same revision and keep the toolchains, power conditions and input fixed for comparable runs.

| Option | Default | Purpose |
| --- | --- | --- |
| `--blocks` | `8,16,32` | Block sizes in KiB. Powers of two from 4 to 128 are supported. |
| `--codecs` | All available | `raw,lz4,lzfse,lzbitmap` plus `lzmesh,lzraven` on macOS 27 or later. The full LZRaven sweep takes considerably longer. |
| `--buffers` | `both` | `request` uses engine-owned scratch space per call. `reuse` uses the shared host allocation created before timing. Both libraries need both entry points. |
| `--payloads` | `compressible,duplicate,entropy,zero` | Fixed-width structured records, repeated copies of one random 4 KiB page, pseudo-random data and zeros. Supplying `--file` adds `file` to this default. |
| `--file` | omitted | Capture a regular file once, in memory, and send the same bytes to every file trial over stdin. JSON contains counts and timings only. |
| `--workloads` | all seven | Comma-separated names from the table below. |
| `--mib` | 4 | Synthetic image size or maximum file prefix, 1–64 MiB. File inputs round down to a multiple of 128 KiB and must have at least 128 KiB. |
| `--seed` | 7291 | Unsigned decimal 64-bit seed for the data and operation streams. |
| `--ops` | 128 | Timed calls per process, from 1 to 1,024. Increase this for short operations. |
| `--rounds` | 4 | Process pairs per workload. |
| `--include-rounds` | off | Keep per-process times, RSS and pair order alongside the summaries. |
| `--smoke` | off | Set defaults to 16 KiB blocks, LZ4, 1 MiB, 16 calls and 2 rounds. Explicit options still apply. |

## Workloads

| Names | Access pattern |
| --- | --- |
| `seq_read`, `seq_write` | Aligned 128 KiB calls cycling over the whole image. Writes rotate their source region on each pass. |
| `random_read`, `random_write` | One full, randomly selected aligned block per call. |
| `partial_write` | Unaligned 4 KiB updates alternating between two adjacent blocks and a single block. At a 4 KiB block size all updates cross a boundary. An image with a single slot always uses in-block updates. |
| `hot_read`, `hot_write` | Page-aligned 4 KiB requests confined to the first 128 KiB. Writes take source pages from the entire input. |

The runner compiles one C object with Clang at `-O3` and links two separate executables against `.build/{blood,rust}/libsmartblocks.a`. Each process receives an identical numeric configuration for a given case. One seeded stream generates data and another selects read and write ranges. The harness prepares a flat expected image, loads the backend, warms up to eight requests, and restores the original content before timed writes.

The measured loop includes API dispatch, codec work, the in-memory callbacks, timing probes and return checks. It excludes process startup, input preparation, expected-image construction, warm-up and verification. The engine's own write-time round-trip guard remains active in both implementations.

After timing, every read result is compared byte-for-byte with the independent model. The harness rereads the entire final image and checks every stored block. It calculates the expected stored length directly with Apple Compression, includes the SmartDisk/3 32-byte checksum, compares raw data and independently verifies the checksum and decodes compressed payloads with a spare output byte. Both engines and every round must agree on the encoded footprint.

## Interpreting JSON Lines

Require a zero process exit status and a final `summary` record with zero failures. A failed engine or inconsistent footprint removes the summary metrics for the entire affected workload. The errors array gives the round, engine and failure category. A partial stream has no valid final summary.

- `image_bytes` is logical volume size. `encoded_bytes` adds the final stored payload lengths across all slots. It excludes metadata and sharing. Identical blocks count separately. An all-zero image uses holes and can have zero payload bytes.
- `timed_bytes` counts logical request bytes including repeated reads and writes. `mib_s` divides that amount by the timed loop's wall duration for each sample.
- Engine fields are medians across processes. Each process reports the median and nearest-rank 95th percentile of its individual request times. The reported `p50_us` and `p95_us` summarize those per-process values. `cpu_ms` uses the sum of the user and system time deltas within each process.
- `peak_rss_bytes` is the median Darwin process high-water mark captured at the end of the measured loop. `max_peak_rss_bytes` is its maximum. Both include process startup, populated fixtures, the reference array, warm-up and separate output buffers for each read. Compare the two engines within a matching case. Read buffer size grows with `--ops`.
- `blood_vs_rust_pct` gives the median of the per-pair percentages `100 × (Blood / Rust − 1)`. A positive wall percentage means Blood took longer. A zero Rust baseline produces null. Use the raw pairs to inspect run-to-run variation before interpreting small differences.
