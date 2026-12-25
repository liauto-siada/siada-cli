#!/bin/bash
# Fetch only pinned assets for the optional offline speaker feature.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
assets="$root/models/speaker"
model=3dspeaker_speech_eres2netv2_sv_zh-cn_16k-common.onnx
source_url="https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/$model"
license_url="https://raw.githubusercontent.com/modelscope/3D-Speaker/main/LICENSE"
model_hash=eda0bf86422a9725a3523d5a1d3d75dedf340664e0ba65cfc1c7b2a78b6cf0b5
license_hash=c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4

verify_asset() {
  [[ -f "$1" && "$(shasum -a 256 "$1" | awk '{print $1}')" == "$2" ]]
}

if [[ $# == 0 ]]; then
  stage="$(mktemp -d)"
  trap 'rm -rf "$stage"' EXIT
  mkdir -p "$assets"
  if ! verify_asset "$assets/$model" "$model_hash"; then
    curl --proto '=https' --proto-redir '=https' -fsSL --retry 2 "$source_url" -o "$stage/$model"
    verify_asset "$stage/$model" "$model_hash"
    mv "$stage/$model" "$assets/$model"
  fi
  if ! verify_asset "$assets/LICENSE" "$license_hash"; then
    curl --proto '=https' --proto-redir '=https' -fsSL --retry 2 "$license_url" -o "$stage/LICENSE"
    verify_asset "$stage/LICENSE" "$license_hash"
    mv "$stage/LICENSE" "$assets/LICENSE"
  fi
elif [[ $# == 2 && "$1" == --bundle ]]; then
  verify_asset "$assets/$model" "$model_hash"
  verify_asset "$assets/LICENSE" "$license_hash"
  dest="$2/models/speaker"
  mkdir -p "$dest"
  cp "$assets/$model" "$assets/LICENSE" "$assets/manifest.json" "$dest/"
  "$2/python/bin/python3" -IB - "$dest/manifest.json" "$source_url" "$model_hash" <<'PY'
import json
from pathlib import Path
import sys
from skydive_agent.audio.speaker import load_model

manifest = Path(sys.argv[1])
data = json.loads(manifest.read_text())
if (data["source"] != sys.argv[2] or data["sha256"] != sys.argv[3]
        or data["license"] != "Apache-2.0" or data["model"] != sys.argv[2].split("/")[-1]):
    raise ValueError("Unapproved speaker artifact")
model = load_model(manifest)
if model.extract(b"\x01\x10" * 19200) is None:
    raise RuntimeError("Embedded speaker inference failed")
PY
else
  exit 2
fi