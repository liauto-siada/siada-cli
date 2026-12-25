#!/bin/bash
# Build MiniSkydive.app into app/build/ and register the local Python brain path.
set -eu
cd "$(dirname "$0")/.."
ROOT="$(cd .. && pwd)"

CONFIG="${SKYDIVE_CONFIG:-release}"
SIGN_ID="${SKYDIVE_SIGN_ID:-}"
LOCAL_SIGN_ID=""
if [ "${SKYDIVE_NO_AUTO_LOCAL_SIGN:-0}" != "1" ]; then
  LOCAL_SIGN_ID="$(security find-identity -v -p codesigning 2>/dev/null | awk '/"Siada Voice Local Development"/ {print $2; exit}')"
  if [ -z "$SIGN_ID" ]; then
    SIGN_ID="$LOCAL_SIGN_ID"
    if [ -z "$SIGN_ID" ]; then
      # Compatibility with the existing upstream development identity.
      SIGN_ID="$(security find-identity -v -p codesigning 2>/dev/null | awk '/"Skydive-Agent Dev"/ {print $2; exit}')"
    fi
  fi
fi
OUT="build"

mkdir -p "$OUT"
stage="$(mktemp -d "$PWD/$OUT/.bundle.XXXXXXXX")"
trap 'rm -rf "$stage"' EXIT
build_with_swiftpm() {
  echo "==> Building MiniSkydiveApp with SwiftPM ($CONFIG)"
  swift build -c "$CONFIG" --product MiniSkydiveApp &&
    BIN="$(swift build -c "$CONFIG" --show-bin-path)"
}

if [[ ${SKYDIVE_USE_SWIFTC:-0} != 1 ]] && build_with_swiftpm 2>"$stage/swiftpm.log"; then
  cat "$stage/swiftpm.log" >&2
