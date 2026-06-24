#!/usr/bin/env bash
# Build "Slideshow Studio.app" into dist/.
#   ./build_macos.sh
set -euo pipefail
cd "$(dirname "$0")"

echo "==> generating icon"
python3 build_assets/make_icon.py
ICONSET=build_assets/icon.iconset
rm -rf "$ICONSET"; mkdir -p "$ICONSET"
for sz in 16 32 128 256 512; do
  sips -z $sz $sz build_assets/icon_1024.png --out "$ICONSET/icon_${sz}x${sz}.png" >/dev/null
  sips -z $((sz*2)) $((sz*2)) build_assets/icon_1024.png --out "$ICONSET/icon_${sz}x${sz}@2x.png" >/dev/null
done
cp build_assets/icon_1024.png "$ICONSET/icon_512x512@2x.png"
iconutil -c icns "$ICONSET" -o build_assets/icon.icns

echo "==> building .app with PyInstaller"
python3 -m PyInstaller --noconfirm --clean SlideshowStudio.spec

echo "==> done: dist/Slideshow Studio.app"
