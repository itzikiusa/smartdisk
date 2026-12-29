#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
tmp="$(mktemp -d "${TMPDIR:-/tmp}/smartdisk-image.XXXXXXXX")"
trap 'rm -f "$tmp/transport.dylib"; rmdir "$tmp"' EXIT
clang -std=c11 -D_DARWIN_C_SOURCE -O2 -Wall -Wextra -Werror "$@" -ISources/LocalTransport/include -dynamiclib Sources/LocalTransport/*.c -o "$tmp/transport.dylib"
python3 -u bench/transport/image.py "$tmp/transport.dylib"
