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
mkdir -p .build
evidence=$(mktemp -d "$PWD/.build/checks.XXXXXXXX")
echo "Writing local test results to $evidence"
bash scripts/test-signing.sh
save_result() {
    local destination="$1"
    shift
    "$@" | tee "$evidence/$destination"
}
faults=(--smoke --threads 2)
io=(--quick --extended)
interop=(--rounds 1 --seed 193)
file_operations=384
db_rounds=2
if (( stress )); then
    faults=(--stress --seed 7291 --threads 4)
    io=(--all-offsets --all-configs --extended --details)
    interop=(--rounds 2 --seed 193 --matrix)
    file_operations=2048
    db_rounds=10
fi
unset SMARTDISK_TEST_COPY_TOOL
if (( stress )); then
    seed_cargo=${SMARTDISK_TEST_CARGO:-$(rustup which cargo)}
    if [[ $("$seed_cargo" --version) == "cargo 1.100.0 "* ]]; then
        export SMARTDISK_SEED_CARGO="$seed_cargo"
    fi
fi
clang -O2 -Wall -Wextra -Werror bench/live_read/reader.c -o "$evidence/reader"
export SMARTDISK_LIVE_READER="$evidence/reader"
bash bench/profile/build.sh "$evidence/profile" --tools-only
export SMARTDISK_REPLAY="$evidence/profile/replay" SMARTDISK_ADVISE="$evidence/profile/advise"
for suite in builds cargo_edits cargo_units corpus data deltalink density hotlink integrity interop iofault live_read media profile real relink report transactions; do
    python3 -B -m unittest discover -s "bench/$suite" -v
done
python3 -B bench/test_compare.py
save_result "ejection.json" python3 -B bench/ejection/run.py
bench/transport/protocol.sh -fsanitize=address,undefined
bench/transport/lifecycle.sh -fsanitize=address,undefined
for engine in blood rust; do
    export SMARTDISK_ENGINE="$engine"
    "scripts/build-$engine.sh" --test 2>&1 | tee "$evidence/$engine-build.log"
    swift test --scratch-path ".build/host-$engine" -j 4 2>&1 | tee "$evidence/$engine-swift.log"
    bench/recovery/run.sh 2>&1 | tee "$evidence/$engine-direct.log"
    save_result "$engine-faults.jsonl" bench/faults/run.sh "${faults[@]}"
    save_result "$engine-io.json" python3 -B bench/iofault/run.py "${io[@]}"
done
python3 -B bench/allocations/run.py --smoke
python3 -B bench/engines/run.py --smoke
if (( mounted )); then
    bench/transport/run.sh -fsanitize=address,undefined
    bench/transport/image.sh
    scripts/build-app.sh both
    if (( stress )); then
        clang -O3 -Wall -Wextra -Werror bench/relink/patch.c -o "$evidence/patch"
        edit_cargo=${SMARTDISK_TEST_CARGO:-$(rustup which cargo)}
    fi
    blood="$PWD/.build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume"
    rust="$PWD/.build/SmartDisk-Rust.app/Contents/MacOS/smartdisk-volume"
    for tool in "$blood" "$rust"; do
        if [[ "$tool" == "$blood" ]]; then engine=blood; else engine=rust; fi
        common=(--tool "$tool" --scratch "$scratch")
        SMARTDISK_ENGINE="$engine" SMARTDISK_TEST_COPY_TOOL="$tool" \
            swift test --scratch-path ".build/host-$engine" -j 4 --filter CopyPlanTests.testMountedRuleCopy \
            2>&1 | tee "$evidence/$engine-copy.log"
        grep -q 'Verified two mounted storage policies' "$evidence/$engine-copy.log"
        save_result "$engine-life.json" python3 -B bench/lifecycle/run.py "${common[@]}"
        save_result "$engine-data.json" python3 -B bench/data/test_mounted.py --tool "$tool"
        save_result "$engine-files.json" python3 -B bench/integrity/files.py "${common[@]}" --seed 1729 --operations "$file_operations"
        save_result "$engine-transactions.json" python3 -B bench/transactions/verify.py "${common[@]}" --rounds "$db_rounds" --seed 1729
        save_result "$engine-portable.json" python3 -B bench/integrity/portable.py "${common[@]}"
        if (( stress )); then
            save_result "$engine-large.json" python3 -B bench/integrity/large.py "${common[@]}"
            save_result "$engine-commands.json" python3 -B bench/builds/commands.py "${common[@]}"
            save_result "$engine-languages.json" python3 -B bench/builds/languages.py "${common[@]}" --jobs 2
            save_result "$engine-cargo-edits.json" python3 -B bench/cargo_edits/mounted.py "${common[@]}" \
                --cargo "$edit_cargo" --patch "$evidence/patch"
        fi
    done
    save_result "interop.json" python3 -B bench/interop/run.py --blood "$blood" --rust "$rust" --scratch "$scratch" "${interop[@]}"
fi
echo "Passed SmartDisk checks (mounted=$mounted, stress=$stress)." | tee "$evidence/passed.txt"