else
  if [[ -s "$stage/swiftpm.log" ]]; then
    if grep -q '^dyld\[' "$stage/swiftpm.log"; then
      echo "==> SwiftPM failed to load (dyld). Falling back to the Swift compiler." >&2
    else
      cat "$stage/swiftpm.log" >&2
    fi
  fi
  echo "==> Building MiniSkydiveApp with swiftc ($CONFIG)"
  BIN="$stage"
  target="$(uname -m)-apple-macosx14.0"
  SDKROOT="$(xcrun --show-sdk-path)"
  # CLT can have a newer, incompatible beta SDK next to its supported SDK.
  # Use the toolchain's default symlink if xcrun selected that newer SDK.
  default_sdk="$(dirname "$SDKROOT")/MacOSX.sdk"
  if [[ -d "$default_sdk" && ! "$SDKROOT" -ef "$default_sdk" ]] &&
     ! swiftc -sdk "$SDKROOT" -target "$target" -typecheck - </dev/null >/dev/null 2>&1; then
    SDKROOT="$default_sdk"
  fi
  export SDKROOT
  flags=(-sdk "$SDKROOT" -target "$target" -swift-version 5 -I "$BIN")
  if [[ "$CONFIG" == debug ]]; then
    flags+=(-Onone -g -D DEBUG)
  else
    flags+=(-O)
  fi
  shopt -s nullglob
  for module in MiniSkydiveKit; do
    echo "==> Compiling $module"
    swiftc "${flags[@]}" -module-name "$module" -parse-as-library \
      -emit-module -emit-module-path "$BIN/$module.swiftmodule" \
      -emit-library -static -o "$BIN/lib$module.a" Sources/"$module"/*/*.swift
  done
  swiftc "${flags[@]}" -module-name MiniSkydiveApp Sources/MiniSkydiveApp/*.swift \
    -L "$BIN" -lMiniSkydiveKit -framework ScreenCaptureKit \
    -framework AVFoundation -framework ApplicationServices -framework AppKit \
    -framework Carbon -framework Security -framework Metal -framework MetalKit \
    -framework QuartzCore -framework CoreText -framework NaturalLanguage -o "$BIN/MiniSkydiveApp"
fi

APP="$OUT/Siada Voice.app"
rm -rf "$APP" "$OUT/Skydive-Agent.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BIN/MiniSkydiveApp" "$APP/Contents/MacOS/SiadaVoice"
cp "Resources/MiniSkydive-Info.plist" "$APP/Contents/Info.plist"
if [ ! -f "Resources/AppIcon.icns" ] && [ -x "$ROOT/.venv/bin/python" ]; then
  "$ROOT/.venv/bin/python" "scripts/make_icon.py"
fi
if [ -n "${SIADA_VOICE_ICON:-}" ]; then
  cp "$SIADA_VOICE_ICON" "$APP/Contents/Resources/AppIcon.icns"
elif [ -f "Resources/AppIcon.icns" ]; then
  cp "Resources/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"
fi
if [ -n "${SIADA_VOICE_MARK:-}" ]; then
  cp "$SIADA_VOICE_MARK" "$APP/Contents/Resources/BrandMark.png"
elif [ -f "Resources/BrandMark.png" ]; then
  cp "Resources/BrandMark.png" "$APP/Contents/Resources/BrandMark.png"
fi
printf 'APPL????' > "$APP/Contents/PkgInfo"

if [ -n "$SIGN_ID" ] && [ "$SIGN_ID" != "-" ]; then
  USE_RUNTIME=0
  if [ -f "$ROOT/../siada_app/macos-codesign.sh" ]; then
    SIADA_CODESIGN_IDENTITY="$SIGN_ID"
    # shellcheck source=../../../siada_app/macos-codesign.sh
    source "$ROOT/../siada_app/macos-codesign.sh"
    TS_FLAG="$(siada_codesign_timestamp_flag)"
    if siada_codesign_is_apple_issued "$SIGN_ID"; then
      USE_RUNTIME=1
    fi
  elif [[ "$SIGN_ID" == "Developer ID Application:"* || "$SIGN_ID" == "Apple Distribution:"* || "$SIGN_ID" == "Apple Development:"* ]]; then
    TS_FLAG="--timestamp"
    USE_RUNTIME=1
  else
    # Self-signed and local development identities have no Apple Team ID and do not
    # use Apple's TSA or Hardened Runtime library validation.
    TS_FLAG="--timestamp=none"
  fi
  SIGN_ARGS=(--force "$TS_FLAG")
  if [ "$USE_RUNTIME" -eq 1 ]; then
    SIGN_ARGS+=(--options runtime)
  fi
  if [ -n "${SIADA_CODESIGN_KEYCHAIN:-}" ]; then
    SIGN_ARGS+=(--keychain "$SIADA_CODESIGN_KEYCHAIN")
  fi
  codesign "${SIGN_ARGS[@]}" --entitlements "Resources/MiniSkydive.entitlements" --sign "$SIGN_ID" "$APP"
else
  echo "[WARN] No persistent signing identity; macOS permissions may need to be granted again after each build." >&2
  codesign --force --options runtime --entitlements "Resources/MiniSkydive.entitlements" --sign - "$APP"
fi
codesign --verify --strict "$APP"
plutil -lint "$APP/Contents/Info.plist" >/dev/null

# Register the project root & venv Python so MiniSkydive.app always finds its brain
if [ "${SKYDIVE_SKIP_BRAIN_JSON:-0}" != "1" ]; then
  SUPPORT_DIR="$HOME/Library/Application Support/Skydive-Agent"
  mkdir -p "$SUPPORT_DIR"
  cat > "$SUPPORT_DIR/brain.json" <<JSON
{
  "python": "$ROOT/.venv/bin/python",
  "root": "$ROOT"
}
JSON
fi

echo "==> done: $ROOT/app/$APP"
if [ "${SKYDIVE_SKIP_BRAIN_JSON:-0}" != "1" ]; then
  echo "    registered brain: $ROOT/.venv/bin/python"
fi
