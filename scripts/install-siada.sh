#!/bin/sh
# Universal public installer for Siada (defaults to installing siada-cli only).
# Optional components: --app (macOS only on Unix), --browser, --only-app, --only-browser.
set -eu

siada_os="$(uname -s)"
case "$siada_os" in
  Darwin|Linux) ;;
  *) printf '%s\n' "This script supports Linux and macOS." >&2; exit 1 ;;
esac

siada_version="${SIADA_VERSION:-latest}"
install_cli=1
install_app=0
install_browser=0
force_install=0
no_launch=0
only_component=0

print_usage() {
  cat <<'EOF'
Usage: install-siada.sh [OPTIONS]

Default behavior installs (or updates) siada-cli only.

Options:
  --app             Also install Siada Desktop App (macOS only on Unix)
  --browser         Also install and start Siada Browser companion
  --only-app        Install/update Desktop App only (skip CLI installation)
  --only-browser    Install/update Browser companion only (skip CLI installation)
  --version <VER>   Install a specific version (e.g. 1.7.52 or 1.7.52rc1; default: latest)
  --force           Force reinstall even if already at the target version
  --no-launch       Do not launch Desktop App automatically after setup
  -h, --help        Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --app) install_app=1 ;;
    --browser) install_browser=1 ;;
    --only-app)
      only_component=1
      install_app=1
      ;;
    --only-browser)
      only_component=1
      install_browser=1
      ;;
    --version)
      shift
      if [ "$#" -eq 0 ] || [ -z "$1" ]; then
        printf '%s\n' "Missing value for --version." >&2
        exit 1
      fi
      siada_version="$1"
      ;;
    --version=*)
      siada_version="${1#--version=}"
      if [ -z "$siada_version" ]; then
        printf '%s\n' "Missing value for --version." >&2
        exit 1
      fi
      ;;
    --force) force_install=1 ;;
    --no-launch) no_launch=1 ;;
    -h|--help)
      print_usage
      exit 0
      ;;
    *)
      printf '%s\n' "Unknown option: $1 (use --help for usage)" >&2
      exit 1
      ;;
  esac
  shift
done

if [ "$only_component" -eq 1 ]; then
  install_cli=0
fi

# Desktop App currently supports macOS and Windows only.
if [ "$install_app" -eq 1 ] && [ "$siada_os" != "Darwin" ]; then
  printf '%s\n' "Error: Siada Desktop App is currently supported only on macOS and Windows." >&2
  exit 1
fi

case "$siada_version" in
  latest) ;;
  *[!0-9.abrc]*|'')
    printf '%s\n' "Invalid Siada version: $siada_version" >&2
    exit 1
    ;;
esac

if ! command -v uv >/dev/null 2>&1; then
  if [ -x "$HOME/.local/bin/uv" ]; then
    PATH="$HOME/.local/bin:$PATH"
  else
    siada_uv_script="$(mktemp)"
    trap 'rm -f "$siada_uv_script"' EXIT HUP INT TERM
    curl -fsSL https://astral.sh/uv/install.sh -o "$siada_uv_script"
    sh "$siada_uv_script"
    PATH="$HOME/.local/bin:$PATH"
  fi
fi
export PATH

installed_cli_version() {
  uv tool list 2>/dev/null | awk '$1 == "siada-cli" && $2 ~ /^v/ { sub(/^v/, "", $2); print $2; exit }'
}

fetch_latest_pypi_version() {
  siada_pypi_json="$(curl -fsSL --max-time 15 https://pypi.org/pypi/siada-cli/json 2>/dev/null)" || return 1
  if command -v python3 >/dev/null 2>&1; then
    printf '%s' "$siada_pypi_json" | python3 -c 'import json, sys; print(json.load(sys.stdin)["info"]["version"])' 2>/dev/null
  else
    printf '%s' "$siada_pypi_json" | uv run --no-project --python 3.12 python -c 'import json, sys; print(json.load(sys.stdin)["info"]["version"])' 2>/dev/null
  fi
}

