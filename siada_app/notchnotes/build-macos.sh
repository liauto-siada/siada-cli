#!/usr/bin/env bash
set -euo pipefail

integration_dir="$(cd "$(dirname "$0")" && pwd)"
desktop_dir="$(dirname "$integration_dir")"
source "$desktop_dir/macos-codesign.sh"
upstream="https://github.com/oil-oil/NotchNotes.git"
revision="1dcda139e7c159db8558878ab03c083831141eab"
bundle_id="io.github.oiloil.NotchNotes"
destination="${1:-}"

if [[ $# -gt 1 || ( -n "$destination" && "$destination" != /*.app ) ]]; then
  printf 'Usage: npm run build:notchnotes -- [/absolute/path/NotchNotes.app]\n' >&2
  exit 2
fi
if [[ "$(uname -s)" != "Darwin" ]]; then
  printf 'NotchNotes requires macOS and Swift 6 or later.\n' >&2
  exit 1
fi

cache_root="$desktop_dir/build/notchnotes-cache"
mkdir -p "$cache_root"
sdk="${SDKROOT:-$(xcrun --sdk macosx --show-sdk-path)}"
key="$(
  {
    printf '%s %s\n' "$revision" "$(uname -m)"
    siada_codesign_cache_key
    swift --version
    printf '%s\n' "$sdk"
    shasum -a 256 "$integration_dir/siada.patch" "$desktop_dir/NotchNotesSiadaSend.swift" "$integration_dir/build-macos.sh"
  } | shasum -a 256 | cut -d ' ' -f 1
)"
cache="$cache_root/$key"
if [[ -d "$cache/NotchNotes.app" ]]; then
  codesign --verify --deep --strict "$cache/NotchNotes.app"
  if [[ -n "$destination" ]]; then
    test ! -e "$destination"
    ditto "$cache/NotchNotes.app" "$destination"
  fi
  printf '%s\n' "${destination:-$cache/NotchNotes.app}"
  exit 0
fi
output="$(mktemp -d "$cache_root/build.XXXXXX")"
trap 'rm -rf "$output"' EXIT
source="$output/source"
app="$output/NotchNotes.app"
printf 'Building NotchNotes %s in %s\n' "$revision" "$output"

git init --quiet "$source"
git -C "$source" fetch --quiet --no-tags --depth=1 "$upstream" "$revision"
git -C "$source" checkout --quiet --detach FETCH_HEAD
test "$(git -C "$source" rev-parse HEAD)" = "$revision"
git -C "$source" apply --index --unidiff-zero "$integration_dir/siada.patch"
cp "$desktop_dir/NotchNotesSiadaSend.swift" "$source/Sources/NotchNotes/"

build_args=(--package-path "$source" --configuration release --sdk "$sdk")
swift build "${build_args[@]}" --force-resolved-versions --jobs 4
bin="$(swift build "${build_args[@]}" --show-bin-path)"
contents="$app/Contents"
helpers="$contents/Library/LaunchServices"
daemon="$contents/Library/LaunchDaemons"
skills="$contents/Resources/Skills/notch-notes"
mkdir -p "$contents/MacOS" "$helpers" "$daemon" "$skills"
cp "$bin/NotchNotes" "$bin/notch-notes" "$contents/MacOS/"
cp "$bin/NotchNotesSleepHelper" "$helpers/"
cp "$source/Resources/$bundle_id.SleepGuard.plist" "$daemon/"
cp "$source/Resources/Info.plist" "$contents/"
cp "$source/Resources/AppIcon.icns" "$contents/Resources/"
cp "$source/Skills/notch-notes/SKILL.md" "$skills/"
siada_codesign_target "$helpers/NotchNotesSleepHelper" --identifier "$bundle_id.SleepGuard"
siada_codesign_target "$contents/MacOS/notch-notes" --identifier "$bundle_id.cli"
siada_codesign_target "$app"
codesign --verify --deep --strict "$app"
mkdir -p "$cache"
mv -n "$app" "$cache/"
if [[ -n "$destination" ]]; then
  test ! -e "$destination"
  ditto "$cache/NotchNotes.app" "$destination"
fi
printf '%s\n' "${destination:-$cache/NotchNotes.app}"