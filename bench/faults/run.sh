#!/bin/bash
# Offline synthetic data only. No image paths or mount points are accepted.
set -euo pipefail
cd "$(dirname "$0")/../.."
engine=${SMARTDISK_ENGINE:-blood}
case "$engine" in
    blood) flag=-DSD_BLOOD_ENGINE=1 ;;
    rust) flag=-DSD_RUST_ENGINE=1 ;;
    *) echo 'Select blood or rust.' >&2; exit 2 ;;
esac
library=".build/$engine/libsmartblocks.a"
if [[ ! -s "$library" ]]; then
    echo "Run scripts/build-$engine.sh first." >&2
    exit 1
fi
umask 077
work=$(mktemp -d "${TMPDIR:-/tmp}/smartdisk-faults.XXXXXXXX")
trap 'find "$work" -depth -maxdepth 3 -delete' EXIT
xcrun clang "$flag" -std=c11 -D_DARWIN_C_SOURCE -Wall -Wextra -Werror -O2 \
    -ISources/ImageStore -ISources/ImageStore/include Sources/ImageStore/*.c bench/faults/*.c \
    "$library" -lcompression -lsqlite3 -o "$work/faults"
cd "$work"
./faults "$@"