resolve_test_pypi_wheel() {
  siada_test_json="$(curl -fsSL --max-time 30 "https://test.pypi.org/pypi/siada-cli/$1/json")"
  if command -v python3 >/dev/null 2>&1; then
    printf '%s' "$siada_test_json" | python3 -c '
import json, sys
release = json.load(sys.stdin)
print(next(item["url"] for item in release["urls"] if item["filename"].endswith(".whl")))
'
  else
    printf '%s' "$siada_test_json" | uv run --no-project --python 3.12 python -c '
import json, sys
release = json.load(sys.stdin)
print(next(item["url"] for item in release["urls"] if item["filename"].endswith(".whl")))
'
  fi
}

siada_tool_bin="$(uv tool dir --bin)"
export PATH="$siada_tool_bin:$PATH"

if [ "$install_cli" -eq 1 ]; then
  current_ver="$(installed_cli_version || true)"
  cli_exists=0
  if [ -n "$current_ver" ] && [ -x "$siada_tool_bin/siada-cli" ]; then
    cli_exists=1
  fi

  skip_cli=0
  if [ "$force_install" -eq 0 ] && [ "$cli_exists" -eq 1 ]; then
    if [ "$siada_version" = "latest" ]; then
      latest_ver="$(fetch_latest_pypi_version || true)"
      if [ -n "$latest_ver" ] && [ "$current_ver" = "$latest_ver" ]; then
        printf '%s\n' "siada-cli $current_ver is already up to date, skipping CLI reinstall."
        skip_cli=1
      elif [ -z "$latest_ver" ]; then
        # Fall back to uv's own upgrade check when PyPI metadata lookup fails.
        uv tool upgrade --python python3.12 --default-index https://pypi.org/simple siada-cli
        skip_cli=1
      fi
    elif [ "$current_ver" = "$siada_version" ]; then
      printf '%s\n' "siada-cli $current_ver is already installed, skipping CLI reinstall."
      skip_cli=1
    fi
  fi

  if [ "$skip_cli" -eq 0 ]; then
    case "$siada_version" in
      latest) siada_package="siada-cli@latest" ;;
      *a*|*b*|*rc*) siada_package="$(resolve_test_pypi_wheel "$siada_version")" ;;
      *) siada_package="siada-cli==$siada_version" ;;
    esac
    uv tool install --force --python python3.12 --compile --with pip \
      --default-index https://pypi.org/simple "$siada_package"
  fi
  uv tool update-shell
  siada_tool_bin="$(uv tool dir --bin)"
  export PATH="$siada_tool_bin:$PATH"
fi

if [ "$install_app" -eq 1 ]; then
  siada_tool_dir="$(uv tool dir)"
  siada_tool_python="$siada_tool_dir/siada-cli/bin/python"
  if [ ! -x "$siada_tool_python" ]; then
    printf '%s\n' "Error: siada-cli environment not found in $siada_tool_dir. Install siada-cli first (omit --only-app)." >&2
    exit 1
  fi
  set -- -m siada.desktop_app
  if [ "$force_install" -eq 1 ]; then
    set -- "$@" --force
  fi
  if [ "$no_launch" -eq 1 ]; then
    set -- "$@" --no-launch
  fi
  "$siada_tool_python" "$@"
fi

if [ "$install_browser" -eq 1 ]; then
  if [ ! -x "$siada_tool_bin/siada-browser" ]; then
    printf '%s\n' "Error: siada-browser not found in $siada_tool_bin. Install siada-cli first (omit --only-browser)." >&2
    exit 1
  fi
  "$siada_tool_bin/siada-browser" setup --no-wait --host 127.0.0.1
  "$siada_tool_bin/siada-browser" start
  printf '%s\n' "Siada browser service is ready."
fi

if [ "$install_app" -eq 0 ] && [ "$install_browser" -eq 0 ]; then
  printf '%s\n' "siada-cli is ready. Run 'siada-cli' to start."
fi
