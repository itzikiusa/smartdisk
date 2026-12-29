#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
tmp="$(mktemp -d "${TMPDIR:-/tmp}/smartdisk-bench.XXXXXXXX")"
trap 'rm -f "$tmp/transport"; rmdir "$tmp"' EXIT
clang -std=c11 -D_DARWIN_C_SOURCE -O2 -Wall -Wextra -Werror "$@" -ISources/LocalTransport/include Sources/LocalTransport/*.c bench/transport/mount.c -o "$tmp/transport"
"$tmp/transport"
