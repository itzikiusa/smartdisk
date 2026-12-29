# Delta publication for Cargo

This experiment keeps Cargo's target, intermediate files and finished executable on the measured APFS volume. The linker and any strip pass write to temporary native storage. A [patch helper](../relink/patch.c) copies the first executable, then clones the last complete generation and writes just the changed ranges. It compares every staged byte with the new executable and syncs the result.

After sync, the wrapper reopens the native candidate and the staged output, compares them in 1 MiB chunks and computes SHA-256 from the native stream. Only matching bytes can be published. Each generation stores its native digest in private metadata. Both verification modes reread the internal and public files, compare them byte for byte and require a match against that digest, including when both paths refer to one inode. This catches identical damage to both outputs. A read immediately after sync can hit the filesystem cache, so the mounted trial also checks after eject and remount.

Use only an isolated, trusted checkout and the disposable scratch directories created by the [project runner](../real/README.md) or [developer launcher](../cargo_edits/). Nothing installs a wrapper into an existing Cargo home. The runner uses the `ottod` debug binary and the current `--emit=dep-info,link` syntax. Both wrappers pin the compiler output directory and accept the layouts observed with Cargo 1.99.1 (`debug/deps` with a filename hash) and 1.100.0 (`debug/build/<package>/<unit hash>/out`). Unsupported layouts, extra products and symlinks fail the trial.

## Running the experiment

Set `PATCH` to the absolute path of the trusted executable built from `bench/relink/patch.c`. Set `HELPER` to the release volume tool and `CARGO_BIN` to the installed Cargo executable beside rustc. Check a small disposable crate first.

```sh
python3 -B bench/real/delta.py --smoke --patch "$PATCH" \
  --tool "$HELPER" --scratch "$TMPDIR" --cargo "$CARGO_BIN"
```

The smoke test expects generations `[1, 1, 2, 2, 3, 3]` across the initial build, reuse, edit, deliberate error, correction and reuse. It expects `[3, 4, 4]` after remount. Each step verifies Cargo's freshness or diagnostic, the running executable's output and the identity and digest of the last successful generation.

Use the same project revision, toolchain, job count and incremental setting for every full trial. Omit `--tool` for a native APFS control using the same wrapper. Use [run.py](../real/run.py) for the ordinary native control.

```sh
python3 -B bench/real/delta.py --patch "$PATCH" --tool "$HELPER" \
  --repo "$PROJECT" --revision "$REVISION" --registry "$HOME/.cargo/registry" \
  --cargo "$CARGO_BIN" --scratch "$TMPDIR" --jobs 4 --edits 5
```

A mounted trial checks the whole tree across remount before allowing Cargo to touch it. It then checks reuse, makes one more tagged edit, requires exactly one publication, reuses it and restores the original source and executable. These extra samples have independent `reopen-*` phase names.

## Reading the measurements

- Each successful link has a `delta` record. The smoke report lists these under `publications`. A full report includes them in the corresponding Cargo samples. The generation number must advance exactly once per successful link.
- `stage_ns` measures the rustc command with its native temporary link. `patch_ns` includes the helper process, clone, input comparison, writes, verification and sync. The helper's `verify_ns` measures its pre-sync comparison. `post_sync_verify_ns` measures the wrapper's subsequent comparison and native digest calculation. `publish_ns` covers installing the private link and the hashed output up to the generation metadata write. These intervals fall inside the Cargo command. The independent `wrapper_verify_seconds` check runs after the timed Cargo command. Benchmark reports exclude native paths, contents and digests.
- `changed_bytes` counts bytes passed to successful writes. Shrinking a file can release space without writing bytes. Actual device traffic can include APFS metadata and other Cargo outputs. Use the mounted helper counters for total volume traffic.
- `native_peak_bytes` and `native_peak_allocated_bytes` are observed high-water marks for direct files in the per-link native directory, sampled roughly every 10 ms and again at process exit. Short-lived files can escape sampling. Other compiler temporary directories, source and registry files are outside this measurement. `native_final_bytes` must be zero.
- The private hard link preserves the previous generation when Cargo removes its hashed output. The wrapper atomically replaces the known hashed path after verification. Cargo alone manages the public executable. On a shared inode, `public_bytes` and `public_allocated_bytes` are zero. A distinct copy or clone has `same_inode=false`, and the fields report its logical and allocated sizes. Tree totals already include both inodes. APFS can share extents across different inodes, so use measured backing storage for actual consumption.
- Run `--verify` before Cargo. After a successful invocation use `--verify-cargo`. Cargo can replace its public clone during an unchanged build. This second mode permits recording the new identity only after the bytes match the native digest and the expected metadata matches. Failed builds use the strict check. The next build requires any existing public file to match its recorded identity. A generation without a valid native digest requires a fresh trial.
- On a post-sync mismatch the wrapper stops before replacing the previous generation. When it can confirm private ownership, it retains the failed stage under `.smartdisk-deltalink/failed-stage/` inside the measured intermediate directory and refuses to reuse the session. A later digest mismatch leaves the published files and recorded identity intact for inspection. Keep the failed workspace private. Do not execute its files or retry the trial in place.
- The executable, Cargo's public output and the generation metadata are separate filesystem updates. A process or power failure can interrupt this sequence. Retain any failed scratch tree for inspection and start a fresh trial. This experiment is unsuitable for an existing target directory.

Run the isolated contract tests without compiling Rust or mounting a volume.

```sh
python3 -B -m unittest discover -s bench/deltalink -v
```
