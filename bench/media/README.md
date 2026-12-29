# Synthetic media comparison

This optional macOS test measures the space cost of storing already encoded
files on Blood and Rust. It uses generated test patterns only. There is no
input path for photos, game installations or movie libraries.

Run the offline tests with Python 3.9 or later. These tests need neither
FFmpeg nor a mounted volume.

```sh
python3 -B -m unittest discover -s bench/media -v
```

For a measured comparison, build both SmartDisk variants and put FFmpeg
with the testsrc2 and noise filters plus libx264 or h264_videotoolbox on
PATH. Choose an existing local APFS scratch directory. From the repo root
run the following command.

```sh
python3 -B bench/media/run.py \
  --blood .build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume \
  --rust .build/SmartDisk-Rust.app/Contents/MacOS/smartdisk-volume \
  --scratch "$TMPDIR" --seed 1729 > media-results.json
```

Add `--quick` for a correctness smoke test. Fixed volume overhead dominates
the small samples. Use the full run for space measurements. The default
`--profile development` disables sharing of identical blocks. Use
`--profile builds` to include block sharing or `--profile databases` to
measure that profile. Every run records the actual profile, block size,
codec, sharing policy and both engine archive hashes.

## Workloads

| Case | Full run |
| --- | --- |
| H.264 | 1280×720 motion with seeded noise at 24 fps, encoded in five-second MP4 clips |
| PNG | 1024×768 noisy test frames, lossless RGB |
| JPEG | 1024×768 noisy test frames, MJPEG quality setting 2 |
| Deflated assets | A ZIP of 24 procedurally generated RGBA textures, shader source and a manifest |
| RGB | Eight unencoded 1024×768 RGB24 test frames with large flat areas and no added noise |

Full fixtures must each occupy 10–50 MiB of logical file data. Extra clips
or still frames are generated in whole batches to reach the target. The
same generated files go to native APFS and both engines. All lossy encoding
happens once during fixture preparation. SmartDisk must preserve every
encoded byte. The seed fixes the inputs to the generators. Different codec
versions and hardware encoders can produce different output across runs.
Check `ffmpeg`, `video_encoder` and `native.manifest_sha256` before
comparing reports.

These synthetic patterns do not estimate savings for a personal media
library or a particular game. Noise makes the encoded samples challenging
to compress. The unencoded control deliberately contains more repeated
content. It demonstrates a favorable case for compression. It cannot
isolate the effect of encoding alone.

## Reading the JSON

Each workload has a native copy and two fresh 2 GiB logical stores. The
first engine alternates between cases. The stores never share data. Copies
are ordinary byte streams in numbered files. The native copy is compared
byte for byte with the generated originals. Each engine must match every
file length and SHA-256 digest both at the first checkpoint and after a
clean eject, offline verification and remount. A second clean eject and
offline verification finish that store.

* `native.allocated_bytes` sums `st_blocks × 512` for the native files.
  It excludes the host filesystem's shared metadata.
* `checkpoint.physical_bytes` is the full backing allocation reported by
  SmartDisk, including its volume and storage overhead. The empty
  checkpoint is shown separately and is never subtracted.
* `checkpoint.saved_percent` is 100 × (native allocation − backing
  allocation) / native allocation. A negative value means SmartDisk used
  more space for this workload. The ratios also report logical and native
  bytes per physical byte.
* `offline_verify` and `final_verify` show the backing cost after each
  clean eject. Readback allocation inside the mounted APFS image is a
  separate measure. Stream timings include hashing and may hit caches.
  They do not measure playback speed or application latency.

Progress and the generated scratch path go to stderr. Treat a nonzero
exit or a report without `verified: true` as a failed comparison. Failures
retain the private scratch tree for inspection. The runner requests only
ordinary ejects. Successful cleanup first checks for outstanding mounts
and attached disk images.
