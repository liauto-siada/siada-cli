#!/bin/bash
set -euo pipefail

# Cross-build the Windows Siada desktop app directory on macOS/Linux.
# Produces a Siada/ directory matching siada_app/build-windows.ps1 output.
#
# Usage:
#   bash siada_app/build-windows-cross.sh [runtime_dir] [asar_cmd] [app_name] [output_parent] [arch]

runtime_arg="${1:-}"
asar_cmd="${2:-}"
app_name="${3:-Siada}"
source_dir="$(cd "$(dirname "$0")" && pwd)"
repo_root="$(cd "$source_dir/.." && pwd)"
output_parent="${4:-$source_dir/build}"
target_arch="${5:-x64}"

case "$target_arch" in
  x64|arm64) ;;
  *) printf 'Unsupported Windows target architecture: %s (expected x64 or arm64)\n' "$target_arch" >&2; exit 1 ;;
esac

output_dir="$output_parent/$app_name"
if [[ -e "$output_dir" ]]; then
  printf 'Existing app directory found at %s\n' "$output_dir" >&2
  exit 1
fi

if [[ "$(uname -s)" == Darwin ]]; then
  cache_base="$HOME/Library/Caches/Siada"
else
  cache_base="${XDG_CACHE_HOME:-$HOME/.cache}/siada"
fi

resolve_electron_version() {
  if [[ -n "${SIADA_WIN_ELECTRON_VERSION:-}" ]]; then
    printf '%s\n' "$SIADA_WIN_ELECTRON_VERSION"
    return
  fi
  # Match the Electron version bundled in an existing local macOS Siada.app when available.
  local app_candidate plist ver
  for app_candidate in "$HOME/Applications/Siada.app" "/Applications/Siada.app"; do
    plist="$app_candidate/Contents/Frameworks/Electron Framework.framework/Resources/Info.plist"
    if [[ -f "$plist" ]] && command -v /usr/libexec/PlistBuddy >/dev/null 2>&1; then
      ver="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleVersion' "$plist" 2>/dev/null || true)"
      if [[ -n "$ver" ]]; then
        printf '%s\n' "$ver"
        return
      fi
    fi
  done
  npm view electron version
}

resolve_windows_runtime() {
  local requested="${runtime_arg:-${SIADA_APP_WIN_RUNTIME:-}}"
  if [[ -n "$requested" ]]; then
    if [[ -f "$requested/electron.exe" || -f "$requested/Siada.exe" ]]; then
      printf '%s\n' "$requested"
      return
    fi
    printf 'No runnable Electron/Siada Windows runtime at %s\n' "$requested" >&2
    exit 1
  fi

  local electron_ver cache_root cached_dist
  electron_ver="$(resolve_electron_version)"
  cache_root="$cache_base/electron-win-$target_arch-$electron_ver"
  cached_dist="$cache_root/dist"
  if [[ ! -f "$cached_dist/electron.exe" ]]; then
    mkdir -p "$cache_root"
    local zip_name="electron-v${electron_ver}-win32-${target_arch}.zip"
    local mirror_base="${ELECTRON_MIRROR:-https://npmmirror.com/mirrors/electron/}"
    mirror_base="${mirror_base%/}"
    local zip_url="${mirror_base}/${electron_ver}/${zip_name}"
    local sums_url="${mirror_base}/${electron_ver}/SHASUMS256.txt"
    local tmp_zip tmp_sums tmp_extract expected_sha
    tmp_zip="$(mktemp "$cache_root/.download.XXXXXXXX.zip")"
    tmp_sums="$(mktemp "$cache_root/.shasums.XXXXXXXX.txt")"
    tmp_extract="$(mktemp -d "$cache_root/.extract.XXXXXXXX")"
    trap 'rm -rf "$tmp_zip" "$tmp_sums" "$tmp_extract"' RETURN
    printf 'Downloading Electron Windows runtime (%s, v%s) from %s...\n' \
      "$target_arch" "$electron_ver" "$zip_url" >&2
    curl -fsSL --retry 2 --max-time 300 "$zip_url" -o "$tmp_zip"
    curl -fsSL --retry 2 --max-time 60 "$sums_url" -o "$tmp_sums"
    expected_sha="$(awk -v name="*${zip_name}" '$2 == name { print $1 }' "$tmp_sums")"
    if [[ -z "$expected_sha" ]]; then
      printf 'Failed to find SHA-256 entry for %s in %s\n' "$zip_name" "$sums_url" >&2
      exit 1
    fi
    printf '%s  %s\n' "$expected_sha" "$tmp_zip" | shasum -a 256 -c >/dev/null
    unzip -q "$tmp_zip" -d "$tmp_extract"
    if [[ ! -f "$tmp_extract/electron.exe" ]]; then
      printf 'Extracted Electron runtime missing electron.exe\n' >&2
      exit 1
    fi
    rm -rf "$cached_dist"
    mv "$tmp_extract" "$cached_dist"
  fi
  printf '%s\n' "$cached_dist"
}

