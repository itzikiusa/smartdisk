# Storage rules

Rules tell SmartDisk which files to include in a preview and which volume settings to use for each group. The Mac app and `smartdisk-inspect` use the same JSON document. A scan keeps the rules it started with. Run the preview again after importing or editing a document.

Changing rules leaves source files, existing volumes and shell settings untouched. Each mounted volume has a fixed extension, codec, block size and deduplication setting. Files written directly to that volume use those settings regardless of their names.

## Set rules in the app

In **Storage rules**, start from an example or use **Add rule**. Choose **Leave on native disk** to exclude matching files. To change a rule for one project, right-click its row and choose **Override in folder**, or use **Choose folder**. The most specific matching folder wins. A folder rule for `*` also covers names without extensions. Use **Export** to save a new JSON document or **Import** to review and replace the list. Extension switches stay separate.

In **Storage preview**, enable the extensions to include and choose the source. After the scan, each group shows its estimated payload. **New volume** fills in the matching settings.

### Start with the developer cache preset

The [macOS 27+ preset](../examples/Developer-Caches-macOS27.json) is also included beside the app zips. To try it without changing saved settings, run this from the repository root after building the app. Change the last path to a folder of build outputs or caches.

```sh
inspect="$PWD/.build/SmartDisk-Rust.app/Contents/MacOS/smartdisk-inspect"
"$inspect" --rules examples/Developer-Caches-macOS27.json "$HOME/Projects" rust go
```

In **Storage rules**, use **Export** to save any existing rules first. **Import** replaces the list after confirmation. Enable **Rust caches** and **Go caches** independently in **Storage preview**.

* `.rlib` and `.rmeta` select Rust with LZMesh, 128 KiB blocks and sharing enabled. Other Cargo artifacts still use the built-in settings unless you add a rule.
* Go build cache entries and unpacked modules use the built-in Go folder matcher with LZBitmap, 64 KiB blocks and sharing enabled. This leaves unrelated `.a` libraries alone.
* The listed media, archive and key suffixes stay out of the preview. A suffix list cannot identify every credential or predict whether a game package is compressed. Review the files before copying.

For an active project, right-click the Rust rule, choose **Override in folder** and select the checkout. Try LZ4 with 32 KiB blocks or choose **Leave on native disk**. Repeat the preview to see the change. A build launched with `target/example.rlib` uses a single selected volume for its cache, including other file types written there. An exclusion cannot move individual files out of a running build.

### Compare the choices on your Mac

Choose **Compare codecs** next to a group. SmartDisk reads up to 16 MiB in blocks spread across that group's files, weighted by their size. Each available codec receives the same bytes at the selected block size. SmartDisk decodes each result and compares it to the input. A fully sampled file is also checked against its preview hash. A partial sample checks file identity and metadata. Use an idle folder and rescan if it changes.

**Data size** covers encoded payload and checksum bytes, with incompressible blocks stored as raw bytes. **Ratio** divides sampled bytes by payload bytes. Zero blocks take no payload and are skipped in speed measurements. The speed columns show how quickly the app processed the sample in memory. A dash indicates no applicable measurement. Results exclude disk I/O, block sharing, APFS allocation, journals and metadata. Compare the actual on-disk cost after using the volume and checkpointing it. Time a typical edit as well as a clean build.

Select a row to see the tradeoff and open **New volume** with those settings. This leaves the original rule unchanged. To use different settings when copying, change the rule and run a new preview. To compare file types separately, select a folder containing that type or use a separate rule and leave other types on native disk. The preview combines all matches that share the same extension, codec and block size.

### Copy selected files

Mount the volume, then return to the preview and choose **Review files**. Filter the list, uncheck any files to omit and choose the matching mounted volume's **storage folder**. Confirm that the files are no longer being written. **Copy and verify** creates a new subfolder. A preference change or a new scan discards the old selection.

Copies use additional space. They preserve the source tree. The app checks each regular file against its preview SHA-256 digest before writing that file, checks the bytes again during copying, and reopens the copies. It checks the file list before promoting the private staging folder with an exclusive rename and requesting a checkpoint. A failed copy can leave an incomplete, hidden folder on the volume. A failed checkpoint can leave a published folder with uncertain durability. Keep the source and check the ejected volume before relying on any copy.

