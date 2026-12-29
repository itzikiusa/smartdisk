#!/bin/bash
# Keep Cargo outputs private to this checkout. Never install a toolchain or
# change defaults on the host running the paired benchmarks.
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"
if [[ $# -gt 1 || ( $# -eq 1 && $1 != --test ) ]]; then
    echo "Usage: $0 [--test]" >&2
    exit 2
fi
version=1.100.0
if [[ $(rustc --version) != "rustc $version "* ]]; then
    echo "Select an installed Rust $version toolchain via PATH or RUSTUP_TOOLCHAIN." >&2
    exit 1
fi
out="$root/.build/rust"
export CARGO_TARGET_DIR="$root/.build/cargo-rust"
export CARGO_BUILD_BUILD_DIR="$CARGO_TARGET_DIR"
mkdir -p "$out"
build=$(mktemp -d "$out/build.XXXXXXXX")
trap 'rm -rf -- "$build"' EXIT
options=(--offline --locked --manifest-path Rust/Cargo.toml -j 2)
if [[ ${1:-} == --test ]]; then
    cargo fmt --manifest-path Rust/Cargo.toml --check
    cargo clippy "${options[@]}" --all-targets -- -D warnings
    cargo test "${options[@]}" -- --test-threads=1
fi
cargo build "${options[@]}" --release
cp "$CARGO_TARGET_DIR/release/libsmartblocks.a" "$build/libsmartblocks.a"
if [[ ${1:-} == --test ]]; then
    xcrun clang -std=c11 -Wall -Wextra -Werror -O2 -DSD_RUST_ENGINE=1 \
        -ISources/ImageStore Blood/tests/abi.c "$build/libsmartblocks.a" -lcompression -o "$build/abi"
    "$build/abi"
fi
hash=$(shasum -a 256 "$build/libsmartblocks.a" | cut -d' ' -f1)
printf '#define SMARTBLOCKS_BUILD_ID "%s"\n' "$hash" > "$build/revision.h"
mv "$build/libsmartblocks.a" "$out/"
mv "$build/revision.h" "$out/"
