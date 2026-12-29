# Reading a live file on macOS

This probe measures backing allocation while a real file remains mapped and
records the cost of random accesses and full verified reads. Supply a stable,
downloaded regular file on native APFS, with no symlinks in its path. The
driver opens it read-only and keeps that descriptor for the trial. Only the
compiled reader runs. The payload copy has no execute permissions.

Build the reader in a private folder and run the tests. The environment
variable enables the native smoke test with a generated 1 MiB file. Omit the
variable to run just the three offline checks.

~~~sh
WORK=$(mktemp -d)
READER="$WORK/reader"
clang -O2 -Wall -Wextra -Werror bench/live_read/reader.c -o "$READER"
SMARTDISK_LIVE_READER="$READER" python3 -B -m unittest discover -s bench/live_read -v
~~~

Use an existing local APFS scratch directory. Give both trials the same
input (72 bytes to 4 GiB) and the same trusted reader. Keep the source stable
and reserve its size plus 2 GiB of free space. Alternate run order for
repeated comparisons.

~~~sh
python3 -B bench/live_read/run.py --scratch "$SCRATCH" --file "$ARTIFACT" \
  --reader "$READER" --independent-scan > native.json
python3 -B bench/live_read/run.py --scratch "$SCRATCH" --file "$ARTIFACT" \
  --reader "$READER" --independent-scan --tool "$HELPER" --codec lzmesh --block-kib 128 --dedup on > mounted.json
~~~

With --independent-scan the reader runs again after a separate reopen or
remount, just before final byte comparison. This time it maps and scans the
payload once with no preceding probes. The scan includes SHA-256 verification.
System and hardware caches may still contain data. Its allocation checkpoints
and resource costs are reported separately from the mixed read experiment.

The mounted trial creates a private 12 GiB logical builds volume. Both
trials stream fresh copies of the reader and payload, fsync them, close
the preparation directory and reopen it. SmartDisk also ejects, verifies
offline and remounts. The driver verifies the reader copy against the
trusted executable before launching it directly from the measured location.

## Reading the report

`before_mapping` is the baseline after reopening. The reader pauses at
each stage until the driver has obtained a checkpoint. Checkpoint time is
excluded from reader timings.

| Sample | Work |
| --- | --- |
| `mapped` | Open and map the payload read-only, before touching its data |
| `random` | Time 4,096 deterministic single-byte loads, sampling 16 KiB regions with replacement |
| `full` | Read and SHA-256 the entire mapping after the random probes |
| `repeat` | Read and SHA-256 it again on the same mapping |
| `random_repeat` | Repeat the same random accesses after both passes |
| `closed` | Unmap and close the payload. The driver waits for process exit before measuring allocation |

The first mounted read follows a remount. The native control reopens the
recently written copy. Neither trial flushes hardware or system caches.
The full read may already benefit from the random probes. A repeat measures
reuse under current memory pressure. Each latency includes the timer
overhead. The reader reports p50 and p95 in nanoseconds. Sequential MiB/s
includes SHA-256. A mapped region reserves virtual address space. No pages
are locked into RAM. SHA-256 updates process at most 1 MiB at a time.

- `physical_bytes` includes the entire SmartDisk backing store. Native
  measurements sum allocated blocks of the payload and reader copies.
  `growth_bytes` is relative to `before_mapping`. The payload-to-backing
  ratio uses the largest allocation **observed** at the five open checkpoints.
  Checkpoints can miss short-lived allocations between samples.
- `used_bytes` reflects the inner APFS volume. `after_eject_physical_bytes`
  is the offline verification measurement after the reader exits.
- Reader CPU covers each timed stage. Helper I/O and CPU counters cover
  intervals between checkpoints and include helper checkpoint activity.
  Each process reports its cumulative peak RSS. Helper
  `peak_rss_growth_bytes` is the increase from the post-remount baseline.
  Heap gauges record current values. These numbers exclude system-wide
  cache usage and cannot predict free RAM or swap use.
- The driver verifies both random samples and both full digests against
  the pinned source. A final reopen, including another remount on
  SmartDisk, compares both copies byte for byte. Mounted runs finish with
  clean eject and offline verification.

Use only results with exit status zero and `verified=true`. Each raw JSON record includes
the payload SHA-256 digest to match runs by content. Paths are excluded. The
aggregate report omits the digest. Keep stderr local for recovery. Failed runs retain the
private scratch fixture. Cleanup checks mount and image state before
removing successful fixtures.
