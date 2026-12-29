# Cargo package placement trial

This macOS benchmark needs Cargo and rustc 1.100.0 from the same installed toolchain, a mounted SmartDisk, and a trusted disposable checkout with a lockfile and locally available dependencies. Run from the project root. Choose an absolute path to a **new** directory under a private native parent, outside the checkout and the SmartDisk store.

```sh
run_trial() {
  "$HELPER" run "$STORE" --rust-caches build -- \
    /usr/bin/python3 -I -B "$SMARTDISK/bench/cargo_units/run.py" "$1" \
    --cargo "$TOOLCHAIN/bin/cargo" --native "$PRIVATE/trial-1" \
    --package my-package --bin my-thing --jobs 4
}
run_trial init
run_trial build
run_trial verify
```

Repeat **build** after edits or without changes. Run **verify** separately when checking results. The command is ordinary offline, locked Cargo with its default debug profile, JSON messages and a named package and binary. Cargo inherits project settings and has its usual access to the checkout and Cargo home. The launcher only changes the child environment and private trial files. It installs no compiler wrapper and runs no executable produced by the build.

**Placement.** A private intermediates directory lives on the volume. Its one managed symlink routes `debug/build/<package>` to the native package folder, including sibling units of the same package name. Cargo's public target directory is native too. Other package directories and shared intermediate metadata stay on the volume. Count both native and volume storage in space measurements. Cargo's internal layout may change in another version.

**Measurements.** Each invocation emits JSON. Build reports Cargo wall time, total launcher time, the selected binary's fresh flag, and artifact counts. The launcher checks identities and metadata. If Cargo republishes a fresh binary, the launcher also requires an unchanged internal executable and equivalent public metadata, then checks shared APFS data forks or compares bytes. An ordinary rebuild does no final hash and reports `verified=false`. Verify compares distinct copies byte for byte and reports SHA-256 and verification time. This checks agreement between the two copies only. Independent functional tests and remount checks still matter.

**Failure handling.** A failed edit can remove the internal binary. If the old public file remains unchanged, the next build can recover while the missing file stays absent. Verify requires a successful build with both files present. A changed toolchain, managed path, config, unrecognized unit layout, failed first build or interrupted publication can invalidate the trial. Preserve the old roots for inspection and choose a new native path for a new trial. The launcher never cleans up a trial or migrates an existing cache.

Run offline fixtures from SmartDisk with `python3 -B -m unittest discover -s bench/cargo_units -v`. They simulate the mount and Cargo, including fresh clone replacement and compiler errors.
