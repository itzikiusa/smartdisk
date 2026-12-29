#!/bin/sh
# Most workspace members, build scripts and compiler probes bypass Python.
set -eu
# The macOS system shell clears library fallback settings on entry. Only
# forward the isolated runner's toolchain directory to its compiler process.
if [ -n "${SMARTDISK_TOOL_LIB:-}" ]; then
    export DYLD_FALLBACK_LIBRARY_PATH="$SMARTDISK_TOOL_LIB"
fi
if [ -z "${SMARTDISK_HOTLINK_BIN:-}" ] || [ "${CARGO_BIN_NAME:-}" != "$SMARTDISK_HOTLINK_BIN" ]; then
    exec "$@"
fi
exec /usr/bin/python3 -I -B "${0%/*}/wrapper.py" "$@"
