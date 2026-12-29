#!/bin/bash
# The default checks never mount an image. Each opt-in mounted test owns a
# separate scratch directory. Never try to delete a failed mount from a trap.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
mounted=0
stress=0
for arg in "$@"; do
    case "$arg" in
        --mounted) mounted=1 ;;
        --stress) stress=1 ;;
        *) echo "Usage: scripts/check.sh [--mounted] [--stress]" >&2; exit 2 ;;
    esac
done
if [[ $(uname -s) != Darwin ]]; then echo "Requires macOS." >&2; exit 2; fi
scratch=${TMPDIR:-/tmp}
faults=(--smoke --threads 2)
io=(--quick --extended)
interop=(--rounds 1 --seed 193)
file_operations=384
db_rounds=2
if (( stress )); then
    faults=(--stress --seed 7291 --threads 4)
    io=(--all-offsets --all-configs --extended)
    interop=(--rounds 2 --seed 193 --matrix)
    file_operations=2048
    db_rounds=10
fi
for suite in builds corpus data integrity interop real transactions; do
    python3 -B -m unittest discover -s "bench/$suite" -v
done
python3 -B bench/test_compare.py
bench/transport/protocol.sh -fsanitize=address,undefined
bench/transport/lifecycle.sh -fsanitize=address,undefined
for engine in blood rust; do
    export SMARTDISK_ENGINE="$engine"
    "scripts/build-$engine.sh" --test
    swift test --scratch-path ".build/host-$engine" -j 4
    bench/recovery/run.sh
    bench/faults/run.sh "${faults[@]}"
    python3 -B bench/iofault/run.py "${io[@]}"
done
python3 -B bench/allocations/run.py --smoke
python3 -B bench/engines/run.py --smoke
if (( mounted )); then
    bench/transport/run.sh -fsanitize=address,undefined
    bench/transport/image.sh
    scripts/build-app.sh both
    blood="$PWD/.build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume"
    rust="$PWD/.build/SmartDisk-Rust.app/Contents/MacOS/smartdisk-volume"
    for tool in "$blood" "$rust"; do
        common=(--tool "$tool" --scratch "$scratch")
        python3 -B bench/lifecycle/run.py "${common[@]}"
        python3 -B bench/data/test_mounted.py --tool "$tool"
        python3 -B bench/integrity/files.py "${common[@]}" --seed 1729 --operations "$file_operations"
        python3 -B bench/transactions/verify.py "${common[@]}" --rounds "$db_rounds" --seed 1729
        python3 -B bench/integrity/portable.py "${common[@]}"
    done
    python3 -B bench/interop/run.py --blood "$blood" --rust "$rust" --scratch "$scratch" "${interop[@]}"
fi
echo "Passed SmartDisk checks (mounted=$mounted, stress=$stress)."