patch_windows_exe() {
  local build_dir="$1"
  local exe_path="$2"
  local png_path="$3"
  local version="$4"
  local product_name="$5"

  local resedit_version="3.1.1"
  local tool_root="$cache_base/tools/resedit-$resedit_version"
  local pkg_dir="$tool_root/node_modules/resedit"
  if [[ ! -f "$pkg_dir/package.json" ]]; then
    mkdir -p "$tool_root"
    printf 'Installing resedit@%s into %s...\n' "$resedit_version" "$tool_root" >&2
    npm --prefix "$tool_root" install "resedit@$resedit_version" --no-audit --no-fund >&2
  fi

  local size
  for size in 16 32 48 256; do
    if command -v sips >/dev/null 2>&1; then
      sips -z "$size" "$size" "$png_path" --out "$build_dir/icon-$size.png" >/dev/null
    else
      python3 - "$png_path" "$build_dir/icon-$size.png" "$size" <<'PY'
import sys
from PIL import Image
src, dst, sz = sys.argv[1], sys.argv[2], int(sys.argv[3])
Image.open(src).convert("RGBA").resize((sz, sz), Image.LANCZOS).save(dst, "PNG")
PY
    fi
  done

  local patcher="$build_dir/patch-exe.mjs"
  cat > "$patcher" <<'EOF'
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const [pkgDir, buildDir, exePath, version, productName] = process.argv.slice(2);
const pkgJson = JSON.parse(fs.readFileSync(path.join(pkgDir, "package.json"), "utf8"));
const entry = typeof pkgJson.exports === "string"
  ? pkgJson.exports
  : (pkgJson.exports?.["."]?.import || pkgJson.exports?.["."]?.default || pkgJson.module || pkgJson.main);
const resedit = await import(pathToFileURL(path.join(pkgDir, entry)).href);
const { NtExecutable, NtExecutableResource, Data, Resource } = resedit;

// Build PNG-in-ICO matching New-IconFromPng in build-windows.ps1
const sizes = [16, 32, 48, 256];
const pngBuffers = sizes.map((sz) => fs.readFileSync(path.join(buildDir, `icon-${sz}.png`)));
const header = Buffer.alloc(6 + 16 * sizes.length);
header.writeUInt16LE(0, 0);
header.writeUInt16LE(1, 2);
header.writeUInt16LE(sizes.length, 4);
let offset = header.length;
for (let i = 0; i < sizes.length; i += 1) {
  const dim = sizes[i] >= 256 ? 0 : sizes[i];
  const buf = pngBuffers[i];
  const pos = 6 + i * 16;
  header.writeUInt8(dim, pos);
  header.writeUInt8(dim, pos + 1);
  header.writeUInt8(0, pos + 2);
  header.writeUInt8(0, pos + 3);
  header.writeUInt16LE(1, pos + 4);
  header.writeUInt16LE(32, pos + 6);
  header.writeUInt32LE(buf.length, pos + 8);
  header.writeUInt32LE(offset, pos + 12);
  offset += buf.length;
}
const icoBuffer = Buffer.concat([header, ...pngBuffers]);

const exeData = fs.readFileSync(exePath);
const exe = NtExecutable.from(exeData);
const res = NtExecutableResource.from(exe);

const iconFile = Data.IconFile.from(icoBuffer);
const existingIconGroups = Resource.IconGroupEntry.fromEntries(res.entries);
const iconGroupId = existingIconGroups.length > 0 ? existingIconGroups[0].id : 1;
const iconLang = existingIconGroups.length > 0 ? existingIconGroups[0].lang : 1033;
Resource.IconGroupEntry.replaceIconsForResource(
  res.entries,
  iconGroupId,
  iconLang,
  iconFile.icons.map((item) => item.data)
);

const viList = Resource.VersionInfo.fromEntries(res.entries);
if (viList.length > 0) {
  const vi = viList[0];
  const parts = version.split(".").map((n) => Number.parseInt(n, 10) || 0);
  while (parts.length < 4) parts.push(0);
  vi.setFileVersion(parts[0], parts[1], parts[2], parts[3], 1033);
  vi.setProductVersion(parts[0], parts[1], parts[2], parts[3], 1033);
  for (const lang of vi.getAllLanguagesForStringValues()) {
    vi.setStringValues(lang, {
      ProductName: productName,
      FileDescription: productName,
      InternalName: productName,
      OriginalFilename: `${productName}.exe`,
      FileVersion: version,
      ProductVersion: version,
    });
  }
  vi.outputToResourceEntries(res.entries);
}

res.outputResource(exe);
fs.writeFileSync(exePath, Buffer.from(exe.generate()));
EOF

  node "$patcher" "$pkg_dir" "$build_dir" "$exe_path" "$version" "$product_name"
}

