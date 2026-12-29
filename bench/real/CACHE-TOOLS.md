# Native APFS cache tools

Use these optional commands for **rebuildable caches on a Mac**. The operating system reads compressed files directly. New and rewritten files can take up ordinary space. A file can expand on opening for write, even before the first edit. Use the mounted SmartDisk apps when future writes also need compression.

The tools use Apple's system copier and a separate local directory. They require APFS, Python 3.9 or newer and macOS command line tools. Keep the four Python files together. Use `python3 -I -B` from a terminal. Stop other jobs that might access the selected files. Keep enough free space for a full build, the temporary copy and your normal work. Use the app on disposable content first. Neither tool moves a user's existing cache, changes shell profiles or runs at login.

## First build of a new Rust cache

Use a trusted, locked project with local dependencies and Cargo and rustc 1.100.0. Replace the example tools directory and project path. Replace `my-app` with the package and use `--bin NAME` if the binary name differs. Run from the same project root each time.

```sh
tools="$HOME/Downloads/SmartDisk-Cache-Tools"
cd "$HOME/Projects/my-app"
python3 -I -B "$tools/prepare_cargo.py" --cargo "$(rustup which cargo)" --package my-app
```

1. Cargo builds the debug binary offline under a new private folder in `~/Library/Caches`. Use `--parent /absolute/existing/folder` for another local parent outside the checkout. Use `--jobs 1` through `--jobs 4` to set concurrency. Existing target directory overrides or compiler wrappers can conflict. The project can run build scripts. The preparation tool never launches the application.
2. The command compresses eligible intermediates, compares bytes, keeps Cargo's paths stable and asks Cargo for an unchanged build. It requires every artifact fresh and the executable identical. On Apple Silicon it also checks the executable signature. It retires only its own temporary uncompressed intermediates after verification.
3. On success, copy the final `/usr/bin/env …` command. Use **that command** for later builds from this project. Repeating `prepare_cargo.py` would start another fresh cache. Check the effective output path before testing the application. A different toolchain or environment can invalidate cached work.
4. To switch back, use your ordinary Cargo command. Both caches can coexist. The allocation comparison counts the new target and intermediates together before and after packing. It excludes any earlier unrelated build directories. It does not describe a change to the Finder free-space counter.

If preparation fails, continue using your previous settings. Inspect the private folder printed on stderr before doing anything with it. The script can leave an unfinished cache or both copies there. It has no mode that adopts an existing folder. In a new project without compressible intermediates, setup can stop without issuing a reuse command.

## Copy an idle Go build cache

Use the same `tools` path as above. Choose a new name in a directory you own. Run the last command from a trusted Go module. Keep the original cache until you have checked the copy.

```sh
original=$(go env GOCACHE)
copy="$HOME/Library/Caches/SmartDisk-Go-Copy"
python3 -I -B "$tools/copy_cache.py" "$original" "$copy"
python3 -I -B "$tools/copy_cache.py" --compare "$original" "$copy"
GOCACHE="$copy" go build ./...
```

Check each command before proceeding. Compare before the first build, since Go can update its indexes. Omit the `GOCACHE` override to switch back. The command checks file contents, names, modes, modification times and complete internal hard link groups. It refuses external links, symlinks, special files and cloud placeholders. It never replaces an existing destination. A failed attempt can leave a hidden `.smartdisk-cache-…` staging directory. The copier provides no full backup of ownership, extended attributes, ACLs or other metadata. Keep personal files, live databases, synced folders and credentials out of these tools.
