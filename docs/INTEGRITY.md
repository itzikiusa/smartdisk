# Integrity and the failed Rust build

Start with disposable caches. Keep independent backups of anything you cannot rebuild. Keep the old files when testing a copy, and compare them again after a clean eject and remount. A visible file, a successful compiler exit and a consistent block database can all coexist with a missed write.

## What happened

A Cargo 1.100.0 experiment on Apple Silicon and macOS 27.3 rebuilt an executable into a disposable APFS volume. The trial used the Rust engine, LZMesh, 128 KiB blocks and sharing. The experimental changed-range launcher detected different bytes in the internal and public executables while the volume was mounted. The helper reported a storage error on eject. This trial was excluded from performance results.

We preserved the original image and verified a clone. The block database passed its offline integrity checks. We exported the clone to a raw image, opened that image read-only using macOS and compared both executables. At that point they matched each other, and **both failed signature verification**. An independent comparison against the linker's signed page hashes found one interval containing 195 consecutive 4 KiB pages, or 798,720 bytes. The interval began at file offset 291,504,128 and ended exactly on a 1 MiB virtual disk request boundary.

We regenerated the executable into isolated native storage and matched all 195 pages against the original signature's hashes. This let us replay the correct data for the affected part of the request. A standalone call to Apple Compression produced a 49,133-byte LZMesh stream from one 131,072-byte input. Its decoder returned zero on all eight attempts with different source alignments and both supplied and system-managed scratch buffers. The original engine treated a failed round trip as a rejected write. The store rolled the request back. Its checks then covered the bytes that remained. The failing run did not record the exact initial errno or a full transport trace.

## What changed

1. **New data.** A compressed candidate must decode to exactly one block, identical to the original. If verification fails, Rust and Blood each send the original bytes to the host for checksummed raw storage. A failure storing those bytes still fails the entire request. Incompressible data uses normal raw storage. Both paths are already part of the SmartDisk/3 format.
2. **Existing data.** A read or partial overwrite still checks the stored payload, its slot and the fully decoded bytes. It stops on any mismatch. The fallback cannot substitute data for a failed load.
3. **Error reporting.** The helper retains the first failed operation, byte interval, stage and applicable SQLite result. A public checkpoint reports the earlier failure even if it can flush the remaining writes. The built-in Cargo package command checkpoints before accepting its output. Eject can still attempt an orderly detach and leaves the recovery marker on a storage failure.
4. **Independent verification.** The changed-range experiment compares the staged executable again after sync, retains a digest from the native link and checks subsequent output against it. The whole-command comparison verifies the executable signature before running it on Apple Silicon. This linker signature checks the build artifact. App distribution signing is a separate step.

## Evidence and reproduction

The affected 1 MiB request passed 16 direct store replays, covering Rust and Blood, sharing on and off, parallel and sequential writes, a one-byte merge and a 1 KiB merge. Each replay required at least one fallback, a checkpoint, close, reopen, full image verification and equality of every requested byte. Private source code and compiled blocks stay out of the repository.

On an isolated clone of the failed image, we verified that the stored request still matched the old bytes. We replayed the reconstructed request through the fixed Rust engine. It rejected one encoding, kept the original data and passed full verification on reopen. Blood exported that clone. We attached the export read-only and found both 821,622,912-byte executables identical. All 199,037 signed pages in each matched, and both passed `codesign --verify --strict` without re-signing. Every byte outside the affected interval, including both original signatures, remained unchanged. This was a controlled reconstruction with an independent source for the missing data. SmartDisk cannot reconstruct arbitrary missing writes from checksums.

We also wrote the troublesome 128 KiB block through mounted APFS at all 32 page alignments, repeated four times. Each volume was ejected and verified, mounted using the other engine for 128 one-byte edits, then returned to the first engine. Both starting engines passed with sharing on and off. All 512 edits matched on the final mount. The helpers recorded 32 rejected encodings across the 12 mounts in the initial test.

We repeated the same trial after enabling verified reuse during writes. All 512 edits again matched after 12 mounts. The two shared stores recorded five rejections each and the unshared stores eight each, for 26 in total. Reusing an existing verified block can skip another encode attempt. The counter tracks discarded encodings, and the independent file comparison checks what readers actually receive.

To exercise another known input with the [mounted replay](../bench/recovery/replay.py), set `FILE` to a local file containing that block and `OFFSET` to its byte offset. Set `SCRATCH` to a private APFS folder. The script creates new disposable volumes. It writes no input bytes to its JSON report. Omit `--expect-fallback` to verify bytes without requiring the same behavior from a newer codec.

```sh
python3 -B bench/recovery/replay.py \
  --rust "$PWD/.build/SmartDisk-Rust.app/Contents/MacOS/smartdisk-volume" \
  --blood "$PWD/.build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume" \
  --scratch "$SCRATCH" --input "$FILE" --offset "$OFFSET" --expect-fallback
```

The repeatable regression suite uses generated bytes and deliberately rejects verification decodes. It does not depend on the system codec continuing to exhibit the same behavior.

```sh
for engine in rust blood
do
  "scripts/build-$engine.sh" --test
  SMARTDISK_ENGINE=$engine bench/recovery/run.sh
done
python3 -B bench/ejection/run.py
python3 -B -m unittest discover -s bench/deltalink
```

The [engine tests](../Blood/tests/abi.c) inject wrong bytes, truncated output, excess output and failed decodes into both new candidates and old records. The [database probe](../bench/recovery/fallback.c) also rejects a raw fallback after other blocks in the same request have changed. All prior committed bytes must survive reopening. The [ejection simulation](../bench/ejection/) checks the error response without mounting an image.

## Interpreting a warning

Use **Refresh** on a mounted volume to check the latest status. If a compression check rejected a stream and the session has no storage errors, **Volume usage** reports how many writes kept their original bytes. A storage error takes precedence. The app also shows an error if a helper reports a nonzero error count without an explanation.

Check the mounted helper's `status` output. `metrics.encoding_fallbacks` counts attempts to keep original data after a rejected candidate, including attempts in a later rolled-back request. Check `metrics.errors` and `storage_error` for actual failures. Counters describe this helper session. A byte offset addresses the virtual disk and can include metadata or several files.

If a storage operation fails, stop writing. Close applications, eject without force, and preserve a copy of the whole backing folder including hidden files and journals before verification or export. Compare recent work against an independent source. Rebuild disposable caches in a fresh location when in doubt. Physical power loss, lost journals, external changes and live helper crashes remain risks.
