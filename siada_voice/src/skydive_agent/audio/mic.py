"""Local 7x24 microphone & WAV streaming client for Skydive-Agent."""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import wave
from pathlib import Path
from typing import AsyncIterator

import websockets


async def iter_wav_pcm16(wav_path: str | Path, *, chunk_ms: int = 30, realtime: bool = True) -> AsyncIterator[bytes]:
    with wave.open(str(wav_path), "rb") as w:
        rate, channels, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        if width != 2:
            raise ValueError(f"WAV must be 16-bit PCM, got {width * 8}-bit")
        raw = w.readframes(w.getnframes())
    if channels != 1 or rate != 16000:
        import numpy as np

        arr = np.frombuffer(raw, dtype=np.int16)
        if channels != 1:
            arr = arr.reshape(-1, channels).mean(axis=1)
        if rate != 16000 and len(arr) > 0:
            new_len = max(1, int(round(len(arr) * 16000.0 / rate)))
            arr = np.interp(np.linspace(0, len(arr) - 1, new_len), np.arange(len(arr)), arr)
        raw = arr.astype(np.int16).tobytes()
    step = max(2, int(16000 * chunk_ms / 1000.0) * 2)
    for i in range(0, len(raw), step):
        yield raw[i : i + step]
        if realtime:
            await asyncio.sleep(chunk_ms / 1000.0)


async def iter_microphone_pcm16(*, sample_rate: int = 16000, chunk_ms: int = 30, device: int | str | None = None) -> AsyncIterator[bytes]:
    blocksize = int(sample_rate * chunk_ms / 1000)
    try:
        import sounddevice as sd

        loop = asyncio.get_running_loop()
        q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=128)

        def cb(indata, frames, time_info, status) -> None:
            try:
                loop.call_soon_threadsafe(q.put_nowait, bytes(indata))
            except Exception:
                pass

        with sd.RawInputStream(samplerate=sample_rate, blocksize=blocksize, device=device, channels=1, dtype="int16", callback=cb):
            while True:
                yield await q.get()
        return
    except ImportError:
        pass

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("Neither sounddevice nor ffmpeg available for mic capture")
    if sys.platform == "darwin":
        src = ["-f", "avfoundation", "-i", f":{device if device is not None else 0}"]
    elif sys.platform == "win32":
        src = ["-f", "dshow", "-i", f"audio={device}" if device else "audio=default"]
    else:
        src = ["-f", "alsa", "-i", str(device or "default")]
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-loglevel", "error", *src, "-ac", "1", "-ar", str(sample_rate), "-f", "s16le", "pipe:1",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    assert proc.stdout is not None
    try:
        while True:
            yield await proc.stdout.readexactly(blocksize * 2)
    except asyncio.IncompleteReadError:
        return
    finally:
        if proc.returncode is None:
            proc.terminate()
            await proc.wait()


def list_input_devices() -> list[str]:
    try:
        import sounddevice as sd

        return [
            f"[{i}] {d['name']} (ch={d['max_input_channels']}, sr={int(d['default_samplerate'])})"
            for i, d in enumerate(sd.query_devices())
            if d.get("max_input_channels", 0) > 0
        ]
    except Exception:
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg and sys.platform == "darwin":
            p = subprocess.run([ffmpeg, "-f", "avfoundation", "-list_devices", "true", "-i", ""], capture_output=True, text=True)
            return [line.strip() for line in p.stderr.splitlines() if "AVFoundation" in line]
        return []


async def run_voice_client(ws_url: str = "ws://127.0.0.1:8790/v1/stream", *, wav_path: str | None = None, device: int | str | None = None, realtime: bool = True) -> None:
    async with websockets.connect(ws_url, max_size=16 * 1024 * 1024) as ws:
        async def recv() -> None:
            async for raw in ws:
                if isinstance(raw, str):
                    print(raw, flush=True)

        task = asyncio.create_task(recv())
        try:
            src = iter_wav_pcm16(wav_path, realtime=realtime) if wav_path else iter_microphone_pcm16(device=device)
            async for chunk in src:
                await ws.send(chunk)
            if wav_path:
                await ws.send(json.dumps({"type": "audio_flush"}))
                await asyncio.sleep(2.0)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