bundle_agent_desktop_windows() {
  local build_dir="$1"
  local resources_dir="$2"
  local version="1.3.1"
  local source_commit="b0b7277bea09b770ef9d1fb45aad667bc432cd57"
  local archive="$build_dir/agent-desktop-$version.tgz"
  local helpers_dir="$resources_dir/helpers"
  local licenses_dir="$resources_dir/licenses/agent-desktop"

  mkdir -p "$helpers_dir" "$licenses_dir"
  printf 'Fetching agent-desktop@%s for win32-%s...\n' "$version" "$target_arch"
  npm --prefix "$source_dir" pack "agent-desktop@$version" --ignore-scripts \
    --pack-destination "$build_dir" >/dev/null
  printf '%s  %s\n' \
    e6904a90591d07f54801645faa803c958a79fdf7a77f1507235e4f73893c367d8b98bc71a353e401bd162f2a649f2382733b88c2ecc5a7fad91c619ac0457e87 \
    "$archive" | shasum -a 512 -c >/dev/null

  tar -xOf "$archive" "package/bin/agent-desktop-win32-$target_arch.exe" \
    > "$helpers_dir/agent-desktop.exe"

  curl -fsSL --retry 2 --max-time 60 \
    "https://raw.githubusercontent.com/vercel-labs/agent-desktop/$source_commit/LICENSE" \
    -o "$licenses_dir/LICENSE"
  printf '%s  %s\n' cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30 \
    "$licenses_dir/LICENSE" | shasum -a 256 -c >/dev/null
  printf 'agent-desktop %s\nhttps://github.com/vercel-labs/agent-desktop/tree/%s\n' \
    "$version" "$source_commit" > "$licenses_dir/NOTICE"
  cp "$source_dir/licenses/agent-desktop-$version.txt" "$licenses_dir/THIRD-PARTY-LICENSES.txt"

  local rust_release="rustc-1.89.0-aarch64-apple-darwin"
  local rust_sha256="6d2cf6164bef00ff3d2c37ca0a0658ffb7c9c3178882a72d78e35abeba888860"
  local rust_dist_server="${RUSTUP_DIST_SERVER:-https://static.rust-lang.org}"
  local rust_cache="$cache_base/rust"
  local rust_archive="$rust_cache/$rust_release-$rust_sha256.tar.xz"
  if [[ -f "$rust_archive" ]] &&
      printf '%s  %s\n' "$rust_sha256" "$rust_archive" | shasum -a 256 -c --status; then
    printf 'Using cached Rust license archive (%s).\n' "$rust_release"
  else
    mkdir -p "$rust_cache"
    local rust_download
    rust_download="$(mktemp "$rust_cache/.download.XXXXXXXX")"
    curl -fsSL --retry 2 --max-time 120 \
      --url "${rust_dist_server%/}/dist/$rust_release.tar.xz" -o "$rust_download"
    if ! printf '%s  %s\n' "$rust_sha256" "$rust_download" | shasum -a 256 -c >/dev/null; then
      rm -f "$rust_download"
      exit 1
    fi
    mv -f "$rust_download" "$rust_archive"
  fi
  local rust_notices="$licenses_dir/rust-1.89.0"
  mkdir -p "$rust_notices"
  tar -xf "$rust_archive" -C "$rust_notices" --strip-components 5 \
    "$rust_release/rustc/share/doc/rust/COPYRIGHT-library.html" \
    "$rust_release/rustc/share/doc/rust/licenses"
}

