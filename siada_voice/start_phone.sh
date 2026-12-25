#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
export SKYDIVE_TARGET="android"
PORT_BRAIN="${PORT_BRAIN:-8790}"

if command -v adb >/dev/null 2>&1; then
  echo "==> Connected Android ADB devices:"
  adb devices -l
fi

pkill -f "skydive-agent serve" 2>/dev/null || true
sleep 0.4

SKIP_APP=1 "$ROOT/start_app.sh" || true
if ! curl -sS --max-time 2 "http://127.0.0.1:${PORT_BRAIN}/health" >/dev/null 2>&1; then
  nohup "$ROOT/.venv/bin/skydive-agent" serve \
    --config "$ROOT/config.toml" \
    --target android --live \
    --host 127.0.0.1 --port "${PORT_BRAIN}" \
    >"$HOME/Library/Logs/Skydive-Agent/brain.log" 2>&1 </dev/null &
  sleep 1.5
fi

echo "==> Opening MiniSkydive Phone Live Console: http://127.0.0.1:${PORT_BRAIN}/console"
open "http://127.0.0.1:${PORT_BRAIN}/console" 2>/dev/null || true
