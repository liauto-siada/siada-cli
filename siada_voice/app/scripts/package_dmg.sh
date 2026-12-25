#!/bin/bash
# Build a self-contained, zero-download macOS All-in-One .dmg installer for MiniSkydive
# (native Swift app + relocatable standalone Python 3.12 + pre-installed runtime wheels + Silero VAD).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
ROOT="$(cd "$APP_DIR/.." && pwd)"

ARCH="$(uname -m)"
VOL_NAME="${SKYDIVE_VOL_NAME:-MiniSkydive}"
APP_NAME="${SKYDIVE_APP_NAME:-MiniSkydive.app}"
OUT_DIR="$ROOT/dist"
DMG_NAME="${SKYDIVE_DMG_NAME:-MiniSkydive-macOS-${ARCH}.dmg}"
DMG_PATH="$OUT_DIR/$DMG_NAME"

# Only use an explicit Apple Developer ID if provided via SKYDIVE_SIGN_ID;
# otherwise use universal Apple Silicon ad-hoc signing (`-`) so the DMG runs on ANY user's Mac.
SIGN_ID="${SKYDIVE_SIGN_ID:-}"

PBS_TAG="${SKYDIVE_PBS_TAG:-20261215}"
PBS_PYVER="${SKYDIVE_PBS_PYVER:-3.12.16}"
if [ "$ARCH" = "arm64" ]; then
  PBS_TRIPLE="aarch64-apple-darwin"
else
  PBS_TRIPLE="x86_64-apple-darwin"
fi
PBS_TARBALL="cpython-${PBS_PYVER}+${PBS_TAG}-${PBS_TRIPLE}-install_only_stripped.tar.gz"
PBS_URL="https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_TAG}/cpython-${PBS_PYVER}%2B${PBS_TAG}-${PBS_TRIPLE}-install_only_stripped.tar.gz"
CACHE_DIR="${SKYDIVE_BUILD_CACHE:-$HOME/.cache/miniskydive-build}"
CACHED_PBS="$CACHE_DIR/$PBS_TARBALL"

echo "==> Step 1/5: Building Release app bundle"
"$SCRIPT_DIR/bundle.sh"

mkdir -p "$OUT_DIR" "$CACHE_DIR"
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/miniskydive-dmg.XXXXXXXX")"
trap 'rm -rf "$STAGE"' EXIT

DMG_ROOT="$STAGE/dmg"
mkdir -p "$DMG_ROOT"

echo "==> Step 2/5: Staging $APP_NAME with self-contained relocatable Python 3.12 runtime"
DEST_APP="$DMG_ROOT/$APP_NAME"
cp -R "$APP_DIR/build/MiniSkydive.app" "$DEST_APP"

BACKEND_DIR="$DEST_APP/Contents/Resources/backend"
mkdir -p "$BACKEND_DIR" "$BACKEND_DIR/models"
cp "$ROOT/config.toml" "$BACKEND_DIR/config.toml"

# Bundle lightweight Silero VAD ONNX (~1.8 MB) directly so local VAD works offline out of the box
if [ -x "$ROOT/.venv/bin/python" ]; then
  SILERO_ONNX="$("$ROOT/.venv/bin/python" -c 'from skydive_agent.audio.vad import _locate_silero_onnx; print(_locate_silero_onnx())' 2>/dev/null || true)"
  if [ -n "$SILERO_ONNX" ] && [ -f "$SILERO_ONNX" ]; then
    cp "$SILERO_ONNX" "$BACKEND_DIR/models/silero_vad.onnx"
  fi
fi

# Bundle SenseVoice-Small int8 offline weights BY DEFAULT (`SKYDIVE_BUNDLE_SENSEVOICE=1`)
# so any clean Mac detects & transcribes speech offline in ~20ms with ZERO HuggingFace download or hang!
SENSEVOICE_CACHE="$HOME/Library/Application Support/Skydive-Agent/models/sensevoice"
BUILD_SV_CACHE="$CACHE_DIR/sensevoice"
if [ "${SKYDIVE_BUNDLE_SENSEVOICE:-1}" = "1" ]; then
  mkdir -p "$BACKEND_DIR/models/sensevoice" "$BUILD_SV_CACHE"
  for fname in tokens.txt model.int8.onnx; do
    if [ -s "$SENSEVOICE_CACHE/$fname" ]; then
      cp "$SENSEVOICE_CACHE/$fname" "$BACKEND_DIR/models/sensevoice/$fname"
    elif [ -s "$BUILD_SV_CACHE/$fname" ]; then
      cp "$BUILD_SV_CACHE/$fname" "$BACKEND_DIR/models/sensevoice/$fname"
    else
      echo "    Fetching SenseVoice-Small ($fname) into build cache..."
      curl -fL --retry 3 -o "$BUILD_SV_CACHE/$fname.part" \
        "https://hf-mirror.com/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main/$fname" \
        || curl -fL --retry 3 -o "$BUILD_SV_CACHE/$fname.part" \
        "https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main/$fname"
      mv "$BUILD_SV_CACHE/$fname.part" "$BUILD_SV_CACHE/$fname"
      cp "$BUILD_SV_CACHE/$fname" "$BACKEND_DIR/models/sensevoice/$fname"
    fi
  done
