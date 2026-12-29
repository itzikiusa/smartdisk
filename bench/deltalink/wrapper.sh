#!/bin/sh
# Keep the wrapper off compiler probes, dependencies and other binaries.
set -eu
if [ -n "${SMARTDISK_TOOL_LIB:-}" ]; then
    export DYLD_FALLBACK_LIBRARY_PATH="$SMARTDISK_TOOL_LIB"
fi
if [ -z "${SMARTDISK_DELTA_BIN:-}" ] || [ "${CARGO_BIN_NAME:-}" != "$SMARTDISK_DELTA_BIN" ]; then
    exec "$@"
fi
exec /usr/bin/python3 -I -B "${0%/*}/wrapper.py" "$@"