build_dictation_helper_windows() {
  local resources_dir="$1"
  local helper_out="$resources_dir/helpers/siada-dictation-helper.exe"
  local helper_src="$source_dir/dictation-helper-win/main.cpp"
  mkdir -p "$resources_dir/helpers"

  if [[ -n "${SIADA_WIN_DICTATION_HELPER:-}" ]]; then
    if [[ ! -f "$SIADA_WIN_DICTATION_HELPER" ]]; then
      printf 'SIADA_WIN_DICTATION_HELPER not found: %s\n' "$SIADA_WIN_DICTATION_HELPER" >&2
      exit 1
    fi
    cp "$SIADA_WIN_DICTATION_HELPER" "$helper_out"
    printf 'Bundled prebuilt Windows dictation helper: %s\n' "$SIADA_WIN_DICTATION_HELPER"
    return
  fi

  local cxx=""
  if [[ "$target_arch" == x64 ]]; then
    cxx="$(command -v x86_64-w64-mingw32-g++ || true)"
  else
    cxx="$(command -v aarch64-w64-mingw32-g++ || true)"
  fi

  if [[ -n "$cxx" ]]; then
    printf 'Cross-compiling Windows dictation helper (%s) with %s...\n' "$target_arch" "$cxx"
    "$cxx" -std=c++17 -O2 -static -static-libgcc -static-libstdc++ \
      -DUNICODE -D_UNICODE \
      "$helper_src" -o "$helper_out" -luser32
    return
  fi

  local zig_target="x86_64-windows-gnu"
  if [[ "$target_arch" == arm64 ]]; then
    zig_target="aarch64-windows-gnu"
  fi

  if command -v zig >/dev/null 2>&1; then
    printf 'Cross-compiling Windows dictation helper (%s) with zig...\n' "$target_arch"
    zig c++ -target "$zig_target" -std=c++17 -O2 -DUNICODE -D_UNICODE \
      "$helper_src" -o "$helper_out" -luser32
    return
  fi

  local zig_venv="$cache_base/tools/ziglang-venv"
  if [[ ! -x "$zig_venv/bin/python" ]] && command -v uv >/dev/null 2>&1; then
    printf 'Installing cached ziglang cross-compiler into %s...\n' "$zig_venv"
    uv venv --python 3.12 "$zig_venv" >&2
    uv pip install --python "$zig_venv/bin/python" ziglang >&2
  fi
  if [[ -x "$zig_venv/bin/python" ]]; then
    printf 'Cross-compiling Windows dictation helper (%s) with cached ziglang...\n' "$target_arch"
    "$zig_venv/bin/python" -m ziglang c++ -target "$zig_target" -std=c++17 -O2 \
      -DUNICODE -D_UNICODE "$helper_src" -o "$helper_out" -luser32
    return
  fi

  cat >&2 <<EOF
Error: Cannot cross-compile siada-dictation-helper.exe ($target_arch).
Install uv (auto-fetches ziglang), zig, or mingw-w64, or set SIADA_WIN_DICTATION_HELPER=/path/to/siada-dictation-helper.exe.
EOF
  exit 1
}

