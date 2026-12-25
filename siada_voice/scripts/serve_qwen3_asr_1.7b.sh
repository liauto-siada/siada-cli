#!/usr/bin/env bash
set -euo pipefail

# Qwen/Qwen3-ASR-1.7B OpenAI-compatible ASR server

MODEL_DIR="${MODEL_DIR:-Qwen/Qwen3-ASR-1.7B}"
HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-8001}"

exec python3 -m skydive_agent.cli asr-serve \
  --host "${HOST}" \
  --port "${PORT}" \
  --backend qwen3-asr \
  --model "${MODEL_DIR}" \
  --language zh
