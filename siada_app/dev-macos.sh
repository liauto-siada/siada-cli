#!/bin/bash
set -euo pipefail

source_dir="$(cd "$(dirname "$0")" && pwd)"
build_dir="$source_dir/build"
app="$build_dir/Siada Dev.app"
executable="$app/Contents/MacOS/Siada"
rebuild=false

if [[ "${1:-}" == "--rebuild" ]]; then
  rebuild=true
  shift
fi
if [[ $# -ne 0 ]]; then
  printf 'Usage: npm run dev -- [--rebuild]\n' >&2
  exit 1
fi

acp="${SIADA_APP_ACP_COMMAND:-}"
if [[ -z "$acp" ]] && command -v poetry >/dev/null; then
  if venv="$(poetry -C "$source_dir/.." env info --path)" && [[ -n "$venv" ]]; then
    acp="$venv/bin/siada-cli"
  fi
fi
if [[ "$acp" != /* || ! -x "$acp" ]]; then
  printf 'Run poetry install --with dev, or set SIADA_APP_ACP_COMMAND to an absolute executable path.\n' >&2
  exit 1
fi

mkdir -p "$build_dir"
if [[ ! -x "$executable" || ! -d "$app/Contents/Helpers/NotchNotes.app" || ! -d "$app/Contents/Helpers/Siada Voice.app" || ! -x "$app/Contents/Helpers/siada-dictation" || ! -x "$app/Contents/Helpers/siada-dictation-helper" ]] || $rebuild; then
  if ps -ax -o comm= | awk -v prefix="$app/Contents/MacOS/" 'index($0, prefix) == 1 { found = 1 } END { exit !found }'; then
    printf 'Quit Siada Dev with ⌘Q before rebuilding the native bundle.\n' >&2
    exit 1
  fi
  staging="$(mktemp -d "$build_dir/.siada-dev.XXXXXX")"
  trap 'rm -rf "$staging"' EXIT
  bash "$source_dir/build-macos.sh" "" \
    "${SIADA_APP_ASAR:-}" "Siada Dev" ai.siada.desktop.dev "$staging" --dev "$acp"
  if [[ -d "$app" ]]; then
    /bin/mv "$app" "$staging/previous.app"
  fi
  if ! /bin/mv "$staging/Siada Dev.app" "$app"; then
    if [[ -d "$staging/previous.app" ]]; then
      /bin/mv "$staging/previous.app" "$app" || trap - EXIT
    fi
    exit 1
  fi
fi

printf 'Siada Dev: %s\nLog: %s\n' "$app" "$build_dir/siada-dev.log"
/usr/bin/open --env "SIADA_APP_ACP_COMMAND=$acp" --env "SIADA_FORCE_ONBOARDING=${SIADA_FORCE_ONBOARDING:-0}" "$app"