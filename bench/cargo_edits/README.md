# Faster debug links on a disposable checkout

The launcher offers two experimental placements for one Rust debug executable. Use a **trusted, disposable** Cargo workspace with an existing lockfile, local dependencies and a mounted Rust or general builds volume. Build scripts run with your account's permissions. Keep independent backups. The launcher creates separate output trees and leaves ordinary Cargo commands unchanged.

| Mode | On SmartDisk | On the host |
| --- | --- | --- |
| `compressed-final` | Intermediates and the completed executable | Temporary link and strip output. Allow room for several executable sizes. |
| `native-final` | Intermediates | The completed executable and any separate Cargo copy. Count both locations when comparing space. |

[Compressed publication](../deltalink/) clones the previous executable and verifies the new bytes before publishing. [Native publication](../hotlink/) leaves the linked executable outside the volume. Both modes run a separate verification after Cargo returns. A large executable can take appreciable time to hash.

## Try one binary

Set `SD` to this repository's absolute path, `TOOL` to the app's `smartdisk-volume` executable, and `STORE` to the mounted storage folder. Set `CARGO` to the absolute path of an installed toolchain's `bin/cargo` next to `rustc`. The version guard accepts 1.99.1 and 1.100.0 only. Use the installed binaries directly. Rustup proxies and compiler wrappers are unsupported.

Run from the directory containing the project's `Cargo.toml` and `Cargo.lock`. Replace `my-app` with the debug binary name. Add `--package package-name` to the launcher arguments if needed. The parent directory for `--native` must be owned by you, outside the checkout and storage folder, on the same host filesystem as the store. Use absolute paths with no symlinks. The launcher creates the final directory itself.

```sh
private=$(mktemp -d "$HOME/smartdisk-dev.XXXXXXXX")
clang -O3 -Wall -Wextra -Werror "$SD/bench/relink/patch.c" -o "$private/patch"

build_compressed_debug() {
  "$TOOL" run "$STORE" --rust-caches build -- \
    /usr/bin/python3 -I -B "$SD/bench/cargo_edits/run.py" "$1" \
    --mode compressed-final --bin my-app --cargo "$CARGO" \
    --native "$private/scratch" --patch "$private/patch"
}

build_compressed_debug init
build_compressed_debug build
```

Repeat `build_compressed_debug build` after edits and after remounting the same volume. Initialization is a one-time operation. Save the chosen paths if you intend to resume from another shell. For native placement choose a fresh path, change the mode to `native-final`, and omit `--patch`. For rule-based placement replace `run "$STORE" --rust-caches build --` with `run-build --saved target/example.rlib --rust-caches build --`. The selected volume must stay the same throughout a session.

The helper must launch Python directly so the pin on the mounted volume survives. The launcher uses `cargo build --offline --locked --bin …` with four jobs by default. Use `--jobs` to select 1–8. Keep dependencies and tools available locally. Cargo uses the inherited Cargo home and can update its normal cache bookkeeping. No global configuration is installed. This experiment requires stable debug output names, default target layout and the same compiler, configuration and wrapper files across builds.

## Results and recovery

The build prints a JSON record with the executable path, return status, generation, binary size and reuse flag. `cargo_seconds` and `verify_seconds` measure Cargo and the independent output check. `launcher_seconds` includes both plus setup and session checks, starting after Python imports. A new compressed link also reports the changed bytes, patch time within Cargo and a sampled peak of native staging bytes. Very short peaks can be missed.

A successful link increments the generation. A compiler failure returns a nonzero status. If a previous generation survives verification, its executable still represents the last successful build. Check the command exit code before using it.

The session keeps its lock and identity in a private `.smartdisk-edits-…` directory on the volume. A concurrent command, an unexpected file, changed tools, a failed first build or an interrupted publication can invalidate a session. Preserve both output locations for inspection and choose a new `--native` path for a new session. Never reassign these directories to another Cargo process or run `cargo clean` against them. The launcher does not remove persistent sessions. It assumes exclusive ownership of the output trees while running. Verification cannot provide recovery from every power failure or concurrent outside modification.

Run the Python fixture tests from the repository root with `python3 -B -m unittest discover -s bench/cargo_edits -v`. They exercise the launcher with stand-ins for the mount, compiler and publication helper. Real wrapper tests are documented in the two publication experiments above.

For the complete launcher test run `python3 -B bench/cargo_edits/mounted.py --scratch "$private" --tool "$TOOL" --cargo "$CARGO" --patch "$private/patch"`. This uses a new 2 GiB virtual image, a dependency-free crate and both placements. It checks fresh builds, edits, a deliberate compiler error, recovery, reuse, offline verification and a further edit after remount. `scripts/check.sh --mounted --stress` runs the test on both engines using `rustup which cargo` or the installed Cargo selected by `SMARTDISK_TEST_CARGO`.
