# Go and Rust caches

SmartDisk has three extensions for builds. Choose **Go caches** for Go, **Rust caches** for Cargo, or **Dependencies and duplicated builds** to put both languages on one volume. Enable the extensions in **Storage preview** and create or mount a volume. **New volume** offers a codec and block size for each volume. Start with LZBitmap and 64 KiB.

## What is automatic?

Use the command shown in the mounted volume's details, from the project directory. Only that command and its children receive the selected environment variables. Existing caches stay where they are. An ordinary Terminal or IDE build keeps its usual settings unless you run it through the helper or configure its environment yourself.

* **Cache reuse** happens before any blocks need to be stored twice. Go projects can share one build cache and one module cache on the volume. Cargo can reuse one download cache. SmartDisk gives each working directory distinct Cargo output folders so two worktrees can build different versions.
* **Block deduplication** is on by default for these three kinds of volume. When two nonzero blocks have identical encoded contents, the store keeps one payload. Changing one reference leaves the other intact. A block aligned differently on disk, a rebuild with different paths or symbols, and even one changed byte can prevent a match. Zero blocks use no payload.
* **Compression** reduces individual payloads when the encoded block plus its checksum fits in less space. An incompressible block stays raw. The filesystem remains mounted for reads and writes.

Each volume is independent. To share blocks between projects, use the same volume. A cache that already contains only one copy of a dependency has no second copy to deduplicate. Source files and their compressed downloads usually have different bytes.

You can turn deduplication off for a volume in **New volume** or pass `--dedup off` when creating it. Sharing adds index lookups and metadata. If very few blocks repeat, those costs can exceed the space saved. Keep the codec and block size fixed when comparing two fresh volumes. An explicit folder rule can select a different sharing setting from the general rule.

## Choose the scope

| Choice | Build output on volume | Download cache on volume |
| --- | --- | --- |
| Go default or `--go-caches both` | One shared `GOCACHE` | One shared `GOMODCACHE` |
| `--go-caches build` | One shared `GOCACHE` | Unchanged |
| `--go-caches modules` | Unchanged | One shared `GOMODCACHE` |
| Rust default or `--rust-caches build` | Separate Cargo output and intermediate folders per checkout | Unchanged |
| `--rust-caches home` | Unchanged | One separate, shared Cargo home |
| `--rust-caches both` | Separate Cargo output and intermediate folders per checkout | One separate, shared Cargo home |
| `--rust-package-dir auto` | Intermediates except the selected package's unit directory | Unchanged |
| General builds default | Go build cache plus Cargo output and intermediates | Unchanged |

Each language option also works with a general builds volume. It affects only that language. Using a Go option on a Rust volume, a Rust option on a Go volume, or two options together stops the command before it runs. All commands also get `SMARTDISK_VOLUME`.

