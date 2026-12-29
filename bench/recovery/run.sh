#!/bin/bash
# Exercise the selected engine and SQLite store without a driver or mount.
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
cd "$root"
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
case "$*" in
    ""|"--benchmark") ;;
    *) echo "Usage: $0 [--benchmark]" >&2; exit 2 ;;
esac
umask 077
work=$(mktemp -d "${TMPDIR:-/tmp}/smartdisk-recovery.XXXXXXXX")
trap 'find "$work" -maxdepth 1 -type f -delete; rmdir "$work"' EXIT
xcrun clang "$flag" -std=c11 -D_DARWIN_C_SOURCE -DSD_TEST_LEGACY_CODECS -Wall -Wextra -Werror -O2 \
    -ISources/ImageStore -ISources/ImageStore/include Sources/ImageStore/*.c bench/recovery/legacy.c \
    "$library" -lcompression -lsqlite3 -o "$work/legacy"
xcrun clang "$flag" -std=c11 -D_DARWIN_C_SOURCE -Wall -Wextra -Werror -O2 \
    -ISources/ImageStore -ISources/ImageStore/include Sources/ImageStore/*.c bench/recovery/probe.c \
    "$library" -lcompression -lsqlite3 -o "$work/probe"
xcrun clang "$flag" -std=c11 -D_DARWIN_C_SOURCE -Wall -Wextra -Werror -O2 \
    -ISources/ImageStore -ISources/ImageStore/include Sources/ImageStore/*.c bench/recovery/sharing.c \
    "$library" -lcompression -lsqlite3 -o "$work/sharing"
xcrun clang "$flag" -std=c11 -D_DARWIN_C_SOURCE -Wall -Wextra -Werror -O2 \
    -ISources/ImageStore -ISources/ImageStore/include Sources/ImageStore/*.c bench/recovery/fallback.c \
    "$library" -lcompression -lsqlite3 -o "$work/fallback"
xcrun clang "$flag" -std=c11 -D_DARWIN_C_SOURCE -Wall -Wextra -Werror -O2 \
    -ISources/ImageStore -ISources/ImageStore/include Sources/ImageStore/*.c bench/recovery/reads.c \
    "$library" -lcompression -lsqlite3 -o "$work/reads"
cd "$work"
./probe "$@"
./sharing
./fallback
./reads