For an independent check, eject, run **Verify**, then remount. In the original preview choose **Review files** and **Compare existing copy**. Select the same files, choose the matching volume, enter the existing subfolder name and choose **Compare files**. This reads each file and checks the exact list, byte lengths and SHA-256 digests. Unexpected files, even hidden files added by Finder, fail the check. It leaves the copy untouched. If you repeat the preview, its new digests describe the files at the time of the new scan. This comparison covers contents and membership. Keep a separate backup for metadata and recovery.

Use static files or a consistent database backup. The copy preserves relative paths, modification times, ordinary mode bits with owner read access and the download quarantine attribute. It does not recreate ACLs, ownership, extended attributes other than quarantine, resource forks, hard links, symlinks or sparse allocation. New directories are private. Empty directories are omitted. SQLite sidecars and databases with matching sidecars are refused. A set of files copied separately is not a consistent snapshot of a running application.

## Choose a build cache at launch

In the details of a mounted Go, Rust or general builds volume, select **Choose a mounted volume using storage rules** and copy the generated command. Run it from a project root. For example, with `tool` pointing to the app’s `smartdisk-volume` helper, use one of these.

```sh
"$tool" run-build --saved target/example.rlib --rust-caches build -- cargo build
"$tool" run-build --saved go-build/example.a --go-caches both -- go build ./...
```

The helper resolves that representative path relative to the current directory. No example file is created. The folder and suffix select **one cache volume for the command**. A general rule for `.rlib` could select 128 KiB LZMesh, while an override under your active project selects 32 KiB LZ4. For a shared script outside the app, specify an exported document followed by the representative path and candidate storage folders.

```sh
"$tool" run-build "$HOME/SmartDisk Rules.json" target/example.rlib \
  "$HOME/Builds Active" "$HOME/Builds Archive" -- cargo build
```

`--saved` reads this variant's enabled extensions, rules and saved volumes. The file-based command enables general builds and the requested language. Without a language flag, file-based selection enables builds and any Go or Rust cache profiles explicitly referenced in the document. Each command stops before launching if the rule excludes the path, selects an incompatible extension or has no unique matching mounted volume. For a native-only project, run the compiler directly with your normal settings. For two matching volumes, choose one explicitly with `"$tool" run "$store" -- cargo build`. None of these commands installs a watcher or intercepts other processes. Other files written to a mounted volume always inherit its fixed settings.

See [the cache controls](CACHES.md) for build output, downloaded Go modules and the optional isolated Cargo home. The file `go-build/example.a` matches the Go cache folder. Avoid a general rule for `.a` if your projects also contain static libraries from other tools.

## Try a preview

Save the following example as `rules.json`. Replace the sample folder with an absolute path on your Mac. The example sends Rust artifacts to a builds policy, excludes ordinary photos and movies from the estimate, and overrides the general rules inside one folder.

```json
{
  "version": 1,
  "rules": [
    {
      "patterns": ["rlib", "rmeta", "o"],
      "action": "volume",
      "extension": "builds",
      "codec": "lzbitmap",
      "blockKiB": 64
    },
    {
      "patterns": ["jpg", "jpeg", "heic", "png", "mov", "mp4"],
      "action": "native"
    },
    {
      "folder": "/Users/yourname/Projects/scratch",
      "patterns": ["*"],
      "action": "volume",
      "extension": "builds",
      "codec": "lz4",
      "blockKiB": 32,
      "deduplicate": false
    },
    {
      "folder": "/Users/yourname/Projects/scratch",
      "patterns": ["tar.gz", "zip"],
      "action": "native"
    }
  ]
}
```

