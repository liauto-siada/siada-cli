"""CLI entrypoint for skydive-agent (`serve` | `asr-serve` | `mic` | `smoke`)."""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import sys
import uvicorn
from PIL import Image, ImageDraw

from .agent.runtime import SkyDiveRuntime
from .api.server import create_app
from .audio.asr import MockASR
from .audio.asr_server import ASRServerConfig, create_asr_app
from .audio.mic import list_input_devices, run_voice_client
from .config import load_config


def _make_synthetic_screen(label: str = "Desktop Ready") -> bytes:
    im = Image.new("RGB", (896, 560), (245, 247, 250))
    draw = ImageDraw.Draw(im)
    draw.rectangle([20, 20, 876, 80], fill=(35, 42, 56))
    draw.text((40, 42), f"Skydive-Agent Test Screen: {label}", fill=(255, 255, 255))
    draw.rectangle([60, 140, 420, 210], outline=(40, 120, 240), width=3, fill=(255, 255, 255))
    draw.text((80, 165), "Search Box (x=240, y=175)", fill=(30, 30, 30))
    draw.rectangle([450, 140, 620, 210], fill=(40, 120, 240))
    draw.text((495, 165), "Search Button", fill=(255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=70)
    return buf.getvalue()


def main(argv: list[str] | None = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(prog="skydive-agent", description="Skydive-Agent 7x24 local streaming agent")
    sub = parser.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="Start the 7x24 HTTP + WebSocket server")
    s.add_argument("--config", default="config.toml")
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    s.add_argument("--dialect", choices=["qwen4", "deepseek"])
    s.add_argument("--llm-base-url")
    s.add_argument("--model")
    s.add_argument("--vad-backend", choices=["auto", "silero", "energy"])
    s.add_argument("--asr-mode", choices=["local", "auto", "ws", "http", "mock"])
    s.add_argument("--asr-endpoint")
    s.add_argument("--dry-run", action="store_true", help="Force dry-run executor")
    s.add_argument("--live", action="store_true", help="Force real device executor (macOS / Windows / Android)")
    s.add_argument(
        "--target",
        choices=["auto", "macos", "windows", "android", "phone"],
        help="Control target device: auto (host OS), macos, windows, or android/phone (ADB)",
    )
    s.add_argument("--adb-serial", help="Specific Android ADB serial (e.g. emulator-5554 or 192.168.1.20:5555)")

    a = sub.add_parser("asr-serve", help="Start Qwen3-ASR-1.7B HTTP + WS streaming ASR server")
    a.add_argument("--host", default="127.0.0.1")
    a.add_argument("--port", type=int, default=8001)
    a.add_argument("--backend", choices=["qwen3-asr", "faster-whisper", "funasr", "mock"], default="qwen3-asr")
    a.add_argument("--model", default="Qwen/Qwen3-ASR-1.7B")
    a.add_argument("--device", default="auto")
    a.add_argument("--language", default="zh")

    m = sub.add_parser("mic", help="Stream local microphone or WAV to Skydive-Agent WS")
    m.add_argument("--url", default="ws://127.0.0.1:8790/v1/stream")
    m.add_argument("--wav")
    m.add_argument("--device")
    m.add_argument("--fast", action="store_true")
    m.add_argument("--list-devices", action="store_true")

    sm = sub.add_parser("smoke", help="Run a live end-to-end smoke test against the configured OpenAI-compatible Vision LLM server")
    sm.add_argument("--config", default="config.toml")
    sm.add_argument("--text", default="Click the Search Box and type hello world")
    sm.add_argument("--max-steps", type=int, default=2)

    args = parser.parse_args(argv)

    if args.cmd == "serve":
        from pathlib import Path

        cfg_arg = args.config if (args.config != "config.toml" or Path(args.config).is_file()) else None
        cfg = load_config(cfg_arg)
        if args.host:
            cfg.server.host = args.host
        if args.port:
            cfg.server.port = args.port
        if args.dialect:
            cfg.llm.dialect = args.dialect
        if args.llm_base_url:
            cfg.llm.base_url = args.llm_base_url.rstrip("/")
        if args.model:
            cfg.llm.model = args.model
        if args.vad_backend:
            cfg.vad.backend = args.vad_backend
        if args.asr_mode:
            cfg.asr.mode = args.asr_mode
        if args.asr_endpoint:
            cfg.asr.endpoint = args.asr_endpoint
        if args.dry_run:
            cfg.agent.dry_run = True
        elif args.live:
            cfg.agent.dry_run = False
        if args.target:
            cfg.agent.device_target = "android" if args.target == "phone" else args.target
        if args.adb_serial:
            cfg.agent.adb_serial = args.adb_serial
        uvicorn.run(create_app(cfg), host=cfg.server.host, port=cfg.server.port)
        return

    if args.cmd == "asr-serve":
        app = create_asr_app(
            ASRServerConfig(backend=args.backend, model=args.model, device=args.device, language=args.language)
        )
        uvicorn.run(app, host=args.host, port=args.port)
        return

    if args.cmd == "mic":
        if args.list_devices:
            for d in list_input_devices():
                print(d)
            return
        dev = int(args.device) if args.device and args.device.isdigit() else args.device
        asyncio.run(run_voice_client(args.url, wav_path=args.wav, device=dev, realtime=not args.fast))
        return

    if args.cmd == "smoke":
        cfg = load_config(args.config)
        cfg.agent.max_steps_per_task = args.max_steps
        cfg.agent.dry_run = True
        cfg.agent.auto_capture_screen = False

        async def _smoke() -> None:
            rt = SkyDiveRuntime(cfg, asr=MockASR())
            rt.update_frame(_make_synthetic_screen("Initial"), 896, 560, label="initial")
            rt.on_event(lambda ev: print(f"[{ev.type}] {json.dumps(ev.data, ensure_ascii=False)}", flush=True))
            res = await rt.submit_text(args.text, wait=True)
            print("\n=== SMOKE SUMMARY ===")
            print(json.dumps(res, ensure_ascii=False, indent=2))
            await rt.aclose()

        asyncio.run(_smoke())


if __name__ == "__main__":
    main()
