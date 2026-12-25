#!/bin/bash
set -euo pipefail

script_dir="$(cd "$(dirname "$0")" && pwd)"
source "$(dirname "$script_dir")/macos-codesign.sh"
output="${1:?Usage: build-macos.sh <output-binary-path> [identifier]}"
identifier="${2:-}"
mkdir -p "$(dirname "$output")"

swiftc -O \
  -framework AppKit \
  -framework CoreGraphics \
  -framework Foundation \
  "$script_dir/main.swift" \
  -o "$output"

chmod +x "$output"
if [[ -n "$identifier" ]]; then
  siada_codesign_target "$output" --identifier "$identifier"
else
  siada_codesign_target "$output"
fi
