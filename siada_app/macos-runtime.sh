resolve_macos_runtime() {
  local runtime="${1:-${SIADA_APP_RUNTIME:-}}"
  local executable
  if [[ -z "$runtime" ]]; then
    runtime="$HOME/Applications/Siada.app"
    if [[ ! -d "$runtime" ]]; then
      runtime="/Applications/Siada.app"
    fi
  fi
  if ! executable="$(plutil -extract CFBundleExecutable raw "$runtime/Contents/Info.plist" 2>/dev/null)" ||
      [[ -z "$executable" || ! -x "$runtime/Contents/MacOS/$executable" ]]; then
    printf 'Error: No runnable Siada runtime at %s. Set SIADA_APP_RUNTIME to a compatible macOS app bundle.\n' \
      "$runtime" >&2
    return 1
  fi
  printf '%s\n' "$runtime"
}