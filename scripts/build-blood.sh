#!/bin/bash
# Build the C ABI boundary used by the volume store. Never change a user's
# default toolchain or auto-download a compiler while building a disk driver.
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
out="$root/.build/blood"
version=0.0.26
compiler=""
if [[ -n ${BLOOD:-} ]]; then
    candidates=("$BLOOD")
else
    candidates=("$HOME/blood-$version/blood" "$HOME/.blood/toolchains/v$version/blood" "$(command -v blood || true)")
fi
for path in "${candidates[@]}"; do
    if [[ -x $path && $("$path" --version) == "blood $version "* ]]; then
        compiler=$(cd "$(dirname "$path")" && pwd)/$(basename "$path")
        break
    fi
done
if [[ -z $compiler ]]; then
    echo "Missing Blood $version. Set BLOOD to the absolute path of that compiler." >&2
    exit 1
fi
if [[ $# -gt 1 || ( $# -eq 1 && $1 != --test ) ]]; then
    echo "Usage: $0 [--test]" >&2
    exit 2
fi
export BLOOD_JOBS=${BLOOD_JOBS:-2} BLOOD_THREADS=${BLOOD_THREADS:-2}
mkdir -p "$out"
build=$(mktemp -d "$out/build.XXXXXXXX")
trap 'rm -rf -- "$build"' EXIT
cd "$root/Blood"
if [[ ${1:-} == --test ]]; then
    "$compiler" test
    "$compiler" check
    "$compiler" lint
fi
"$compiler" build smartblocks --offline --release --opt 3 --emit staticlib \
    --emit-header "$build/smartblocks.h" -o "$build/libsmartblocks.a"
if [[ ${1:-} == --test ]]; then
    xcrun clang -std=c11 -Wall -Wextra -Werror -O2 -I"$build" tests/abi.c \
        "$build/libsmartblocks.a" -lcompression -o "$build/abi"
    "$build/abi"
fi
mv "$build/libsmartblocks.a" "$out/"
hash=$(shasum -a 256 "$out/libsmartblocks.a" | cut -d' ' -f1)
printf '\n#define SMARTBLOCKS_BUILD_ID "%s"\n' "$hash" >> "$build/smartblocks.h"
mv "$build/smartblocks.h" "$out/"
