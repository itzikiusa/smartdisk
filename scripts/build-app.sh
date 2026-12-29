#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
if (( $# > 1 )); then echo "Usage: $0 [blood|rust|both]" >&2; exit 2; fi
case "${1:-blood}" in
    both) "$0" blood; "$0" rust; exit ;;
    blood) label=Blood ;;
    rust) label=Rust ;;
    *) echo "Usage: $0 [blood|rust|both]" >&2; exit 2 ;;
esac
export SMARTDISK_ENGINE="${1:-blood}"
source scripts/signing.sh
select_signer
identifier="com.itzikiusa.smartdisk.$SMARTDISK_ENGINE"
./scripts/build-"$SMARTDISK_ENGINE".sh
scratch="$PWD/.build/host-$SMARTDISK_ENGINE"
swift build --scratch-path "$scratch" -c release -j 4
bin=$(swift build --scratch-path "$scratch" -c release --show-bin-path)
assets=$(mktemp -d "$PWD/.build/bundle.XXXXXXXX")
trap 'rm -rf -- "$assets"' EXIT
basename="SmartDisk-$label.app"
app="$assets/$basename"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
mkdir "$assets/AppIcon.iconset"
xcrun swift scripts/AppIcon.swift "$SMARTDISK_ENGINE" "$assets/AppIcon.iconset"
iconutil --convert icns "$assets/AppIcon.iconset" --output "$assets/AppIcon.icns"
mv -f "$assets/AppIcon.icns" "$app/Contents/Resources/AppIcon.icns"
for name in smartdisk-volume smartdisk-inspect SmartDisk; do
    cp "$bin/$name" "$app/Contents/MacOS/$name"
    chmod 755 "$app/Contents/MacOS/$name"
done
cat >"$app/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>SmartDisk</string>
  <key>CFBundleIdentifier</key><string>$identifier</string>
  <key>CFBundleDisplayName</key><string>SmartDisk $label</string>
  <key>CFBundleName</key><string>SmartDisk</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.2.0</string>
  <key>CFBundleVersion</key><string>2</string>
  <key>LSMinimumSystemVersion</key><string>15.0</string>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST
plutil -lint "$app/Contents/Info.plist"
for name in volume inspect; do
    sign_component "$app/Contents/MacOS/smartdisk-$name" "$identifier.$name"
done
sign_component "$app" "$identifier"
for name in volume inspect; do
    verify_component "$app/Contents/MacOS/smartdisk-$name" "$identifier.$name"
done
verify_component "$app" "$identifier"
codesign --verify --deep --strict "$app"
archive=$(shasum -a 256 ".build/$SMARTDISK_ENGINE/libsmartblocks.a" | cut -d' ' -f1)
version=$("$app/Contents/MacOS/smartdisk-volume" --version)
if [[ "$version" != "SmartDisk 0.2.0 $SMARTDISK_ENGINE $archive" ]]; then
    echo "The bundled engine does not match this build." >&2
    exit 1
fi
destination="$PWD/.build"
if [[ -n $signing_team ]]; then destination="$destination/developer-id"; fi
mkdir -p "$destination"
output="$destination/$basename"
# Atomically install a complete, verified bundle without truncating a live helper.
if [[ -e $output || -L $output ]]; then
    [[ ! -L $output && -d $output && -f "$output/Contents/MacOS/smartdisk-volume" ]] || {
        echo "Unrecognized output at $output" >&2
        exit 1
    }
    xcrun swift -e 'import Darwin
        if renamex_np(CommandLine.arguments[1], CommandLine.arguments[2], UInt32(RENAME_SWAP)) != 0 {
            perror("Cannot swap app bundles")
            exit(1)
        }' "$app" "$output"
else
    mv "$app" "$output"
fi
printf '%s\n' "$version"
printf '%s\n' "$output"
