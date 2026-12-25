#!/bin/bash
# Build Siada Voice.app for embedding inside Siada.app/Contents/Helpers/Siada Voice.app.
#
# Usage:
#   build-macos.sh <destination_app_path> [--dev|--standalone] [--icon <icns>] [--mark <png>]
#
# Modes:
#   --dev         Compile only the Swift app bundle and point brain.json at siada_voice/.venv.
#   --standalone  Embed a relocatable standalone Python 3.12 runtime + skydive_agent + Silero VAD
#                 so the resulting Siada.app works on clean macOS machines with zero extra setup.
set -euo pipefail

if [[ "$(uname -s)" != Darwin ]]; then
  printf 'Siada Voice requires macOS.\n' >&2
  exit 1
fi

voice_root="$(cd "$(dirname "$0")/.." && pwd)"
repo_root="$(cd "$voice_root/.." && pwd)"

destination=""
mode="standalone"
icon_path=""
mark_path=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dev) mode="dev" ;;
    --standalone) mode="standalone" ;;
    --icon) icon_path="${2:-}"; shift ;;
    --mark) mark_path="${2:-}"; shift ;;
    -h|--help)
      printf 'Usage: %s <destination_app_path> [--dev|--standalone] [--icon <icns>] [--mark <png>]\n' "$0"
      exit 0
      ;;
    *)
      if [[ -z "$destination" ]]; then
        destination="$1"
      else
        printf 'Error: Unexpected argument: %s\n' "$1" >&2
        exit 1
      fi
      ;;
  esac
  shift
done

if [[ -z "$destination" ]]; then
  printf 'Error: destination path is required.\n' >&2
  exit 1
fi

if [[ -z "$mark_path" && -f "$repo_root/siada_app/siada-dock.png" ]]; then
  mark_path="$repo_root/siada_app/siada-dock.png"
fi
if [[ -n "$icon_path" && -f "$icon_path" ]]; then
  icon_path="$(cd "$(dirname "$icon_path")" && pwd)/$(basename "$icon_path")"
fi
if [[ -n "$mark_path" && -f "$mark_path" ]]; then
  mark_path="$(cd "$(dirname "$mark_path")" && pwd)/$(basename "$mark_path")"
fi

arch="$(uname -m)"
bundle_sensevoice="${SIADA_VOICE_BUNDLE_SENSEVOICE:-0}"
speaker_dir="$voice_root/models/speaker"
sign_identity="${SIADA_CODESIGN_IDENTITY:-${SKYDIVE_SIGN_ID:-}}"
if [[ -f "$repo_root/siada_app/macos-codesign.sh" ]]; then
  SIADA_CODESIGN_IDENTITY="$sign_identity"
  source "$repo_root/siada_app/macos-codesign.sh"
  sign_cache_key="$(siada_codesign_cache_key)"
else
  sign_cache_key="$sign_identity"
fi

# Compute deterministic content fingerprint for build caching (content-only hash so
# temporary build paths like Siada.icns inside mktemp staging still hit the cache).
fingerprint="$(
  {
    printf 'mode=%s arch=%s sensevoice=%s sign=%s\n' "$mode" "$arch" "$bundle_sensevoice" "$sign_cache_key"
    printf '%s\n' "$voice_root/scripts/prepare-speaker.sh"
    if [[ -d "$speaker_dir" ]]; then
      find "$speaker_dir" -type f ! -name '.DS_Store' | LC_ALL=C sort
    fi
    find "$voice_root/app/Sources" "$voice_root/app/Resources" "$voice_root/src" \
      -type f ! -name '.DS_Store' ! -path '*/__pycache__/*' | LC_ALL=C sort
    printf '%s\n' "$voice_root/app/Package.swift" "$voice_root/app/scripts/bundle.sh" \
      "$voice_root/scripts/build-macos.sh" "$voice_root/config.toml" "$voice_root/pyproject.toml"
    [[ -n "$icon_path" && -f "$icon_path" ]] && printf '%s\n' "$icon_path"
    [[ -n "$mark_path" && -f "$mark_path" ]] && printf '%s\n' "$mark_path"
  } | while IFS= read -r item; do
    if [[ -f "$item" ]]; then
      shasum -a 256 "$item" | awk '{print $1}'
    else
      printf '%s\n' "$item"
    fi
  done | shasum -a 256 | awk '{print substr($1, 1, 16)}'
)"

