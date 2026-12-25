#!/usr/bin/env bash
set -euo pipefail

# Generic OpenAI-compatible vLLM launcher with Automatic Prefix Caching enabled
# so fast and slow turns reuse the shared multimodal KV cache.

MODEL_DIR="${MODEL_DIR:-your-vision-model}"
SERVED_MODEL_NAME="${SERVED_MODEL_NAME:-${MODEL_DIR}}"
TP_SIZE="${TP_SIZE:-1}"
PORT="${PORT:-8000}"
MAX_MODEL_LEN="${MAX_MODEL_LEN:-131072}"

exec vllm serve "${MODEL_DIR}" \
  --served-model-name "${SERVED_MODEL_NAME}" \
  --tensor-parallel-size "${TP_SIZE}" \
  --enable-prefix-caching \
  --max-model-len "${MAX_MODEL_LEN}" \
  --host 0.0.0.0 \
  --port "${PORT}"
