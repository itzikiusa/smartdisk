#!/bin/bash
# Private tracing helper. Nothing from this build is used to package an app.
set -euo pipefail
umask 077
if (( $# < 1 || $# > 2 )) || [[ "$1" != /* ]]; then
    echo "Usage: bash bench/profile/build.sh /absolute/new/folder [--decode-direct|--checkpoint-large|--tools-only]" >&2
    exit 2
fi
case "${2:-}" in
    ""|--decode-direct|--checkpoint-large|--tools-only) ;;
    *) echo "Unknown profiling variant" >&2; exit 2 ;;
esac
out=$1
cd "$(dirname "$0")/../.."
repo="$PWD"
[[ "$(uname)" = Darwin ]]
mkdir -m 700 "$out"
for name in extents advise procs; do
    clang -std=c11 -D_DARWIN_C_SOURCE=1 -O2 -Wall -Wextra -Werror "bench/profile/$name.c" -lproc -o "$out/$name"
done
clang++ -std=c++17 -O3 -Wall -Wextra -Werror bench/profile/replay.cpp -o "$out/replay"
if [[ "${2:-}" == --tools-only ]]; then exit 0; fi
[[ -f .build/rust/libsmartblocks.a && -f .build/rust/revision.h ]]
mkdir -p "$out/src/.build/rust" "$out/src/bench/profile"
cp .build/rust/{libsmartblocks.a,revision.h} "$out/src/.build/rust/"
cp -R Package.swift Sources Tests "$out/src/"
cp bench/profile/{trace.h,trace.c} "$out/src/bench/profile/"
if [[ -n "${2:-}" ]]; then
    patch="$repo/bench/profile/variants/${2#--}.patch"
    (cd "$out/src"; git apply --no-index --check "$patch"
     git apply --no-index "$patch")
fi
(
    cd "$out/src"
    SMARTDISK_ENGINE=rust swift build --scratch-path "$out/swift" -c release -j 4 --product smartdisk-volume -Xcc -DSMARTDISK_PROFILE
)
cp "$out/swift/release/smartdisk-volume" "$out/volume"
codesign --force --sign - --options runtime --identifier com.itzikiusa.smartdisk.profile.rust "$out/volume"
codesign --verify --strict "$out/volume"
digest=$(shasum -a 256 "$out/src/.build/rust/libsmartblocks.a" | cut -d' ' -f1)
test "$("$out/volume" --version)" = "SmartDisk 0.2.0 rust $digest"
echo "Verified tracing helper for archive $digest"
