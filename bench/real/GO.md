# Go standard library and toolchain

The Go build cache varies with compiler version, operating system and build flags. To compare engines on a known cache, build the standard library, Go driver, formatter, compiler and linker from the installed Go sources. The test uses new homes, empty caches, a private temporary directory and local tools. It disables cgo, the module proxy and workspace discovery. Each run uses four jobs by default.

```sh
python3 -B bench/real/go_cache.py \
  --rust .build/SmartDisk-Rust.app/Contents/MacOS/smartdisk-volume \
  --blood .build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume \
  --scratch "$TMPDIR" --jobs 4 --rounds 6 > go-tools.json
```

Choose three rounds for one balanced rotation or six for all orders. Each round compares Go on native APFS against both helpers using the Go extension with `--go-caches build`. The harness checks the resolved cache locations. The two mounted cases each create a new 2 GiB volume using LZBitmap at 64 KiB with deduplication enabled.

The first command must invoke the compiler for more than 100 packages. The next three builds must run without compiling any packages. The harness counts compiler invocations from `go build -x`. It also rebuilds the formatter executable using that cache, checks its signature on Apple Silicon and uses it to format known source. The executable stays on native storage for all cases.

The harness hashes every path, mode and file in the build cache. It checks the same inventory after eject, offline verification and remount. Native APFS repeats the inventory in place. All three cases must reuse the cache again and pass the formatter probe. The timed builds include the helper's command launch on compressed volumes. The probes, checkpoint, hash passes and volume lifecycle are separate.

Each sample measures a new cache. Ratios compare the median clone-adjusted native file allocation to the median whole store at checkpoint. The comparison omits the private home, temporary compiler files and formatter executable on all sides. Go module downloads and existing personal caches are outside this workload. See the [file-type study](../density/) for samples of existing module sources and downloads.

The first comparison uses the shipping Go preset. To test other policies, repeat with `--codec lzmesh --block-kib 128`, `--codec lzmesh --block-kib 128 --dedup off`, or another supported combination. Save each invocation to its own file. Three rounds balance position and six also reverse the order. Run one at a time. A new APFS control accompanies each choice. The report counts repeated blocks at the first offline verification. Differences in host allocation also reflect file layout and metadata.

Only numeric data, software versions and the cache tree digest enter the evidence file. Failed test directories are left for diagnosis. Confirm that all mounts and disk images are detached before handling a failed fixture.
