#!/bin/bash
set -euo pipefail

PACKAGE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DEFAULT_OUTPUT_DIR="/tmp/aicenter-macapp-installer-$(date +%Y%m%d-%H%M%S)"
OUTPUT_DIR="${1:-$DEFAULT_OUTPUT_DIR}"
APP_NAME="AICenter.app"
APP_BUNDLE="$OUTPUT_DIR/$APP_NAME"
ZIP_PATH="$OUTPUT_DIR/AICenter-macOS.zip"
DMG_PATH="$OUTPUT_DIR/AICenter-macOS.dmg"

mkdir -p "$OUTPUT_DIR"
if [[ -e "$APP_BUNDLE" || -e "$ZIP_PATH" || -e "$DMG_PATH" ]]; then
  echo "Output already exists in $OUTPUT_DIR; choose a new output directory." >&2
  exit 1
fi

STAGING_DIR="$(mktemp -d "$OUTPUT_DIR/.staging.XXXXXX")"
trap 'rm -rf "$STAGING_DIR"' EXIT

cd "$PACKAGE_DIR"

swift build -c release --product AICenterMacApp
BIN_DIR="$(swift build -c release --show-bin-path)"

mkdir -p "$APP_BUNDLE/Contents/MacOS" "$APP_BUNDLE/Contents/Resources" "$STAGING_DIR"
cp "$BIN_DIR/AICenterMacApp" "$APP_BUNDLE/Contents/MacOS/AICenterMacApp"
cp "$PACKAGE_DIR/Packaging/Info.plist" "$APP_BUNDLE/Contents/Info.plist"

RESOURCE_BUNDLE="$(find "$BIN_DIR" -maxdepth 1 -type d -name '*.bundle' -print -quit)"
if [[ -z "$RESOURCE_BUNDLE" ]]; then
  echo "SwiftPM resource bundle was not found in $BIN_DIR" >&2
  exit 1
fi
ditto "$RESOURCE_BUNDLE" "$APP_BUNDLE/Contents/Resources/$(basename "$RESOURCE_BUNDLE")"

codesign --force --deep --sign - --options runtime "$APP_BUNDLE"
codesign --verify --deep --strict --verbose=2 "$APP_BUNDLE"
plutil -lint "$APP_BUNDLE/Contents/Info.plist"

ditto "$APP_BUNDLE" "$STAGING_DIR/$APP_NAME"
cp "$PACKAGE_DIR/Packaging/INSTALL.txt" "$STAGING_DIR/INSTALL.txt"
ditto -c -k --sequesterRsrc --keepParent "$APP_BUNDLE" "$ZIP_PATH"
hdiutil create -volname AICenter -srcfolder "$STAGING_DIR" -format UDZO "$DMG_PATH"

echo "App: $APP_BUNDLE"
echo "ZIP: $ZIP_PATH"
echo "DMG: $DMG_PATH"