**Cargo home needs a deliberate choice.** Cargo stores its global settings, registry credentials, installed tools and download cache under [Cargo home](https://doc.rust-lang.org/cargo/guide/cargo-home.html). Selecting **Downloads only** or **Both** for Cargo sets `CARGO_HOME` to a separate directory on the volume. It starts empty. SmartDisk never copies your existing Cargo home. Review any registry replacements, proxies and private dependencies before using this mode. Keep global login and installation commands outside it. A fresh cache may require downloading dependencies once before an offline build works. Project configuration and other inherited environment variables can still apply.

## Examples

After building SmartDisk, use this setup from the repository root. Each create command needs a new, unused folder on a local APFS drive. Capacity is a virtual ceiling in GiB.

```sh
tool="$PWD/.build/SmartDisk-Rust.app/Contents/MacOS/smartdisk-volume"
go_store="$HOME/SmartDisk Go"
rust_store="$HOME/SmartDisk Rust"
"$tool" create "$go_store" go 128
"$tool" create "$rust_store" rust 256
"$tool" mount "$go_store"
"$tool" mount "$rust_store"
```

From a Go module, check the active paths, build, or choose to redirect only the downloaded modules.

```sh
"$tool" run "$go_store" -- go env GOCACHE GOMODCACHE
"$tool" run "$go_store" -- go build ./...
"$tool" run "$go_store" --go-caches modules -- go test ./...
```

From a Rust project, use just the output directories or opt into a separate Cargo home too.

```sh
"$tool" run "$rust_store" -- cargo build
"$tool" run "$rust_store" --rust-caches both -- cargo check
```

The Go paths are `go-build` for [compiled output](https://pkg.go.dev/cmd/go#hdr-Build_and_test_caching) and `go/pkg/mod` for the [module cache](https://go.dev/ref/mod#module-cache). The Rust paths are `cargo/<checkout-id>/target` and `cargo/<checkout-id>/intermediates` for [Cargo build directories](https://doc.rust-lang.org/cargo/reference/config.html#buildbuild-dir) and `cargo-home` for the optional shared home. Start Cargo from the same directory each time. An explicit target flag, external cache program, or custom output path can change where a tool writes.

To have [general rules and folder overrides](RULES.md) choose the mounted volume, use a representative file in the project. This selects a single volume for that invocation. The example paths need not exist.

```sh
"$tool" run-build --saved go-build/example.a --go-caches both -- go build ./...
"$tool" run-build --saved target/example.rlib --rust-caches build -- cargo build
```

## Keep a frequently linked Rust package on native APFS

Choose **Cargo → Dependencies** in the mounted volume, enter the package and optionally its binary name, and copy the command. Use this experimental placement with a trusted project, local dependencies, a lockfile, and **Cargo and rustc 1.100.0**. A large executable can be written more than once while linking and stripping. Leaving the active package on native storage avoids sending these writes through compression.

Run the command from the same project root on every build. Replace `my-app` with the actual names. For a folder override, use the second form.

```sh
"$tool" run "$rust_store" --rust-package-dir auto -- "$(rustup which cargo)" \
  build --offline --locked --package my-app --bin my-app --jobs 4
"$tool" run-build --saved target/example.rlib --rust-package-dir auto -- "$(rustup which cargo)" \
  build --offline --locked --package my-app --bin my-app --jobs 4
```

For repeated edits to the same binary, **Also keep this binary’s incremental cache on native APFS** is an additional choice. It switches the generated command to [Cargo’s single-target `rustc` command](https://doc.rust-lang.org/cargo/commands/cargo-rustc.html). The helper supplies the incremental directory to the final compiler invocation only. The binary’s dependency graph, query cache and incremental object files then live on the host. Other crates retain their own incremental directories on the mounted volume.

```sh
"$tool" run "$rust_store" --rust-package-dir auto -- "$(rustup which cargo)" \
  rustc --offline --locked --package my-app --bin my-app --jobs 4
```

Choose one of the two modes for routine work. Each has its own automatic directory pair. Switching starts a separate build the first time and leaves the earlier cache in place. For a manual path choose a new directory for each mode. Leave `CARGO_INCREMENTAL` unset or set it to `1` for the incremental option. The helper rejects extra compiler flags after the Cargo arguments.

The first run creates two dedicated folders. The helper launches Cargo directly, then flushes the compressed cache. Before it prints the verified native target path on stderr, it checks the folder pairing and output identities. It verifies that the internal and public binaries share an inode or a complete APFS data stream, or compares their contents byte for byte. A failed flush or verification makes the command fail even if Cargo succeeded. An older binary can survive a failed compile. Check the exit code before using a binary.

- **Native APFS** holds the public Cargo target and units with the selected package name. `auto` uses a private per-checkout directory in `~/Library/Caches`. You can instead supply an absolute path to a new directory under a user-owned parent on the same host drive as the store, outside the checkout and store.
- **SmartDisk** holds the other build intermediates. A private symlink redirects the one package directory. This relies on [Cargo's internal layout](https://doc.rust-lang.org/cargo/reference/build-cache.html), so the helper checks the toolchain before creating a session. Use `--rust-caches build` with other versions.
- **Space accounting** needs both locations. The app's volume usage, offline verification and exported image cover only the SmartDisk side. The [whole-command benchmark](../bench/real/COMMANDS.md) includes the retained native files and separately compares the two executable outputs.

Use simple ASCII package and binary names, the default debug layout, and an explicit job count from 1 to 8. The only additional supported flag is `--message-format=json`. Remove inherited target or build directory overrides, Rust flags and compiler wrappers from the command environment. The launcher checks directory ownership, identities, the managed link, the paired session files and the compiler configuration. A conflicting launch, changed configuration or incomplete session can stop a build. Keep the two folders for inspection and use a fresh native directory to start over. Avoid using `cargo clean` or an unrelated Cargo invocation on these output roots.

## Check the space saved

For an alternative that uses ordinary APFS and only compresses the initial cache, see the [optional native cache commands](../bench/real/CACHE-TOOLS.md). They leave existing folders in place. New writes can take up ordinary space. The mounted storage below continues compressing changed blocks.

Ordinary `run` and `run-build` commands hand control to the child process. Its exit status alone cannot tell you whether the filesystem had a deferred write error. Run `checkpoint` after a build to flush the backing store and check for prior failures. The package mode above already includes this step. Close active processes, eject and verify. Repeat for any other volume you mounted.

```sh
"$tool" checkpoint "$go_store"
"$tool" eject "$go_store"
"$tool" verify "$go_store"
"$tool" eject "$rust_store"
"$tool" verify "$rust_store"
```

The **Verify** result reports the number of reused blocks and the payload bytes saved by sharing. In the helper's JSON, subtract `sharing.objects` from `sharing.slots` for the number of extra references. Subtract `sharing.stored_bytes` from `sharing.unshared_bytes` for encoded bytes saved. The figure does not count empty blocks, cache hits that never created another file, APFS clones, filesystem bookkeeping or SQLite allocation. **On disk** and `physical_bytes` include the backing store's actual allocation. Adding the payload savings to that number would count savings twice.

There is no automatic migration or deletion. Populating a new cache can temporarily **increase** host usage while the old cache remains in place. Start with reproducible output and keep independent backups. [Review the recovery limits](../README.md#limits-and-recovery) before relying on a volume.
