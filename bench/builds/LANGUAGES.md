# Offline Go and Rust cache checks

This test compares two generated checkouts on ordinary local APFS with the same work on mounted SmartDisk volumes. It uses the packaged helper, real compilers and a local dependency per language. No existing project or download cache is an input.

Run on macOS with Python 3.9+, Go 1.20+, Git and a Rust installation with Cargo support for separate build and target directories. Choose an existing local APFS scratch directory outside any Cargo-configured tree. Use the matching packaged helper for each engine.

```sh
python3 -B bench/builds/languages.py \
  --tool .build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume \
  --scratch "$TMPDIR" --jobs 2 > languages.json
```

For the small synthetic checks without mounts, compilers or Git, run the following from the repository root.

```sh
python3 -B -m unittest discover -s bench/builds -p test_languages.py -v
```

## What runs

The script creates private 2 GiB sparse volumes for `go`, `rust` and legacy `builds`, each using LZBitmap, 64 KiB blocks and block sharing. Before timing, it checks 34 successful `run` and `run-build` selections including four folder overrides. It verifies that 42 invalid combinations fail before starting a child. Unselected cache environment variables must retain their previous values.

| Volume | Default | Explicit scope |
| --- | --- | --- |
| Go | Shared build and module caches | `--go-caches build`, `modules` or `both` |
| Rust | Separate target and intermediate directories per checkout | `--rust-caches build`, `home` or `both` |
| Builds | Go build cache and both per-checkout Rust output directories | Either language flag selects just those caches |

Both trials use both scopes. Checkout A invokes `run` directly. Checkout B uses a folder override through `run-build`. Native runs use equivalent cache paths and run the compilers directly. Go runs native first, Rust runs mounted first. The default job limit is two and the maximum is eight.

Each checkout gets a disposable home, temporary directory and clean environment. The harness resolves the installed toolchain without updating it. The generated Go module comes from a private `file://` proxy during `go mod tidy`. The Go checksum service is disabled only for this generated fixture. The Rust dependency comes from a local bare Git repository during `cargo fetch`, with Git restricted to file transport and crates.io replaced by an empty local directory. No personal Git, Cargo or Go configuration or credentials are required.

The test copies the generated lockfile to checkout B, renames the original dependency source out of reach **before any build** and disables further fetching. Both programs print a checkout-specific edit tag and the sum of bytes in the same embedded catalog. Every executable must return the expected output.

| Stage | Work |
| --- | --- |
| Fetched | Check downloaded bytes against the generator and record cache sizes |
| First | Build A cold, edit its main program, build again unchanged |
| Second | Resume A, switch to B, edit B, repeat B unchanged, switch back to A |
| Final | Rebuild both unchanged |

Each mounted build stage ends with a checkpoint, eject and offline volume verification. After each remount the test checks existing executables and dependency files before building again. These restarts preserve OS memory caches. There is no machine reboot.

## Reading the JSON

A successful run has `schema=1`, `verified=true`, a helper build identifier, toolchain versions, route counts and `languages.go` and `languages.rust`. Each language contains `native` and `mounted` results.

- `fetch` and `samples` report elapsed and child user/system CPU milliseconds. Mounted command times include launching the helper. Editing, output checks, cache inspection and mount operations are timed separately or excluded. Server CPU and I/O counters in `metrics` accumulate within each mount. Each verification includes the corresponding `initial_metrics`.
- `main_fresh` and `dependency_fresh` indicate that the compiler reused a package. Linking may still occur. Go uses verbose compilation output and checks the archive returned by `go list -export`. Cargo reports freshness in JSON. Go must reuse one compiled dependency across both checkouts. Rust must share downloaded source and produce two independent dependency archives.
- `reuse` requires three stable downloaded files to retain inode, size and SHA-256 content across ten builds and two restarts. The same checks cover compiled dependency archives once created. Paths, source text, inode numbers and hashes stay out of JSON.
- `checkpoints` count regular files and logical and stat-allocated bytes by cache. Hard links count once across all roots, in traversal order. Go executables stay outside the cache on both sides. Rust executables count in the target directories. Mounted `physical_bytes` measures the full host backing store including overhead.
- `verifications` report mount, eject and verify times. In each offline `sharing` result, `slots - objects` counts reused block references and `unshared_bytes - stored_bytes` measures the exact encoded payload bytes saved by block sharing across the volume. These savings are separate from compiler reuse. The payload count excludes backing-store overhead.

There is one ordered trial per side. The synthetic catalog, small dependency graph, OS cache warmth, runtime checks and fixed volume costs limit extrapolation to larger projects. Use this probe to establish reuse and correctness. Use the repeated build benchmarks for performance estimates.

Successful cleanup checks the private directory identity, mount table and attached images. It restores write permission only on the disposable native Go module directories. Failures return a nonzero status and a short JSON error. Diagnostics and the retained fixture location go to stderr. Keep stderr private and confirm all volumes are ejected before removing any retained fixture.