runtime_dir="$(resolve_windows_runtime)"
version="$(node -e 'console.log(require(process.argv[1]).version)' "$source_dir/package.json")"

mkdir -p "$output_parent"
build_dir="$(mktemp -d "$output_parent/.siada-win-build.XXXXXXXX")"
trap 'rm -rf "$build_dir"' EXIT

stage_app="$build_dir/$app_name"
stage_resources="$stage_app/resources"
stage_source="$build_dir/source"
mkdir -p "$stage_app" "$stage_resources" "$stage_source"

for item in "$runtime_dir"/*; do
  base="$(basename "$item")"
  [[ "$base" == "resources" ]] && continue
  cp -R "$item" "$stage_app/$base"
done
if [[ -d "$runtime_dir/resources" ]]; then
  for item in "$runtime_dir/resources"/*; do
    [[ -e "$item" ]] || continue
    base="$(basename "$item")"
    case "$base" in
      app.asar|app.asar.unpacked|default_app.asar|helpers|licenses) continue ;;
    esac
    cp -R "$item" "$stage_resources/$base"
  done
fi

if [[ -f "$stage_app/electron.exe" ]]; then
  source_exe="$stage_app/electron.exe"
elif [[ -f "$stage_app/Siada.exe" ]]; then
  source_exe="$stage_app/Siada.exe"
else
  printf 'No Electron executable found in runtime %s\n' "$runtime_dir" >&2
  exit 1
fi
target_exe="$stage_app/$app_name.exe"
if [[ "$source_exe" != "$target_exe" ]]; then
  mv -f "$source_exe" "$target_exe"
fi

patch_windows_exe "$build_dir" "$target_exe" "$source_dir/siada-dock.png" "$version" "$app_name"
bundle_agent_desktop_windows "$build_dir" "$stage_resources"
build_dictation_helper_windows "$stage_resources"

main_files=(
  package.json main.cjs onboarding.cjs platform.cjs file-applications.cjs
  desktop-smoke.cjs task-dispatch.cjs task-window-preload.cjs
  settings-preload.cjs siada-task.py siada-journal.cjs
  journal-preload.bundle.cjs notch-chat.cjs dictation.cjs
  dictation-preload.cjs permission-guide.cjs permission-guide-preload.cjs
  voice-settings.cjs quick-note-window.cjs quick-note-preload.cjs siada-dock.png
)
for file_name in "${main_files[@]}"; do
  cp "$source_dir/$file_name" "$stage_source/$file_name"
done

mkdir -p "$stage_source/renderer/assets"
cp -R "$source_dir/renderer/." "$stage_source/renderer/"
for asset in dsh-icons.js scrollbars.css siada-theme.css; do
  cp "$repo_root/siada_ui/public/assets/$asset" "$stage_source/renderer/assets/$asset"
done

commit="$(git -C "$source_dir" rev-parse --short HEAD 2>/dev/null || echo unknown)"
branch="$(git -C "$source_dir" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
built_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
node -e '
const fs = require("node:fs");
const [out, version, commit, branch, builtAt] = process.argv.slice(1);
fs.writeFileSync(out, JSON.stringify({ version, commit, branch, builtAt }, null, 2));
' "$stage_source/build-info.json" "$version" "$commit" "$branch" "$built_at"

asar_out="$stage_resources/app.asar"
if [[ -n "$asar_cmd" ]]; then
  "$asar_cmd" pack "$stage_source" "$asar_out" --unpack siada-task.py
else
  npm exec --yes --package=@electron/asar@4.3.4 -- asar pack "$stage_source" "$asar_out" --unpack siada-task.py
fi

mv "$stage_app" "$output_dir"
printf 'Built Windows app (%s): %s\n' "$target_arch" "$output_dir"
