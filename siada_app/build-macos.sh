#!/bin/bash
set -euo pipefail

source_dir="$(cd "$(dirname "$0")" && pwd)"
recovery_dir="$(dirname "$source_dir")"
source "$source_dir/macos-runtime.sh"
source "$source_dir/macos-codesign.sh"
siada_codesign_require_cert_if_needed
runtime="$(resolve_macos_runtime "${1:-}")"
asar="${2-asar}"
app_name="${3:-Siada}"
bundle_id="${4:-ai.siada.desktop}"
output="${5:-$recovery_dir}/$app_name.app"
mode="${6:-}"
asar_command=("$asar")
if [[ -z "$asar" ]]; then
  asar_command=(npm exec --yes --package=@electron/asar@4.3.4 -- asar)
fi
if [[ -e "$output" ]]; then
  printf 'Existing app found at %s\n' "$output" >&2
  exit 1
fi
build_dir="$(mktemp -d "$recovery_dir/.siada-app-build.XXXXXX")"
trap 'rm -rf "$build_dir"' EXIT
contents="$build_dir/$app_name.app/Contents"
mkdir -p "$contents/MacOS" "$contents/Resources" "$contents/Helpers" "$build_dir/source"
runtime_plist="$runtime/Contents/Info.plist"
runtime_executable="$(plutil -extract CFBundleExecutable raw "$runtime_plist")"
runtime_name="$(plutil -extract CFBundleName raw "$runtime_plist")"
ditto "$runtime/Contents/MacOS/$runtime_executable" "$contents/MacOS/Siada"
ditto "$runtime/Contents/Frameworks" "$contents/Frameworks"
if ! siada_codesign_is_adhoc || [[ "$runtime_name" == Electron ]]; then
  for framework in "$contents/Frameworks/"*.framework; do
    [[ -d "$framework" ]] || continue
    siada_codesign_framework "$framework"
  done
fi
for helper in "$contents/Frameworks/$runtime_name Helper"*.app; do
  [[ -d "$helper" ]] || continue
  helper_name="$(basename "$helper" .app)"
  branded_name="Siada${helper_name#"$runtime_name"}"
  helper_plist="$helper/Contents/Info.plist"
  # macOS plutil writes missing-key errors to stdout; assign fallback outside $() to avoid capturing error text.
  helper_executable="$(plutil -extract CFBundleExecutable raw "$helper_plist" 2>/dev/null)" || helper_executable="$helper_name"
  if [[ "$helper_executable" != "$branded_name" ]]; then
    mv "$helper/Contents/MacOS/$helper_executable" "$helper/Contents/MacOS/$branded_name"
  fi
  plutil -replace CFBundleExecutable -string "$branded_name" "$helper_plist"
  plutil -replace CFBundleName -string "$branded_name" "$helper_plist"
  plutil -replace CFBundleIdentifier -string "$bundle_id.helper" "$helper_plist"
  if [[ "$helper_name" != "$branded_name" ]]; then
    mv "$helper" "$contents/Frameworks/$branded_name.app"
  fi
  # Match the outer bundle's signing identity so the helper can load the copied framework.
  siada_codesign_target "$contents/Frameworks/$branded_name.app" --preserve-metadata=entitlements
done
iconset="$build_dir/Siada.iconset"
mkdir -p "$iconset"
for size in 16 32 128 256 512; do
  for scale in 1 2; do
    pixels=$((size * scale))
    suffix=""
    if [[ "$scale" == 2 ]]; then suffix="@2x"; fi
    sips -s format png -z "$pixels" "$pixels" "$source_dir/siada-dock.png" \
      --out "$iconset/icon_${size}x${size}${suffix}.png" >/dev/null
  done
done
iconutil -c icns "$iconset" -o "$contents/Resources/Siada.icns"
bash "$source_dir/bundle-agent-desktop.sh" "$build_dir" "$contents" "$bundle_id"
bash "$source_dir/notchnotes/build-macos.sh" "$contents/Helpers/NotchNotes.app"
bash "$source_dir/dictation-helper/build-macos.sh" "$contents/Helpers/siada-dictation-helper" "$bundle_id.dictation-helper"
if [[ "${SIADA_SKIP_VOICE_APP:-false}" != "true" && -x "$recovery_dir/siada_voice/scripts/build-macos.sh" ]]; then
  voice_mode="--standalone"
  if [[ "$mode" == "--dev" ]]; then
    voice_mode="--dev"
  fi
  bash "$recovery_dir/siada_voice/scripts/build-macos.sh" \
    "$contents/Helpers/Siada Voice.app" "$voice_mode" \
    --icon "$contents/Resources/Siada.icns" \
    --mark "$source_dir/siada-dock.png"
