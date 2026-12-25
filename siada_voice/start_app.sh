#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$ROOT/.env.local" ]; then
  # Optional user-local overrides (SKYDIVE_DS_LLM_BASE_URL, SKYDIVE_DS_LLM_MODEL,
  # SKYDIVE_DS_LLM_API_KEY, SKYDIVE_DS_ASR_ENDPOINT, REMOTE_SSH_TARGET, etc.)
  set -a
  # shellcheck disable=SC1091
  source "$ROOT/.env.local"
  set +a
fi

APP="$ROOT/app/build/Siada Voice.app"
LOG_DIR="$HOME/Library/Logs/Skydive-Agent"
LOG_FILE="$LOG_DIR/brain.log"
CONFIG_FILE="${SKYDIVE_CONFIG_FILE:-$ROOT/config.toml}"

REMOTE_SSH_TARGET="${REMOTE_SSH_TARGET:-}"
REMOTE_SSH_PORT="${REMOTE_SSH_PORT:-22}"
SKIP_TUNNEL="${SKIP_TUNNEL:-0}"

PORT_LLM="${PORT_LLM:-8002}"
PORT_ASR="${PORT_ASR:-8001}"
PORT_BRAIN="${PORT_BRAIN:-8790}"
LLM_URL="${SKYDIVE_API_BASE_URL:-${SKYDIVE_DS_LLM_BASE_URL:-http://127.0.0.1:${PORT_LLM}/v1}}"
ASR_URL="${SKYDIVE_ASR_URL:-${SKYDIVE_DS_ASR_ENDPOINT:-http://127.0.0.1:${PORT_ASR}/v1/audio/transcriptions}}"

ensure_installed() {
  if [ ! -x "$ROOT/.venv/bin/skydive-agent" ]; then
    echo "[ERR] Python environment not installed yet. Run: ./install.sh" >&2
    exit 1
  fi
}

ensure_remote_tunnel() {
  if [ "$SKIP_TUNNEL" = "1" ] || [ -z "$REMOTE_SSH_TARGET" ]; then
    return 0
  fi
  if curl -sS --max-time 2 "http://127.0.0.1:${PORT_LLM}/v1/models" >/dev/null 2>&1 \
     && nc -z 127.0.0.1 "${PORT_ASR}" 2>/dev/null; then
    return 0
  fi
  echo "[..] Connecting SSH tunnel to ${REMOTE_SSH_TARGET} (port ${REMOTE_SSH_PORT})..."
  echo "     Forwarding 8000 (vLLM) + 8002 (Session Image-Dedup) + ${PORT_ASR} (ASR)"
  pkill -f "127.0.0.1:8000:127.0.0.1:8000" 2>/dev/null || true
  pkill -f "127.0.0.1:8002:127.0.0.1:8002" 2>/dev/null || true
  pkill -f "127.0.0.1:${PORT_ASR}:127.0.0.1:8001" 2>/dev/null || true

  if ssh -fN -p "${REMOTE_SSH_PORT}" \
    -o ConnectTimeout=8 \
    -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes \
    -L "127.0.0.1:8000:127.0.0.1:8000" \
    -L "127.0.0.1:8002:127.0.0.1:8002" \
    -L "127.0.0.1:${PORT_ASR}:127.0.0.1:8001" \
    "${REMOTE_SSH_TARGET}"; then
    sleep 0.5
  else
    echo "[WARN] Automatic SSH tunnel failed. You can open it manually in another terminal:" >&2
    echo "       ssh -N -p ${REMOTE_SSH_PORT} -L 127.0.0.1:8000:127.0.0.1:8000 -L 127.0.0.1:8002:127.0.0.1:8002 -L 127.0.0.1:${PORT_ASR}:127.0.0.1:8001 ${REMOTE_SSH_TARGET}" >&2
  fi
}

