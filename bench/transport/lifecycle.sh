#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
tmp="$(mktemp -d "${TMPDIR:-/tmp}/smartdisk-lifecycle.XXXXXXXX")"
trap 'rm -f "$tmp/lifecycle"; rmdir "$tmp"' EXIT
clang -std=c11 -D_DARWIN_C_SOURCE -O2 -Wall -Wextra -Werror "$@" -ISources/LocalTransport/include -ISources/LocalTransport Sources/LocalTransport/RPC.c bench/transport/lifecycle.c -o "$tmp/lifecycle"
"$tmp/lifecycle"
