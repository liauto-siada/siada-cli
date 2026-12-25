#!/bin/bash
# One-command installer for Skydive-Agent (macOS Apple Silicon / Intel, macOS 14+)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

echo "============================================================"
echo "  Siada Voice Installer"
echo "  Project root: $ROOT"
echo "============================================================"

# 1. Check macOS Swift toolchain
if ! command -v swift >/dev/null 2>&1; then
  echo "[ERR] Swift / Xcode Command Line Tools not found." >&2
  echo "      Run: xcode-select --install" >&2
  exit 1
fi
echo "[OK] Swift: $(swift --version | head -n 1)"

# 2. Pick Python 3.11+ or uv
find_python() {
  for cand in python3.12 python3.11 python3.13 python3; do
    if command -v "$cand" >/dev/null 2>&1; then
      if "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
        command -v "$cand"
        return 0
      fi
    fi
  done
  return 1
}

if command -v uv >/dev/null 2>&1; then
  echo "[..] Setting up Python virtualenv via uv..."
  if [ ! -x "$ROOT/.venv/bin/python" ]; then
    uv venv --python 3.12 "$ROOT/.venv" || uv venv "$ROOT/.venv"
  fi
  uv pip install --python "$ROOT/.venv/bin/python" -e "$ROOT"
  # Install Silero VAD ONNX weights WITHOUT pulling 2GB PyTorch
  uv pip install --python "$ROOT/.venv/bin/python" --no-deps silero-vad
else
  PY_BIN="$(find_python || true)"
  if [ -z "$PY_BIN" ]; then
    echo "[ERR] Python 3.11+ is required (or install uv: brew install uv)." >&2
    exit 1
  fi
  echo "[..] Setting up Python virtualenv via $PY_BIN..."
  if [ ! -x "$ROOT/.venv/bin/python" ]; then
    "$PY_BIN" -m venv "$ROOT/.venv"
  fi
  "$ROOT/.venv/bin/python" -m pip install --upgrade pip wheel setuptools
  "$ROOT/.venv/bin/python" -m pip install -e "$ROOT"
  # Install Silero VAD ONNX weights WITHOUT pulling 2GB PyTorch
  "$ROOT/.venv/bin/python" -m pip install --no-deps silero-vad
fi

# 3. Verify local Silero ONNX VAD + Quartz bindings
echo "[..] Verifying Python runtime & local Silero ONNX VAD..."
"$ROOT/.venv/bin/python" -c "
from skydive_agent.audio.vad import make_vad
from skydive_agent.config import load_config
cfg = load_config('config.toml')
vad = make_vad(cfg.vad)
print('[OK] Local VAD backend ready:', vad.backend_name)
"

# 4. Build native Skydive-Agent.app & register local brain path
echo "[..] Building native macOS menu-bar app (Release)..."
chmod +x "$ROOT/app/scripts/bundle.sh" "$ROOT/start_app.sh"
"$ROOT/app/scripts/bundle.sh"

echo ""
echo "============================================================"
echo "  Install complete!"
echo "============================================================"
echo "Next steps:"
echo "  1. Configure your API Base URL, Model, and API Token in .env.local (see .env.example),"
echo "     config.toml, POST /v1/config, or directly inside the macOS App -> API Config."
echo "  2. Launch Siada Voice:"
echo "       ./start_app.sh"
echo "  3. First launch: grant macOS Microphone, Accessibility, and"
echo "     Screen Recording permissions when prompted (or in System Settings)."
echo "============================================================"
