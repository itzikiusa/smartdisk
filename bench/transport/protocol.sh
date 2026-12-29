#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
tmp="$(mktemp -d "${TMPDIR:-/tmp}/smartdisk-rpc.XXXXXXXX")"
trap 'rm -f "$tmp/protocol" "$tmp/large"; rmdir "$tmp"' EXIT
for suite in protocol large; do
    clang -std=c11 -D_DARWIN_C_SOURCE -O2 -Wall -Wextra -Werror "$@" \
        -ISources/LocalTransport/include -ISources/LocalTransport \
        Sources/LocalTransport/RPC.c "bench/transport/$suite.c" -o "$tmp/$suite"
    "$tmp/$suite"
done
