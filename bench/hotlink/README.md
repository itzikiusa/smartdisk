# Native final link experiment

This benchmark asks how much of an edited Rust build is spent writing the final executable. It leaves dependencies, archives, incremental data and compiler metadata in the original Cargo build directory. It moves the named debug executable to a separate native target. Report storage on **both** volumes, including Cargo’s public copy when that copy has a distinct inode.

Use trusted, disposable Cargo workspaces only. The protocol relies on Cargo’s internal paths and rustc’s per-output `--emit` syntax. It accepts one binary, one debug profile and a stable filename hash (Cargo 1.99.1) or package and unit directory (Cargo 1.100.0) throughout a trial. Changed layouts, syntax, extra link products and filenames containing commas are unsupported. This is separate from the default build path.

1. Use absolute canonical paths for a new native target and a separate new intermediate directory. Create their parents first. Both terminal directories must be empty or absent.
2. Run `python3 -B bench/hotlink/wrapper.py --init "$target" "$build" "$binary"` once. The tool records a private session marker in both trees.
3. Set `CARGO_TARGET_DIR=$target`, `CARGO_BUILD_BUILD_DIR=$build`, `SMARTDISK_HOTLINK_BIN=$binary` and `RUSTC_WORKSPACE_WRAPPER` to the absolute executable path of `wrapper.sh`. Pass these variables only to the isolated Cargo command.
4. Run `python3 -B bench/hotlink/wrapper.py --verify "$target" "$build" "$binary"` after each build outside the timed section. Verify the running binary’s own revision tag independently. After a successful edit require a new generation and the expected tag. After unchanged builds or failed compilation, check the entire JSON against the last successful generation.

The shell filter executes other compiler commands directly. The selected compiler receives an explicit native link path in a new staging directory. The wrapper publishes only a successful executable and connects Cargo’s expected hashed path through a symlink. Later successful builds replace the managed executable atomically. Ordinary compiler failures leave the last complete executable in place. A wrapper or system crash during publication may leave inconsistent metadata. Retain failed scratch runs for inspection and start fresh, without reusing the directory.

Run `python3 -B bench/hotlink/test_hotlink.py` for isolated wrapper checks. This stand-in compiler exercises argument preservation, failed builds, stale copies, hash changes and link refusal. It cannot establish compatibility with a specific Cargo release.
