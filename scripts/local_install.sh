#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
usage() {
  echo 'Usage: bash scripts/local_install.sh [--only-cli | --only-app]'
  echo 'Install the CLI and macOS desktop from this checkout. Save your work first.'
}
[[ $# -le 1 ]] || { usage >&2; exit 2; }
case "${1:-}" in
  -h|--help) usage; exit 0 ;;
  ""|--only-cli|--only-app) ;;
  *) usage >&2; exit 2 ;;
esac
if [[ "${1:-}" != --only-cli ]]; then
  [[ "$(uname -s)" == Darwin ]] || { echo 'The desktop requires macOS. Use --only-cli on Linux.' >&2; exit 1; }
  if ! xcrun --find swiftc >/dev/null || ! swift --version | grep -Eq 'Swift version ([6-9]|[1-9][0-9]+)\.'; then
    echo 'Install Xcode with Swift 6 or newer and select it with xcode-select.' >&2
    exit 1
  fi
fi

unset PYTHONPATH PYTHONHOME VIRTUAL_ENV CONDA_PREFIX
export ORIGINAL_PATH="$PATH"
export PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null; then
  echo 'Installing uv in ~/.local/bin'
  installer="$(mktemp)"
  trap 'rm -f "$installer"' EXIT
  curl -fsSL --proto '=https' --proto-redir '=https' https://astral.sh/uv/install.sh -o "$installer"
  UV_UNMANAGED_INSTALL="$HOME/.local/bin" sh "$installer"
  rm -f "$installer"
  trap - EXIT
fi
cd "$HOME"
python="$(uv python find --system 3.12 2>/dev/null || true)"
if [[ -z "$python" ]]; then
  uv python install 3.12
  python="$(uv python find --system 3.12)"
fi
exec "$python" -I "$root/scripts/local_install.py" "$@"