cache_dir="$voice_root/.build-cache/${mode}-${arch}-${fingerprint}"
cached_app="$cache_dir/Siada Voice.app"

copy_to_destination() {
  local src_app="$1"
  mkdir -p "$(dirname "$destination")"
  rm -rf "$destination"
  ditto "$src_app" "$destination"
  if [[ "$mode" == "dev" && -x "$voice_root/.venv/bin/python" ]]; then
    local support_dir="$HOME/Library/Application Support/Skydive-Agent"
    mkdir -p "$support_dir"
    cat > "$support_dir/brain.json" <<JSON
{
  "python": "$voice_root/.venv/bin/python",
  "root": "$voice_root"
}
JSON
  fi
}

if [[ -d "$cached_app" ]] && codesign --verify --deep --strict "$cached_app" >/dev/null 2>&1; then
  printf '==> Reusing cached Siada Voice.app (%s, %s)\n' "$mode" "$fingerprint"
  copy_to_destination "$cached_app"
  printf '%s\n' "$destination"
  exit 0
fi

stage="$(mktemp -d "${TMPDIR:-/tmp}/siada-voice-build.XXXXXXXX")"
trap 'rm -rf "$stage"' EXIT

printf '==> Building Siada Voice.app (%s, %s)...\n' "$mode" "$arch"
if [[ "$mode" == "standalone" ]]; then
  # Release bundles use SIADA_CODESIGN_IDENTITY / SKYDIVE_SIGN_ID when provided
  # (preserving macOS TCC grants across upgrades), falling back to ad-hoc (`-`).
  # Disable auto-probing local developer identities so release builds never pick up
  # an arbitrary machine-local self-signed certificate unintentionally.
  SKYDIVE_SKIP_BRAIN_JSON=1 \
  SKYDIVE_NO_AUTO_LOCAL_SIGN=1 \
  SKYDIVE_SIGN_ID="$sign_identity" \
  SIADA_VOICE_ICON="$icon_path" \
  SIADA_VOICE_MARK="$mark_path" \
    bash "$voice_root/app/scripts/bundle.sh"
else
  SKYDIVE_SIGN_ID="$sign_identity" \
  SIADA_VOICE_ICON="$icon_path" \
  SIADA_VOICE_MARK="$mark_path" \
    bash "$voice_root/app/scripts/bundle.sh"
fi

staged_app="$stage/Siada Voice.app"
ditto "$voice_root/app/build/Siada Voice.app" "$staged_app"