check_services() {
  local llm_root="${LLM_URL%/v1}"
  if curl -sS --max-time 2 "${LLM_URL}/models" >/dev/null 2>&1; then
    echo "[OK] LLM endpoint reachable on ${LLM_URL}"
  elif [[ "$LLM_URL" == "http://127.0.0.1:8002/v1" ]] && curl -sS --max-time 2 "http://127.0.0.1:8000/v1/models" >/dev/null 2>&1; then
    export SKYDIVE_API_BASE_URL="http://127.0.0.1:8000/v1"
    LLM_URL="${SKYDIVE_API_BASE_URL}"
    llm_root="${LLM_URL%/v1}"
    echo "[OK] Dedup proxy 8002 not listening; using H800 vLLM directly on ${LLM_URL}"
  elif [ -n "${SKYDIVE_FALLBACK_API_BASE_URL:-}" ]; then
    export SKYDIVE_API_BASE_URL="${SKYDIVE_FALLBACK_API_BASE_URL}"
    if [ -n "${SKYDIVE_FALLBACK_MODEL:-}" ]; then
      export SKYDIVE_MODEL="${SKYDIVE_FALLBACK_MODEL}"
    fi
    if [ -n "${SKYDIVE_FALLBACK_API_TOKEN:-}" ]; then
      export SKYDIVE_API_TOKEN="${SKYDIVE_FALLBACK_API_TOKEN}"
    fi
    LLM_URL="${SKYDIVE_API_BASE_URL}"
    llm_root="${LLM_URL%/v1}"
    echo "[FALLBACK] Primary LLM unreachable -> using fallback API ${LLM_URL} (${SKYDIVE_MODEL:-default})"
  else
    echo "[WARN] LLM endpoint NOT reachable on ${LLM_URL} (configure SKYDIVE_DS_LLM_BASE_URL in .env.local or Settings)"
  fi
  if curl -sfS --max-time 2 "${llm_root}/_dedup_health" 2>/dev/null | grep -q '"image_dedup"'; then
    echo "[OK] Session-isolated Image-Dedup Proxy active on ${llm_root}"
  fi
  local asr_mode="${SKYDIVE_ASR_MODE:-${SKYDIVE_DS_ASR_MODE:-local}}"
  if [ "$asr_mode" = "local" ]; then
    echo "[OK] Built-in local streaming ASR enabled (SenseVoice-Small int8, on-device)"
  elif [[ "$ASR_URL" == http://127.0.0.1:* ]]; then
    if nc -z 127.0.0.1 "${PORT_ASR}" 2>/dev/null; then
      echo "[OK] Remote ASR endpoint reachable on ${ASR_URL}"
    else
      echo "[WARN] Remote ASR port 127.0.0.1:${PORT_ASR} is not listening (switch to local ASR in Settings or start remote ASR)"
    fi
  else
    echo "[OK] Configured remote ASR endpoint: ${ASR_URL}"
  fi
}

ensure_brain() {
  ensure_installed
  if curl -sS --max-time 2 "http://127.0.0.1:${PORT_BRAIN}/health" >/dev/null 2>&1; then
    echo "[OK] SkyDive brain already running on http://127.0.0.1:${PORT_BRAIN}"
    return 0
  fi
  mkdir -p "$LOG_DIR"
  echo "[..] Starting SkyDive brain on 127.0.0.1:${PORT_BRAIN} (log: ${LOG_FILE})..."
  (
    cd "$ROOT"
    nohup "$ROOT/.venv/bin/skydive-agent" serve \
      --config "$CONFIG_FILE" \
      --host 127.0.0.1 --port "${PORT_BRAIN}" \
      >"$LOG_FILE" 2>&1 </dev/null &
  )
  for _ in $(seq 1 30); do
    if curl -sS --max-time 1 "http://127.0.0.1:${PORT_BRAIN}/health" >/dev/null 2>&1; then
      echo "[OK] SkyDive brain is ready on ws://127.0.0.1:${PORT_BRAIN}/v1/session"
      return 0
    fi
    sleep 0.5
  done
  echo "[ERR] Brain failed to start; tail of ${LOG_FILE}:" >&2
  tail -n 20 "$LOG_FILE" >&2 || true
  return 1
}

MODE="${1:-app}"
case "$MODE" in
  app)
    ensure_installed
    ensure_remote_tunnel
    check_services
    if [ ! -d "$APP" ]; then
      echo "[..] Building Siada Voice.app..."
      "$ROOT/app/scripts/bundle.sh"
    fi
    ensure_brain
    pkill -x SiadaVoice 2>/dev/null || true
    pkill -x Skydive-Agent 2>/dev/null || true
    sleep 0.3
    echo "[OK] Launching Siada Voice.app..."
    open "$APP"
    ;;
  brain)
    ensure_installed
    ensure_remote_tunnel
    check_services
    cd "$ROOT"
    exec "$ROOT/.venv/bin/skydive-agent" serve --config "$CONFIG_FILE" --host 127.0.0.1 --port "${PORT_BRAIN}"
    ;;
  tunnel)
    ensure_remote_tunnel
    check_services
    ;;
  stop)
    pkill -x SiadaVoice 2>/dev/null || true
    pkill -x Skydive-Agent 2>/dev/null || true
    pkill -f "skydive_agent\.cli serve|skydive-agent serve" 2>/dev/null || true
    if [ "${2:-}" = "--all" ]; then
      pkill -f "127.0.0.1:8000:127.0.0.1:8000" 2>/dev/null || true
      pkill -f "127.0.0.1:8002:127.0.0.1:8002" 2>/dev/null || true
      pkill -f "127.0.0.1:${PORT_ASR}:127.0.0.1:8001" 2>/dev/null || true
      echo "[OK] Stopped Siada Voice.app, brain, and SSH tunnel."
    else
      echo "[OK] Stopped Siada Voice.app and brain (run '$0 stop --all' to also close SSH tunnel)."
    fi
    ;;
  doctor)
    ensure_installed
    check_services
    cd "$ROOT"
    "$ROOT/.venv/bin/python" -c "
from skydive_agent.actions.executor import check_macos_permissions
from skydive_agent.audio.vad import make_vad
from skydive_agent.config import load_config
cfg = load_config('$CONFIG_FILE')
print('Config LLM:', cfg.llm.dialect, cfg.llm.model, cfg.llm.base_url)
print('Config ASR:', cfg.asr.mode, cfg.asr.model, cfg.asr.endpoint)
print('Local VAD:', make_vad(cfg.vad).backend_name)
print('macOS perms:', check_macos_permissions())
"
    ;;
  *)
    echo "Usage: $0 [app|brain|tunnel|stop [--all]|doctor]"
    exit 2
    ;;
esac
