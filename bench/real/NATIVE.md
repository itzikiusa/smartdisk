# One-time cache compression on APFS

A separate Mac experiment measures an existing cache compressed once at rest. The two mounted SmartDisk engines keep handling later writes. The experiment instead asks the system copier to compress eligible files once. A new output or a file opened for writing can occupy ordinary storage. The [macOS ditto manual](https://man.freebsd.org/cgi/man.cgi?manpath=macOS+13.6.5&query=ditto&sektion=1) describes this facility for installing and backing up system files. This experiment uses private, disposable, rebuildable outputs. It makes no system settings change.

## Reproduce

The [cache tools guide](CACHE-TOOLS.md) describes how to start a new Rust cache or try a separate Go copy. In a checkout of this repository, set `tools` to the absolute path of `bench/real`.

### Try a separate copy

Use the optional command on a trusted, idle, **rebuildable cache**. Close any compilers and editors using it. Supply an existing source folder and a new folder name on the same local APFS drive. The destination parent must belong to your account and disallow group and world writes. Use absolute paths without symlinks. Leave room for a second copy plus 2 GiB. This command needs Python 3.9 or later on a Mac with command line tools.

```sh
source_cache=$(go env GOCACHE)
new_cache="$HOME/Library/Caches/Go-Test-Copy"
python3 -I -B bench/real/copy_cache.py "$source_cache" "$new_cache"
python3 -I -B bench/real/copy_cache.py --compare "$source_cache" "$new_cache"
GOCACHE="$new_cache" go build ./...
```

Check for success after each command. The first creates and verifies a separate copy. The second compares it again before Go can change the index. The last selects the copy only for that one build in a trusted Go project. Later builds can use the same environment setting. To switch back, omit it. The tool leaves both folders in place. A displayed ratio compares the two inventories. No space is freed while both are retained, and copying can temporarily increase disk usage. This command never exchanges directories, rewrites originals, or points Cargo at another folder. Cargo may rebuild when its paths change.

Use `--json` for byte counts and, during copying, elapsed time and CPU. On failure, keep the source. A hidden staging directory with a `.smartdisk-cache-` prefix can remain next to the requested destination for inspection. The copier does not make a backup of ACLs, ownership or extended attributes. Keep personal files, live databases and cloud-synced folders out of this experiment.

### Run the matched trials

Choose a private, existing local APFS directory for `SCRATCH`, a trusted checkout for `PROJECT` and an installed Cargo binary for `CARGO_BIN`. Follow the [offline build prerequisites](README.md). The scratch directory must be outside the checkout and registry. These tests execute trusted project build scripts and binaries.

```sh
python3 -B -m unittest discover -s bench/real -p 'test_native*.py' -v
python3 -B -m unittest discover -s bench/report -p 'test_native*.py' -v

python3 -B bench/real/native_apfs.py --repo "$PROJECT" \
  --revision "$(git -C "$PROJECT" rev-parse HEAD)" --registry "$HOME/.cargo/registry" \
  --cargo "$CARGO_BIN" --jobs 4 --edits 8 --incremental --varied-edits \
  --scratch "$SCRATCH" > native-cargo.json

python3 -B bench/real/native_go.py --scratch "$SCRATCH" --jobs 4 --rounds 6 > native-go.json
python3 -B bench/real/native_edit.py --scratch "$SCRATCH" --file "$LIBRARY" > native-edit.json
```

Repeat the Cargo command with `--edit-order consecutive` and a new output file for a single active checkout. Set `LIBRARY` to an absolute path to a local, compressible Rust library between 4 KiB and 32 MiB. The single-edit trial opens the source read-only, uses two disposable copies and records allocation and the APFS compression flag through mapping, reading, opening for write, a synced one-byte change and reopening. It verifies that only the intended byte changed and rereads both originals.

## What is compared

- **Packing** runs only after the first clean build. The [copy routine](native_pack.py) creates private APFS clones with numeric names. It invokes `/usr/bin/ditto --noclone --hfsCompression` on those clones. The ordinary same-volume copy shortcut can bypass compression. Only smaller compressed files are selected. The output keeps a clone of the source for other entries. Files smaller than 4 KiB or at least 512 MiB, sparse files, files with flags and files with additional attributes bypass the compressor. The size thresholds are experimental choices.
- **Copy verification** compares the full list of entries, modes, modification times and every byte before publishing the new folder. The source is checked again for changes. A symlink, external hard link, special file, cloud placeholder, unexpected owner or filesystem boundary stops the copy. This is a cache test. It does not check a full backup's ownership, ACL, extended-attribute or resource-fork semantics. The output name must be unused. No existing folder is replaced by the copier.
- **Cargo hard links** can point two names at the same metadata file within the cache. The inventory requires every name for that inode to be inside the selected source. The copier creates one independent file in the output, adds the other names only within the output and verifies the complete grouping. Counts and byte totals include each inode once. The field `hard_link_aliases` counts extra names.
- **Rust** builds the same trusted commit twice into different fresh directories. Only the candidate’s intermediate directory is compressed. Within the disposable trial, the benchmark exchanges its two directories and verifies a fresh Cargo hit before retiring that trial’s earlier intermediates. This keeps paths stable. Both the native executable and the intermediate files count towards active space. The first and subsequent cache hits require identical Cargo artifact identities and all reported artifacts fresh. Each tagged edit checks the executable. The [command schedule](COMMANDS.md) determines how edited and unchanged builds alternate.
- **Go** starts each run with an empty cache in a new private home. It alternates which configuration runs first. Both build the [installed standard library and tools](GO.md). The candidate switches to the new folder. Cache hits must reuse the compiled packages and the built formatter must work. The inventory check distinguishes changes to Go index metadata from a change to a compiled payload.
- **Cost** includes the candidate's one-time copy and verification in a separate row. Build timers exclude benchmark inspections. Packing CPU includes the Python process and its copier. Packing peak RSS covers the copier alone. Each host allocation counts a fully cloned APFS data stream once in that inventory. The original and the new copy can coexist during the trial. Projected steady-state savings apply only to the active copy. Working space, previous caches, snapshots and filesystem metadata can make actual free space differ.

Both the benchmark and the optional Rust preparation command limit directory exchanges to their own newly generated intermediates. Never perform that operation on a live build, existing checkout or personal files. A failed experiment retains its private folder for diagnosis.
