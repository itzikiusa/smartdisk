# Large artifact rewrite

See [the experiment guide](EXPERIMENTS.md) for transfer and journal settings, worker counts, checksum timing and the difference between an isolated rewrite and a compiler run.

Measure the I/O portion of replacing a large build artifact on macOS. The driver
copies ordinary bytes from one pinned, read-only file descriptor. It never starts
a compiler or executes the artifact. Use one stable local file (72 bytes to
4 GiB) with no symlinks in the path. Give the driver an existing APFS directory
with room for two generations plus at least 4 GiB of headroom. Use a trusted
SmartDisk volume helper for mounted runs.

~~~sh
python3 -B bench/relink/run.py --scratch "$SCRATCH" --file "$ARTIFACT" > native.json
python3 -B bench/relink/run.py --scratch "$SCRATCH" --file "$ARTIFACT" \
  --tool "$HELPER" --codec lzbitmap --block-kib 64 --dedup on --edits 5 > mounted.json
python3 -B -m unittest discover -s bench/relink -v
~~~

Keep the input fixed. Alternate native and mounted trials to reduce cache and
run-order bias. Each trial has a private directory and, if mounted, a fresh
12 GiB builds volume. Generation zero seeds the file. Each of the next 1–255
generations streams the source into a new file with a reusable 1 MiB buffer,
XORs bytes 64–71 with the generation number, flushes, calls fsync and atomically
replaces the prior file. Compare edits separately from the seed.

- Each sample's wall_ms covers write_ms (create, copy, marker and flush),
  fsync_ms and replace_ms (close, identity checks and rename). Process and
  completed child CPU times cover this same operation. Process peak RSS is
  cumulative. checkpoint_ms and checkpoint_usage measure the separate CLI call.
- The initial checkpoint establishes the baseline. Each mounted sample reports
  physical_bytes for the whole backing store, signed growth_bytes since the
  last checkpoint, and APFS used_bytes. The native control measures only the
  live file's allocated blocks. A run holds one live generation after each
  replacement. Compare its logical size to physical_bytes only once.
- metrics includes helper CPU and I/O deltas between checkpoints, along with
  current heap gauges and cumulative peak RSS. breakdown_ns.codec_dispatch
  subtracts storage saves and write-side fetches from encode_ns. backend adds
  read_ns, write_ns, commit_ns and checkpoint_ns, subtracting write_commit_ns
  to count nested commits once. This interval includes checkpoint work and
  possible background activity. It cannot be subtracted from wall_ms to
  estimate transport overhead. Older helpers omit timing counters, reported
  as timing_counters=false and breakdown_ns=null.

Helpers with the reuse index also report `reuse_checks` and `reused_blocks`.
Each candidate needs a complete byte match after checking the stored record.
Subtract successive counters to see how many compression calls an edit avoided.
The offline sharing report counts duplicate records still referenced on disk.

Only compare results with verified=true and exit status zero. The final file is
byte-checked in full. Mounted runs also eject, verify offline, remount, repeat
the full comparison, eject and verify offline again. Failures retain the private
fixture. Keep stderr local because it includes paths for recovery. JSON omits
source names, contents and content hashes by default. For a matched series,
pass the same `--expect-sha256` lowercase digest to every trial in the group.
This records the digest in JSON and checks the original bytes during each
readback, after the rewrite timers stop.