After [building SmartDisk](../README.md#try-it), run these commands from the repository root. Substitute `SmartDisk-Blood.app` if using the Blood build.

```sh
inspect="$PWD/.build/SmartDisk-Rust.app/Contents/MacOS/smartdisk-inspect"
"$inspect" --rules ./rules.json "$HOME/Projects" development builds databases
"$inspect" "$HOME/Projects" builds --rules ./rules.json
"$inspect" "$HOME/Projects" development builds databases
```

The first command with rules enables all three extensions. The second enables only builds and accepts the option at the end. The last uses the built-in classifier without custom rules. Specify at least one extension. The CLI reads the selected document once and does not read or update app preferences. A malformed document aborts the scan.

Reports retain totals under `extensions`. A nonempty ruleset also reports `policies` and `policyDetails`, keyed by extension, codec and block size in **bytes**. For example, `builds-lz4-32768` describes a 32 KiB policy. These groups include matches from the built-in classifier. Per-file paths and hashes are excluded from the JSON report.

## How matching works

1. Start in the file's containing folder. Check each parent up to the filesystem root, then general rules without a folder. The first scope with a matching pattern wins. Folder matches preserve case and whole path components. A rule for `/Projects/app` applies to `/Projects/app/src` and leaves `/Projects/application` alone.
2. Within one scope, a longer suffix wins. For `archive.TAR.GZ`, `tar.gz` takes priority over `gz`. The wildcard `*` comes last and includes files without a suffix. A wildcard in a deeper folder still beats a general suffix rule.
3. A winning `native` rule leaves the file out of the estimate. A winning `volume` rule whose extension is disabled also excludes the file. Neither falls through to another match.
4. Unmatched files use the built-in classifier in the order below. Enabling a language cache gives that extension priority over general builds. Turning it off restores the previous general classification. Disabled owners otherwise remain excluded. Files without an owner are skipped. The normal scan restrictions on Git metadata, symlinks, other filesystems and unavailable local content still apply.

| Built-in extension | Typical matches | Default codec | Default block size | Duplicate blocks |
| --- | --- | --- | ---: | --- |
| `databases` | SQLite, dumps, logs, JSONL | `lz4` | 8 KiB | Counted separately |
| `go` | Go build cache and `pkg/mod` | `lzbitmap` | 64 KiB | Shared within a policy |
| `rust` | Cargo targets, Rust libraries, registry and Git dependency caches | `lzbitmap` | 64 KiB | Shared within a policy |
| `builds` | Cargo targets, Go caches, dependencies | `lzbitmap` | 64 KiB | Shared within a policy |
| `development` | Source code, settings, documentation | `lzbitmap` | 16 KiB | Counted separately |

For example, `scratch/a.mp4` matches the folder wildcard above even though the general rule excludes MP4 files. The more specific `scratch/b.tar.gz` matches the folder's native override. The automatic classifier omits Cargo credential files inside `.cargo` and `cargo-home`. Explicit rules can still select them. Keep secrets and global configuration out of your selections.

## Document format

Use UTF-8 JSON with exactly `version` (the integer `1`) and `rules` (an array). An empty array selects the built-in classifier. The file must fit in **1 MiB** both on input and after export with formatting and identifiers. Import a downloaded, local regular file. Symbolic links, directories, pipes and dataless placeholders are rejected.

| Field | Meaning |
| --- | --- |
| `id` | Optional UUID. An import assigns an identifier if omitted. Export preserves identifiers and rule order. |
| `folder` | Optional absolute folder path including descendants. Omit it for a general rule. Tildes and environment variables are not expanded. Parent traversal is rejected. An explicit `/` takes priority over general rules. |
| `patterns` | Required nonempty array of suffix strings. Use `rs`, `.rs`, `*.rs`, `tar.gz` or `*`. Suffixes are case-insensitive. Each segment accepts letters, digits, underscore, hyphen and plus. Other glob expressions are unsupported. |
| `action` | Required. Choose `native` to exclude a file or `volume` to select a policy. |
| `extension` | Required for `volume` only. Use a built-in extension ID from the table above. |
| `codec` | Required for `volume` only. Choose `raw`, `lz4`, `lzfse` or `lzbitmap`. On macOS 27 or later, `lzmesh` and `lzraven` are also available. A `raw` policy still selects a volume. |
| `blockKiB` | Required for `volume` only. Use the integer 4, 8, 16, 32, 64 or 128. |
| `deduplicate` | Optional for `volume` only. Use the Boolean `true` or `false` to enable or disable sharing of identical blocks. Omit it for the extension's default. An override that differs from the default adds `-shared` or `-separate` to the policy key. |

Omit unused fields. Unknown fields, duplicate JSON keys, repeated UUIDs and duplicate normalized patterns in the same scope invalidate the whole document. Exported documents can include absolute folder paths, so review them before sharing.
