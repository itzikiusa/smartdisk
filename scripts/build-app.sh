#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
case "${1:-blood}" in
    both) "$0" blood; "$0" rust; exit ;;
    blood) label=Blood ;;
    rust) label=Rust ;;
    *) echo "Usage: $0 [blood|rust|both]" >&2; exit 2 ;;
esac
export SMARTDISK_ENGINE="${1:-blood}"
./scripts/build-"$SMARTDISK_ENGINE".sh
scratch="$PWD/.build/host-$SMARTDISK_ENGINE"
swift build --scratch-path "$scratch" -c release -j 4
bin=$(swift build --scratch-path "$scratch" -c release --show-bin-path)
app="$PWD/.build/SmartDisk-$label.app"
mkdir -p "$app/Contents/MacOS"
for name in smartdisk-volume smartdisk-inspect SmartDisk; do
    # Never truncate a running helper when updating a local development build.
    tmp=$(mktemp "$app/Contents/MacOS/.new.XXXXXXXX")
    cp "$bin/$name" "$tmp"
    chmod 755 "$tmp"
    codesign --force --sign - "$tmp"
    mv -f "$tmp" "$app/Contents/MacOS/$name"
done
cat >"$app/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>SmartDisk</string>
  <key>CFBundleIdentifier</key><string>com.itzikiusa.smartdisk.$SMARTDISK_ENGINE</string>
  <key>CFBundleDisplayName</key><string>SmartDisk $label</string>
  <key>CFBundleName</key><string>SmartDisk</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.2.0</string>
  <key>CFBundleVersion</key><string>2</string>
  <key>LSMinimumSystemVersion</key><string>15.0</string>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST
plutil -lint "$app/Contents/Info.plist"
codesign --force --sign - "$app"
codesign --verify --deep --strict "$app"
archive=$(shasum -a 256 ".build/$SMARTDISK_ENGINE/libsmartblocks.a" | cut -d' ' -f1)
version=$("$app/Contents/MacOS/smartdisk-volume" --version)
if [[ "$version" != "SmartDisk 0.2.0 $SMARTDISK_ENGINE $archive" ]]; then
    echo "The bundled engine does not match this build." >&2
    exit 1
fi
printf '%s\n' "$version"
printf '%s\n' "$app"
