#!/bin/bash
# Offline packaging. Build and sign first. Never replace a destination or submit an app.
set -euo pipefail
umask 077
if (( $# < 1 || $# > 2 )) || [[ $1 != /* || ( $# == 2 && "${2:-}" != --with-report ) ]]; then
    echo "Usage: $0 /absolute/new/folder [--with-report]" >&2
    exit 2
fi
destination=$1
cd "$(dirname "$0")/.."
source scripts/signing.sh
select_signer
build="$PWD/.build"
if [[ -n $signing_team ]]; then build="$build/developer-id"; fi

verify_app() {
    local app=$1 engine=$2 identifier="com.itzikiusa.smartdisk.$2" component code invalid
    [[ -d "$app" && ! -L "$app" ]]
    invalid=$(find "$app" ! -type d ! -type f -print)
    [[ -z $invalid ]]
    for component in volume inspect; do
        verify_component "$app/Contents/MacOS/smartdisk-$component" "$identifier.$component"
    done
    verify_component "$app" "$identifier"
    /usr/bin/codesign --verify --deep --strict "$app"
    if [[ -z $signing_team ]]; then
        code=$(/usr/bin/codesign -dvvv "$app" 2>&1)
        grep -q '^Signature=adhoc$' <<<"$code"
    fi
    local digest version
    digest=$(/usr/bin/shasum -a 256 ".build/$engine/libsmartblocks.a" | cut -d' ' -f1)
    version=$("$app/Contents/MacOS/smartdisk-volume" --version)
    [[ "$version" = "SmartDisk 0.2.0 $engine $digest" ]]
    printf '%s\n' "$version"
}

mkdir -m 700 "$destination"
scratch=$(mktemp -d "$PWD/.build/packaging.XXXXXXXX")
trap 'rm -rf -- "$scratch"' EXIT
receipt="$destination/BUILD.txt"
if [[ -n $signing_team ]]; then
    echo "Developer ID Application. Team $signing_team. Notarization has not been checked." > "$receipt"
else
    echo "Local development builds. Ad hoc signatures. No Developer ID or notarization." > "$receipt"
fi
preset=Developer-Caches-macOS27.json
[[ -f examples/$preset && ! -L examples/$preset ]]
cp "examples/$preset" "$destination/$preset"
echo "Optional macOS 27+ preset. Export existing Storage rules before importing $preset. Import replaces the rules." >> "$receipt"
echo "Enable Rust caches and Go caches separately. Preview a folder and review the matches before copying." >> "$receipt"
files=(BUILD.txt "$preset")
for label in Rust Blood; do
    if [[ $label = Rust ]]; then engine=rust; else engine=blood; fi
    name="SmartDisk-$label"
    app="$build/$name.app"
    zip="$destination/$name.zip"
    verify_app "$app" "$engine" >> "$receipt"
    /usr/bin/ditto -c -k --sequesterRsrc --keepParent "$app" "$zip"
    /usr/bin/ditto -x -k "$zip" "$scratch"
    extracted="$scratch/$name.app"
    verify_app "$extracted" "$engine" > /dev/null
    /usr/bin/diff -qr "$app" "$extracted"
    if (( $(/usr/bin/sw_vers -productVersion | cut -d. -f1) >= 27 )); then
        python3 -I -B scripts/test-preset.py "$extracted/Contents/MacOS/smartdisk-inspect" "$destination/$preset"
    fi
    for program in SmartDisk smartdisk-volume smartdisk-inspect; do
        ( cd "$extracted/Contents/MacOS"; /usr/bin/shasum -a 256 "$program" ) >> "$receipt"
    done
    files+=("$name.zip")
done
tools=SmartDisk-Cache-Tools
mkdir "$scratch/$tools" "$scratch/check-tools"
for file in apfs_usage.py native_pack.py prepare_cargo.py copy_cache.py; do
    [[ -f bench/real/$file && ! -L bench/real/$file ]]
    cp "bench/real/$file" "$scratch/$tools/"
done
cp bench/real/CACHE-TOOLS.md "$scratch/$tools/README.md"
/usr/bin/ditto -c -k --keepParent "$scratch/$tools" "$destination/$tools.zip"
/usr/bin/ditto -x -k "$destination/$tools.zip" "$scratch/check-tools"
/usr/bin/diff -qr "$scratch/$tools" "$scratch/check-tools/$tools"
for file in prepare_cargo.py copy_cache.py; do
    python3 -I -B "$scratch/check-tools/$tools/$file" --help > /dev/null
done
echo "Optional Python tools for a separate, one-time APFS cache copy. See README.md in $tools.zip." >> "$receipt"
files+=("$tools.zip")
if [[ ${2:-} = --with-report ]]; then
    python3 -I -B - "$PWD/bench/report" "$scratch" "$destination" <<'PY'
import hashlib
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
import render
data = render.load(Path("bench/results"))
for engine in ("blood", "rust"):
    archive = Path(".build") / engine / "libsmartblocks.a"
    measured = data["tools"][engine]
    if hashlib.sha256(archive.read_bytes()).hexdigest() != measured["archive_sha256"]:
        raise SystemExit("Benchmark and application engines differ")
    folder = Path(sys.argv[2]) / f"SmartDisk-{engine.capitalize()}.app/Contents/MacOS"
    actual = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.iterdir()}
    if actual != measured["executable_sha256"]:
        raise SystemExit("Benchmark and application executable hashes differ")
    commands = data.get("performance", {}).get("commands", [])
    if commands and not any(r["config"]["engine"] == engine
                            and r.get("helper_sha256") == actual["smartdisk-volume"] for r in commands):
        raise SystemExit("Missing whole-command timing for this helper")
with (Path(sys.argv[3]) / "SmartDisk-comparison.html").open("x", encoding="utf-8") as out:
    out.write(render.render(data))
PY
    files+=(SmartDisk-comparison.html)
fi
cd "$destination"
/usr/bin/shasum -a 256 "${files[@]}" > SHA256SUMS
/usr/bin/shasum -a 256 -c SHA256SUMS