fi

# Fetch relocatable python-build-standalone tarball once (cached in ~/.cache/miniskydive-build)
if [ ! -s "$CACHED_PBS" ]; then
  echo "    Downloading relocatable Python ($PBS_TARBALL)..."
  curl -fL --retry 3 -o "$CACHED_PBS.part" "$PBS_URL"
  mv "$CACHED_PBS.part" "$CACHED_PBS"
fi

tar -xzf "$CACHED_PBS" -C "$BACKEND_DIR"
EMBED_PY="$BACKEND_DIR/python/bin/python3"

# Build & install clean non-editable skydive_agent + runtime wheels into bundled site-packages
PKG_SRC="$STAGE/pkg_src"
mkdir -p "$PKG_SRC"
cp "$ROOT/pyproject.toml" "$ROOT/README.md" "$ROOT/LICENSE" "$PKG_SRC/"
rsync -a --exclude '__pycache__' --exclude '*.pyc' --exclude '*.pyo' --exclude '*.egg-info' --exclude '.DS_Store' \
  "$ROOT/src" "$PKG_SRC/"

PYPI_FALLBACK="https://pypi.tuna.tsinghua.edu.cn/simple"
"$EMBED_PY" -m pip install --quiet --disable-pip-version-check "$PKG_SRC" \
  || "$EMBED_PY" -m pip install --quiet --disable-pip-version-check -i "$PYPI_FALLBACK" "$PKG_SRC"

if [ ! -f "$BACKEND_DIR/models/silero_vad.onnx" ]; then
  "$EMBED_PY" -m pip install --quiet --no-deps silero-vad \
    || "$EMBED_PY" -m pip install --quiet -i "$PYPI_FALLBACK" --no-deps silero-vad
  SILERO_FOUND="$("$EMBED_PY" -c 'from skydive_agent.audio.vad import _locate_silero_onnx; print(_locate_silero_onnx())')"
  cp "$SILERO_FOUND" "$BACKEND_DIR/models/silero_vad.onnx"
  "$EMBED_PY" -m pip uninstall -y --quiet silero-vad || true
fi

# Strip build-only packages, headers, Tcl/Tk, tests, and non-relocatable CLI script wrappers
"$EMBED_PY" -m pip uninstall -y --quiet pip setuptools wheel 2>/dev/null || true
rm -rf \
  "$BACKEND_DIR/python/include" \
  "$BACKEND_DIR/python/share" \
  "$BACKEND_DIR/python/lib/pkgconfig" \
  "$BACKEND_DIR/python/lib/tcl"* \
  "$BACKEND_DIR/python/lib/tk"* \
  "$BACKEND_DIR/python/lib/itcl"* \
  "$BACKEND_DIR/python/lib/thread"* \
  "$BACKEND_DIR/python/lib/libtcl"* \
  "$BACKEND_DIR/python/lib/libtk"* \
  "$BACKEND_DIR/python/lib/python3.12/tkinter" \
  "$BACKEND_DIR/python/lib/python3.12/idlelib" \
  "$BACKEND_DIR/python/lib/python3.12/turtledemo" \
  "$BACKEND_DIR/python/lib/python3.12/test" \
  "$BACKEND_DIR/python/lib/python3.12/ensurepip" \
  "$BACKEND_DIR/python/lib/python3.12/lib2to3" \
  "$BACKEND_DIR/python/lib/python3.12/config-"*

# Keep ONLY python3.12 binary and relative symlinks python3 / python in bin/ (no hardcoded shebang scripts)
find "$BACKEND_DIR/python/bin" -mindepth 1 -maxdepth 1 ! -name 'python*' -exec rm -f {} +
find "$BACKEND_DIR/python" -name '__pycache__' -type d -prune -exec rm -rf {} +
find "$BACKEND_DIR/python" -name '*.pyc' -delete
find "$BACKEND_DIR/python" -name '*.a' -delete

