#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
swift build -c release --product SmartDisk -j 4
bin=$(swift build -c release --show-bin-path)
app="$PWD/.build/SmartDisk.app"
mkdir -p "$app/Contents/MacOS"
cp "$bin/SmartDisk" "$app/Contents/MacOS/SmartDisk"
cat >"$app/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>SmartDisk</string>
  <key>CFBundleIdentifier</key><string>com.itzikiusa.smartdisk</string>
  <key>CFBundleName</key><string>SmartDisk</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.1.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST
plutil -lint "$app/Contents/Info.plist"
codesign --force --sign - "$app"
codesign --verify --strict "$app"
printf '%s\n' "$app"
