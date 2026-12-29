#!/bin/bash
set -euo pipefail
if [[ $# -ne 1 || ! -f $1 ]]; then
    echo "Usage: $0 SAMPLE_FILE" >&2
    exit 2
fi
root=$(cd "$(dirname "$0")/../.." && pwd)
"$root/scripts/build-blood.sh" >&2
build=$(mktemp -d "$root/.build/blood/measure.XXXXXXXX")
trap 'rm -rf -- "$build"' EXIT
xcrun clang -std=c11 -Wall -Wextra -Werror -O3 -I"$root/.build/blood" \
    "$root/Blood/tests/throughput.c" "$root/.build/blood/libsmartblocks.a" \
    -lcompression -o "$build/throughput"
"$build/throughput" "$1"