if [[ "$mode" == "standalone" ]]; then
  backend_dir="$staged_app/Contents/Resources/backend"
  mkdir -p "$backend_dir/models"
  cp "$voice_root/config.toml" "$backend_dir/config.toml"

  # Locate or install a relocatable standalone Python 3.12 managed by uv.
  if ! command -v uv >/dev/null 2>&1; then
    printf 'Error: uv is required to bundle standalone Python 3.12 for Siada Voice.app.\n' >&2
    exit 1
  fi
  # Ignore active conda/virtualenv prefixes so uv selects its standalone relocatable Python
  # instead of copying an entire conda base installation into the app bundle.
  managed_py="$(env -u CONDA_PREFIX -u VIRTUAL_ENV uv python find --managed-python --system 3.12 2>/dev/null || true)"
  if [[ -z "$managed_py" || ! -x "$managed_py" ]]; then
    uv python install 3.12
    managed_py="$(env -u CONDA_PREFIX -u VIRTUAL_ENV uv python find --managed-python --system 3.12)"
  fi
  managed_py_real="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$managed_py")"
  managed_py_home="$(cd "$(dirname "$managed_py_real")/.." && pwd)"

  printf '==> Embedding relocatable Python from %s\n' "$managed_py_home"
  ditto "$managed_py_home" "$backend_dir/python"
  rm -f "$backend_dir/python/lib/python3.12/EXTERNALLY-MANAGED"
  embed_py="$backend_dir/python/bin/python3"

  # Install non-editable skydive_agent + runtime wheels into the embedded Python.
  pkg_src="$stage/pkg_src"
  mkdir -p "$pkg_src"
  cp "$voice_root/pyproject.toml" "$voice_root/README.md" "$voice_root/LICENSE" "$pkg_src/"
  rsync -a --exclude '__pycache__' --exclude '*.pyc' --exclude '*.pyo' \
    --exclude '*.egg-info' --exclude '.DS_Store' "$voice_root/src" "$pkg_src/"

  uv pip install --break-system-packages --python "$embed_py" "$pkg_src"

  # Bundle lightweight Silero VAD ONNX (~1.8 MB) for offline neural VAD.
  silero_onnx="$("$embed_py" -c 'from skydive_agent.audio.vad import _locate_silero_onnx; p = _locate_silero_onnx(); print(p if p and p.is_file() else "")' 2>/dev/null || true)"
  if [[ -z "$silero_onnx" && -x "$voice_root/.venv/bin/python" ]]; then
    silero_onnx="$("$voice_root/.venv/bin/python" -c 'from skydive_agent.audio.vad import _locate_silero_onnx; p = _locate_silero_onnx(); print(p if p and p.is_file() else "")' 2>/dev/null || true)"
  fi
  if [[ -z "$silero_onnx" ]]; then
    uv pip install --break-system-packages --python "$embed_py" --no-deps silero-vad
    silero_onnx="$("$embed_py" -c 'from skydive_agent.audio.vad import _locate_silero_onnx; p = _locate_silero_onnx(); print(p if p and p.is_file() else "")')"
    if [[ -n "$silero_onnx" && -f "$silero_onnx" ]]; then
      cp "$silero_onnx" "$backend_dir/models/silero_vad.onnx"
    fi
    uv pip uninstall --break-system-packages --python "$embed_py" silero-vad || true
  elif [[ -f "$silero_onnx" ]]; then
    cp "$silero_onnx" "$backend_dir/models/silero_vad.onnx"
  fi

  if [[ -f "$speaker_dir/LICENSE" ]] || compgen -G "$speaker_dir/*.onnx" >/dev/null; then
    bash "$voice_root/scripts/prepare-speaker.sh" --bundle "$backend_dir"
  fi

  # Optional offline SenseVoice-Small int8 weights (disabled by default since Siada streaming ASR is built in).
  if [[ "$bundle_sensevoice" == "1" ]]; then
    sv_cache="$HOME/Library/Application Support/Skydive-Agent/models/sensevoice"
    mkdir -p "$backend_dir/models/sensevoice"
    for fname in tokens.txt model.int8.onnx; do
      if [[ -s "$sv_cache/$fname" ]]; then
        cp "$sv_cache/$fname" "$backend_dir/models/sensevoice/$fname"
      fi
    done
  fi

  # Trim headers, Tcl/Tk, tests, and non-relocatable script wrappers.
  rm -rf \
    "$backend_dir/python/include" \
    "$backend_dir/python/share" \
    "$backend_dir/python/lib/pkgconfig" \
    "$backend_dir/python/lib/tcl"* \
    "$backend_dir/python/lib/tk"* \
    "$backend_dir/python/lib/itcl"* \
    "$backend_dir/python/lib/thread"* \
    "$backend_dir/python/lib/libtcl"* \
    "$backend_dir/python/lib/libtk"* \
    "$backend_dir/python/lib/python3.12/tkinter" \
    "$backend_dir/python/lib/python3.12/idlelib" \
    "$backend_dir/python/lib/python3.12/turtledemo" \
    "$backend_dir/python/lib/python3.12/test" \
    "$backend_dir/python/lib/python3.12/ensurepip" \
    "$backend_dir/python/lib/python3.12/lib2to3" \
    "$backend_dir/python/lib/python3.12/config-"*
  find "$backend_dir/python/bin" -mindepth 1 -maxdepth 1 ! -name 'python*' -exec rm -f {} +
  find "$backend_dir/python" -name '__pycache__' -type d -prune -exec rm -rf {} +
  find "$backend_dir/python" -name '*.pyc' -delete
  find "$backend_dir/python" -name '*.a' -delete

  "$embed_py" -m compileall -q -f -p / "$backend_dir/python/lib/python3.12" || true

  # Rewrite uv's build-machine install_name on libpython3.12.dylib back to @rpath
  # so no local /Users/... path leaks into the distributable app bundle.
  if [[ -f "$backend_dir/python/lib/libpython3.12.dylib" ]]; then
    install_name_tool -id "@rpath/libpython3.12.dylib" "$backend_dir/python/lib/libpython3.12.dylib"
  fi

  # Audit Mach-O relocatability and sign all nested binaries.
  sign_id="${sign_identity:--}"
  codesign_flags=(--force --sign "$sign_id")
  if [[ -n "$sign_identity" && "$sign_identity" != "-" ]]; then
    if declare -F siada_codesign_is_apple_issued >/dev/null 2>&1; then
      ts_flag="$(siada_codesign_timestamp_flag)"
      if siada_codesign_is_apple_issued "$sign_identity"; then
        codesign_flags=(--force --options runtime "$ts_flag" --sign "$sign_id")
      else
        codesign_flags=(--force "$ts_flag" --sign "$sign_id")
      fi
    elif [[ "$sign_identity" == "Developer ID Application:"* || "$sign_identity" == "Apple Distribution:"* || "$sign_identity" == "Apple Development:"* ]]; then
      codesign_flags=(--force --options runtime --timestamp --sign "$sign_id")
    else
      codesign_flags=(--force --timestamp=none --sign "$sign_id")
    fi
    if [[ -n "${SIADA_CODESIGN_KEYCHAIN:-}" ]]; then
      codesign_flags+=(--keychain "$SIADA_CODESIGN_KEYCHAIN")
    fi
  fi
  while IFS= read -r -d '' bin_file; do
    if file -b "$bin_file" | grep -q "Mach-O"; then
      if otool -L "$bin_file" | grep -Fq "$managed_py_home/lib/libpython3.12.dylib"; then
        install_name_tool -change "$managed_py_home/lib/libpython3.12.dylib" "@rpath/libpython3.12.dylib" "$bin_file"
      fi
      bad_links="$(otool -L "$bin_file" | tail -n +2 | awk '{print $1}' | grep -E '^(/opt/homebrew|/usr/local|/Users/|/Library/Frameworks/Python)' || true)"
      if [[ -n "$bad_links" ]]; then
        printf 'Error: Non-relocatable dylib link in %s:\n%s\n' "$bin_file" "$bad_links" >&2
        exit 1
      fi
      codesign "${codesign_flags[@]}" "$bin_file" >/dev/null
    fi
  done < <(find "$backend_dir/python" -type f -print0)

  codesign "${codesign_flags[@]}" --entitlements "$voice_root/app/Resources/MiniSkydive.entitlements" \
    "$staged_app"
  codesign --verify --deep --strict "$staged_app"
fi

# Smoke-verify bundled standalone runtime can import skydive_agent cleanly.
if [[ "$mode" == "standalone" ]]; then
  "$staged_app/Contents/Resources/backend/python/bin/python3" -B -c "import skydive_agent, skydive_agent.api.server, skydive_agent.llm.siada_bridge"
fi

mkdir -p "$cache_dir"
rm -rf "$cached_app"
ditto "$staged_app" "$cached_app"

copy_to_destination "$cached_app"
printf '%s\n' "$destination"
