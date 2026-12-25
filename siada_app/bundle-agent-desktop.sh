#!/bin/bash
set -euo pipefail

build_dir="$1"
contents="$2"
bundle_id="$3"
source_dir="$(cd "$(dirname "$0")" && pwd)"
source "$source_dir/macos-codesign.sh"
version=1.3.1
source_commit=b0b7277bea09b770ef9d1fb45aad667bc432cd57
case "$(uname -m)" in
  arm64) arch=arm64 ;;
  x86_64) arch=x64 ;;
  *) printf 'Unsupported agent-desktop build architecture\n' >&2; exit 1 ;;
esac

archive="$build_dir/agent-desktop-$version.tgz"
licenses="$contents/Resources/licenses/agent-desktop"
mkdir -p "$licenses"
printf 'Fetching agent-desktop@%s using the configured npm registry...\n' "$version"
npm --prefix "$source_dir" pack "agent-desktop@$version" --ignore-scripts \
  --pack-destination "$build_dir"
printf '%s  %s\n' \
  e6904a90591d07f54801645faa803c958a79fdf7a77f1507235e4f73893c367d8b98bc71a353e401bd162f2a649f2382733b88c2ecc5a7fad91c619ac0457e87 \
  "$archive" | shasum -a 512 -c

for executable in agent-desktop agent-desktop-macos-helper; do
  destination="$contents/Helpers/$executable"
  tar -xOf "$archive" "package/bin/$executable-darwin-$arch" > "$destination"
  chmod 755 "$destination"
  siada_codesign_target "$destination" --identifier "$bundle_id.$executable"
done

curl -fsSL --retry 2 --max-time 60 \
  "https://raw.githubusercontent.com/vercel-labs/agent-desktop/$source_commit/LICENSE" \
  -o "$licenses/LICENSE"
printf '%s  %s\n' cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30 \
  "$licenses/LICENSE" | shasum -a 256 -c
printf 'agent-desktop %s\nhttps://github.com/vercel-labs/agent-desktop/tree/%s\n' \
  "$version" "$source_commit" > "$licenses/NOTICE"
cp "$source_dir/licenses/agent-desktop-$version.txt" "$licenses/THIRD-PARTY-LICENSES.txt"

# Use the release toolchain's generated notices for the statically linked Rust
# standard library. Only the notice and license files enter the app bundle.
rust_release=rustc-1.89.0-aarch64-apple-darwin
rust_sha256=6d2cf6164bef00ff3d2c37ca0a0658ffb7c9c3178882a72d78e35abeba888860
rust_dist_server="${RUSTUP_DIST_SERVER:-https://static.rust-lang.org}"
rust_cache="$HOME/Library/Caches/Siada/rust"
rust_archive="$rust_cache/$rust_release-$rust_sha256.tar.xz"
if [[ -f "$rust_archive" ]] &&
    printf '%s  %s\n' "$rust_sha256" "$rust_archive" | shasum -a 256 -c --status; then
  printf 'Using cached Rust license archive (%s).\n' "$rust_release"
else
  (
    mkdir -p "$rust_cache"
    rust_download="$(mktemp "$rust_cache/.download.XXXXXXXX")"
    trap 'rm -f "$rust_download"' EXIT
    printf 'Fetching Rust license archive (%s)...\n' "$rust_release"
    curl -fsSL --retry 2 --max-time 120 \
      --url "${rust_dist_server%/}/dist/$rust_release.tar.xz" -o "$rust_download"
    printf '%s  %s\n' "$rust_sha256" "$rust_download" | shasum -a 256 -c
    # Publish the verified archive on the same filesystem as the cache.
    mv -f "$rust_download" "$rust_archive"
  )
fi
rust_notices="$licenses/rust-1.89.0"
mkdir -p "$rust_notices"
tar -xf "$rust_archive" -C "$rust_notices" --strip-components 5 \
  "$rust_release/rustc/share/doc/rust/COPYRIGHT-library.html" \
  "$rust_release/rustc/share/doc/rust/licenses"