# Pre-compile deterministic relative .pyc bytecode BEFORE codesign so startup is instant
# and runtime (-B / PYTHONDONTWRITEBYTECODE=1) never mutates the signed .app bundle!
"$EMBED_PY" -m compileall -q -f -p / "$BACKEND_DIR/python/lib/python3.12" || true

# Verify relocatability: ZERO Mach-O binary inside backend/python may link against /opt/homebrew, /usr/local, or /Users/*
echo "==> Step 3/5: Auditing Mach-O relocatability & signing nested binaries"
while IFS= read -r -d '' f; do
  if file -b "$f" | grep -q "Mach-O"; then
    BAD_LINKS="$(otool -L "$f" | tail -n +2 | awk '{print $1}' | grep -E '^(/opt/homebrew|/usr/local|/Users/|/Library/Frameworks/Python)' || true)"
    if [ -n "$BAD_LINKS" ]; then
      echo "[ERR] Non-relocatable dylib link in $f:" >&2
      echo "$BAD_LINKS" >&2
      exit 1
    fi
    if [ -n "$SIGN_ID" ]; then
      codesign --force --options runtime --timestamp --entitlements "$APP_DIR/Resources/MiniSkydive.entitlements" --sign "$SIGN_ID" "$f"
    else
      codesign --force --entitlements "$APP_DIR/Resources/MiniSkydive.entitlements" --sign - "$f"
    fi
  fi
done < <(find "$BACKEND_DIR/python" -type f -print0)

# Sign the outer .app bundle cleanly and verify strict signature + Info.plist
if [ -n "$SIGN_ID" ]; then
  codesign --force --options runtime --timestamp --entitlements "$APP_DIR/Resources/MiniSkydive.entitlements" --sign "$SIGN_ID" "$DEST_APP"
else
  codesign --force --entitlements "$APP_DIR/Resources/MiniSkydive.entitlements" --sign - "$DEST_APP"
fi
codesign --verify --deep --strict "$DEST_APP"
plutil -lint "$DEST_APP/Contents/Info.plist" >/dev/null
test -s "$BACKEND_DIR/models/silero_vad.onnx"
if [ "${SKYDIVE_BUNDLE_SENSEVOICE:-1}" = "1" ]; then
  test -s "$BACKEND_DIR/models/sensevoice/model.int8.onnx"
  test -s "$BACKEND_DIR/models/sensevoice/tokens.txt"
fi

# Standard macOS DMG layout: App + Applications symlink + Quick Start note
ln -s /Applications "$DMG_ROOT/Applications"

cat > "$DMG_ROOT/Quick Start.txt" <<'TXT'
MiniSkydive — You Speak, I Act (macOS 14+)
===========================================

1. Drag "MiniSkydive.app" into "Applications".
2. Open MiniSkydive from Applications:
   - Fully self-contained: Python 3.12, Silero VAD, and runtime libraries are
     pre-bundled inside MiniSkydive.app (no Xcode, no Python install needed).
   - If macOS Gatekeeper prompts on first launch, right-click MiniSkydive.app
     and choose "Open".
3. Grant macOS permissions when prompted:
   - Screen Recording
   - Accessibility
   - Microphone
4. Click "API" in the menu bar (or Settings -> API & Model) to configure your
   OpenAI-compatible Vision LLM Base URL, Model, and API Key.

Shortcuts:
  Ctrl+Space  Mute / resume 7x24 voice listening
  Opt+Space   Show / hide the floating bar
  Opt+D       Toggle on-screen Metal drawing mode
  Esc         Clear screen ink / stop current task
  Esc x 2     Pause 7x24 session
TXT

if [ -f "$APP_DIR/Resources/AppIcon.icns" ]; then
  cp "$APP_DIR/Resources/AppIcon.icns" "$DMG_ROOT/.VolumeIcon.icns"
  if command -v SetFile >/dev/null 2>&1; then
    SetFile -a C "$DMG_ROOT" || true
  fi
fi

echo "==> Step 4/5: Creating compressed UDZO disk image -> $DMG_PATH"
rm -f "$DMG_PATH"
hdiutil create \
  -volname "$VOL_NAME" \
  -srcfolder "$DMG_ROOT" \
  -ov \
  -format UDZO \
  -imagekey zlib-level=9 \
  "$DMG_PATH"

echo "==> Step 5/5: Verifying disk image integrity"
hdiutil verify "$DMG_PATH"
SIZE="$(du -h "$DMG_PATH" | awk '{print $1}')"
SHA="$(shasum -a 256 "$DMG_PATH" | awk '{print $1}')"
echo "==> All-in-One DMG ready: $DMG_PATH ($SIZE)"
echo "    SHA-256: $SHA"