fi
version="$(node -p 'require(process.argv[1]).version' "$source_dir/package.json")"
asar_options=(pack)
if [[ "$mode" == "--dev" ]]; then
  cp "$source_dir/dev-bootstrap.cjs" "$build_dir/source/"
  node -e 'console.log(JSON.stringify({ source: process.argv[1], acpCommand: process.argv[2] }))' \
    "$source_dir" "${7:-}" \
    > "$build_dir/source/dev-source.json"
  node -e 'console.log(JSON.stringify({
    name: "siada-desktop-dev", productName: process.argv[1],
    version: process.argv[2], main: "dev-bootstrap.cjs",
  }))' "$app_name" "$version" > "$build_dir/source/package.json"
else
  for filename in package.json main.cjs onboarding.cjs platform.cjs file-applications.cjs desktop-smoke.cjs task-dispatch.cjs task-window-preload.cjs settings-preload.cjs siada-task.py siada-journal.cjs journal-preload.bundle.cjs notch-chat.cjs dictation.cjs dictation-preload.cjs permission-guide.cjs permission-guide-preload.cjs voice-settings.cjs; do
    cp "$source_dir/$filename" "$build_dir/source/"
  done
  mkdir -p "$build_dir/source/renderer/assets"
  cp "$source_dir/renderer/"task-progress.{html,js,css} "$build_dir/source/renderer/"
  cp "$source_dir/renderer/"settings.{html,js,css} "$build_dir/source/renderer/"
  cp "$source_dir/renderer/voice-settings.js" "$build_dir/source/renderer/"
  cp "$source_dir/renderer/"permission-guide.{html,js,css} "$build_dir/source/renderer/"
  cp "$source_dir/renderer/"dictation.{html,js,css} "$source_dir/renderer/"pcm-worklet.js "$source_dir/renderer/"dictation-waveform.js "$source_dir/renderer/"asr-stream.js "$build_dir/source/renderer/"
  cp "$source_dir/../siada_ui/public/assets/"{dsh-icons.js,scrollbars.css,siada-theme.css} "$build_dir/source/renderer/assets/"
  commit="$(git -C "$source_dir" rev-parse --short HEAD 2>/dev/null || printf 'unknown')"
  branch="$(git -C "$source_dir" rev-parse --abbrev-ref HEAD 2>/dev/null || printf 'unknown')"
  built_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  cat > "$build_dir/source/build-info.json" <<JSON
{
  "version": "$version",
  "commit": "$commit",
  "branch": "$branch",
  "builtAt": "$built_at"
}
JSON
  asar_options+=(--unpack siada-task.py)
fi
"${asar_command[@]}" "${asar_options[@]}" "$build_dir/source" "$contents/Resources/app.asar"
header_hash="$(node - "$contents/Resources/app.asar" <<'JS'
const fs = require('node:fs');
const crypto = require('node:crypto');
const archive = fs.readFileSync(process.argv[2]);
console.log(crypto.createHash('sha256').update(archive.subarray(16, 16 + archive.readUInt32LE(12))).digest('hex'));
JS
)"
plist="$contents/Info.plist"
plutil -create xml1 "$plist"
plutil -insert CFBundleIdentifier -string "$bundle_id" "$plist"
plutil -insert CFBundleExecutable -string Siada "$plist"
plutil -insert CFBundleName -string Siada "$plist"
plutil -insert CFBundleDisplayName -string "$app_name" "$plist"
plutil -insert CFBundlePackageType -string APPL "$plist"
plutil -insert CFBundleURLTypes -json '[{"CFBundleURLSchemes":["siada-desktop-settings"]}]' "$plist"
plutil -insert CFBundleIconFile -string Siada.icns "$plist"
plutil -insert CFBundleShortVersionString -string "$version" "$plist"
plutil -insert CFBundleVersion -string "$(date -u +%y%m%d.%H%M.%S)" "$plist"
plutil -insert NSHighResolutionCapable -bool true "$plist"
plutil -insert NSScreenCaptureUsageDescription -string '允许桌面工具截取屏幕。' "$plist"
plutil -insert NSMicrophoneUsageDescription -string '允许 Siada 使用麦克风进行实时语音转录。' "$plist"
plutil -insert NSSpeechRecognitionUsageDescription -string '在 Mac 上将语音转换为对话草稿。' "$plist"
/usr/libexec/PlistBuddy \
  -c 'Add :ElectronAsarIntegrity dict' \
  -c 'Add :ElectronAsarIntegrity:Resources/app.asar dict' \
  -c 'Add :ElectronAsarIntegrity:Resources/app.asar:algorithm string SHA256' \
  -c "Add :ElectronAsarIntegrity:Resources/app.asar:hash string $header_hash" "$plist"
xcrun swiftc -swift-version 6 -parse-as-library -O \
  -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker "$plist" \
  "$source_dir/ConversationDictation.swift" -o "$contents/Helpers/siada-dictation"
siada_codesign_target "$contents/Helpers/siada-dictation" --identifier "$bundle_id.dictation"
siada_codesign_target "$(dirname "$contents")" --entitlements "$source_dir/entitlements.mac.plist"
siada_codesign_verify_bundle "$(dirname "$contents")"
/bin/mv "$(dirname "$contents")" "$output"
printf '%s\n' "$output"
