"""Fast ASR clients: Built-in local SenseVoice-Small int8 (sherpa-onnx), remote OpenAI-compatible HTTP/WS, and Mock."""
from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import threading
import time
import urllib.request
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Protocol, runtime_checkable
from urllib.parse import urlencode

import httpx
import numpy as np

from ..config import ASRConfig

_SENSEVOICE_FILES = ("tokens.txt", "model.int8.onnx")
_SENSEVOICE_MIRRORS = (
    "https://hf-mirror.com/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main",
    "https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main",
)


def pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def default_local_asr_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Skydive-Agent" / "models" / "sensevoice"
    if sys.platform == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA")
        base = Path(local_appdata) if local_appdata else (Path.home() / "AppData" / "Local")
        return base / "MiniSkydive" / "models" / "sensevoice"
    return Path.home() / ".cache" / "skydive-agent" / "models" / "sensevoice"


def resolve_sensevoice_dir(configured: str = "") -> Path:
    """Locate cached or bundled SenseVoice-Small int8 model directory."""
    candidates: list[Path] = []
    if configured:
        candidates.append(Path(configured).expanduser())
    if env_dir := os.environ.get("SKYDIVE_LOCAL_ASR_DIR"):
        candidates.append(Path(env_dir).expanduser())
    # Bundled inside standalone macOS .app / Windows dir (`models/sensevoice`)
    try:
        cwd_models = Path.cwd() / "models" / "sensevoice"
        if cwd_models.is_dir():
            candidates.append(cwd_models)
    except OSError:
        pass
    pkg_dir = Path(__file__).resolve()
    for parent in pkg_dir.parents:
        res_models = parent / "models" / "sensevoice"
        if res_models.is_dir():
            candidates.append(res_models)
            break
    candidates.append(default_local_asr_dir())
    for cand in candidates:
        if (cand / "model.int8.onnx").is_file() and (cand / "tokens.txt").is_file():
            return cand
    return candidates[0] if configured else default_local_asr_dir()


def ensure_sensevoice_model(model_dir: Path) -> Path:
    """Ensure `model.int8.onnx` and `tokens.txt` exist locally, downloading on first run if needed."""
    model_dir.mkdir(parents=True, exist_ok=True)
    missing = [f for f in _SENSEVOICE_FILES if not (model_dir / f).is_file() or (model_dir / f).stat().st_size == 0]
    if not missing:
        return model_dir
    for fname in missing:
        dst = model_dir / fname
        tmp = model_dir / f".{fname}.part"
        last_err: Exception | None = None
        for base in _SENSEVOICE_MIRRORS:
            url = f"{base}/{fname}"
            try:
                print(f"[ASR] Downloading built-in SenseVoice-Small ({fname}) -> {dst} ...", flush=True)
                req = urllib.request.Request(url, headers={"User-Agent": "MiniSkydive/0.2"})
                with urllib.request.urlopen(req, timeout=15) as resp, tmp.open("wb") as out:
                    while chunk := resp.read(256 * 1024):
                        out.write(chunk)
                tmp.replace(dst)
                last_err = None
                break
            except Exception as exc:
                last_err = exc
                tmp.unlink(missing_ok=True)
        if last_err is not None:
            raise RuntimeError(f"Failed to download built-in SenseVoice model ({fname}): {last_err}") from last_err
    return model_dir


@dataclass(frozen=True)
class ASREvent:
    text: str
    is_final: bool = True
    elapsed_ms: float = 0.0


@runtime_checkable
class FastASR(Protocol):
    name: str

    async def transcribe(self, pcm: bytes, rate: int) -> ASREvent: ...


class LocalSenseVoiceASR:
    """Built-in on-device bilingual streaming ASR powered by sherpa-onnx SenseVoice-Small int8 (~20ms partial)."""

    def __init__(self, cfg: ASRConfig, *, auto_download: bool = True):
        self.cfg = cfg
        self.auto_download = auto_download
        self.name = "local:sensevoice-int8"
        self._recognizer: Any = None
        self._lock = threading.Lock()
        self._model_dir: Path | None = None

    def _ensure_loaded_sync(self) -> Any:
        if self._recognizer is not None:
            return self._recognizer
        with self._lock:
            if self._recognizer is not None:
                return self._recognizer
            try:
                import sherpa_onnx
            except ImportError as exc:
                raise RuntimeError(
                    "Built-in local ASR requires `sherpa-onnx` (install with `pip install sherpa-onnx`)."
                ) from exc
            model_dir = resolve_sensevoice_dir(self.cfg.local_model_dir)
            if self.auto_download:
                ensure_sensevoice_model(model_dir)
            model_path = model_dir / "model.int8.onnx"
            tokens_path = model_dir / "tokens.txt"
            if not model_path.is_file() or not tokens_path.is_file():
                raise FileNotFoundError(f"SenseVoice model files not found in {model_dir}")
            t0 = time.perf_counter()
            threads = max(2, min(4, os.cpu_count() or 4))
            self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(model_path),
                tokens=str(tokens_path),
                num_threads=threads,
                language=self.cfg.language or "",
                use_itn=True,
                debug=False,
            )
            self._model_dir = model_dir
            print(
                f"[ASR] Loaded built-in SenseVoice-Small int8 in {(time.perf_counter() - t0) * 1000:.0f}ms ({model_dir})",
                flush=True,
            )
            return self._recognizer

    def _transcribe_sync(self, pcm: bytes, rate: int) -> str:
        if len(pcm) < 320:
            return ""
        rec = self._ensure_loaded_sync()
        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        with self._lock:
            stream = rec.create_stream()
            stream.accept_waveform(rate, samples)
            rec.decode_stream(stream)
            return str(stream.result.text or "").strip()

    async def prewarm(self) -> None:
        await asyncio.to_thread(self._ensure_loaded_sync)

    async def transcribe(self, pcm: bytes, rate: int) -> ASREvent:
        t0 = time.perf_counter()
        text = await asyncio.to_thread(self._transcribe_sync, pcm, rate)
        return ASREvent(text=text, is_final=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

    async def aclose(self) -> None:
        return None


class HttpFastASR:
    def __init__(self, cfg: ASRConfig, *, http_client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self.name = f"http:{cfg.model}"
        self._owns = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=httpx.Timeout(cfg.timeout_s, connect=5.0))

    async def transcribe(self, pcm: bytes, rate: int) -> ASREvent:
        t0 = time.perf_counter()
        headers = {}
        if key := self.cfg.api_key():
            headers["Authorization"] = f"Bearer {key}"
        data: dict[str, str] = {"model": self.cfg.model}
        if self.cfg.language:
            data["language"] = self.cfg.language
        resp = await self._client.post(
            self.cfg.endpoint,
            headers=headers,
            data=data,
            files={"file": ("utterance.wav", pcm_to_wav(pcm, rate), "audio/wav")},
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if resp.status_code >= 400:
            raise RuntimeError(f"ASR HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            payload = resp.json()
            text = str(payload.get("text") or "").strip() if isinstance(payload, dict) else str(payload).strip()
        except Exception:
            text = resp.text.strip()
        return ASREvent(text=text, is_final=True, elapsed_ms=elapsed_ms)

    async def aclose(self) -> None:
        if self._owns:
            await self._client.aclose()


async def _ws_connect(url: str, headers: dict[str, str]):
    import websockets

    return await websockets.connect(url, additional_headers=headers or None, open_timeout=10.0)


class WebSocketStreamingASR:
    def __init__(self, cfg: ASRConfig, *, connect: Callable[[str, dict[str, str]], Any] = _ws_connect):
        self.cfg = cfg
        self.name = f"ws:{cfg.model}"
        self._connect = connect

    def _ws_url(self, rate: int) -> str:
        url = self.cfg.endpoint
        if url.startswith("http://"):
            url = "ws://" + url[len("http://") :]
        elif url.startswith("https://"):
            url = "wss://" + url[len("https://") :]
        qs = urlencode({"model": self.cfg.model, "sample_rate": rate, "language": self.cfg.language})
        return f"{url}{'&' if '?' in url else '?'}{qs}"

    async def stream_utterance(self, pcm_chunks: AsyncIterator[bytes], rate: int) -> AsyncIterator[ASREvent]:
        t0 = time.perf_counter()
        headers = {"Authorization": f"Bearer {k}"} if (k := self.cfg.api_key()) else {}
        ws = await self._connect(self._ws_url(rate), headers)

        async def sender() -> None:
            async for chunk in pcm_chunks:
                if chunk:
                    await ws.send(chunk)
            await ws.send(json.dumps({"type": "eof"}))

        send_task = asyncio.create_task(sender())
        try:
            async for raw in ws:
                if isinstance(raw, bytes):
                    continue
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                text = (msg.get("final") or msg.get("text") or msg.get("transcript") or msg.get("partial") or "").strip()
                if not text:
                    continue
                is_final = bool(msg.get("is_final") or msg.get("final") or msg.get("type") == "final")
                yield ASREvent(text=text, is_final=is_final, elapsed_ms=(time.perf_counter() - t0) * 1000.0)
            await send_task
        finally:
            if not send_task.done():
                send_task.cancel()
                await asyncio.gather(send_task, return_exceptions=True)
            await ws.close()

    async def transcribe(self, pcm: bytes, rate: int) -> ASREvent:
        t0 = time.perf_counter()

        async def one_shot() -> AsyncIterator[bytes]:
            step = max(2, int(rate * 0.1) * 2)
            for i in range(0, len(pcm), step):
                yield pcm[i : i + step]

        finals: list[str] = []
        last_partial = ""
        async for ev in self.stream_utterance(one_shot(), rate):
            if ev.is_final:
                finals.append(ev.text)
                last_partial = ""
            else:
                last_partial = ev.text
        text = " ".join([*finals, *([last_partial] if last_partial else [])]).strip()
        return ASREvent(text=text, is_final=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)


class SiadaBridgeASR:
    """Speech recognition backed by Siada CLI's private provider bridge."""

    supports_streaming = True

    def __init__(self, cfg: ASRConfig, *, bridge: Any | None = None):
        from ..llm.siada_bridge import SiadaProviderBridge

        self.cfg = cfg
        self.name = "siada:asr"
        self.bridge = bridge or SiadaProviderBridge()

    async def prewarm(self) -> None:
        """Warm up 1 standby WebSocket connection ahead of the first utterance."""
        await self.bridge.prewarm_asr(16000, language=self.cfg.language or "")

    async def close_standby(self) -> None:
        await self.bridge.close_asr_standby()

    async def open_stream(self, rate: int = 16000) -> Any:
        return await self.bridge.open_asr_stream(rate, language=self.cfg.language or "")

    async def transcribe(self, pcm: bytes, rate: int) -> ASREvent:
        t0 = time.perf_counter()
        text = await self.bridge.transcribe(pcm, rate, language=self.cfg.language or "")
        return ASREvent(text=text.strip(), is_final=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

    async def status(self) -> dict[str, Any]:
        return await self.bridge.asr_status()

    async def aclose(self) -> None:
        await self.bridge.aclose()


class DynamicASR:
    """Hot-swappable ASR dispatcher that follows live `ASRConfig.mode` updates without restart."""

    def __init__(
        self,
        cfg: ASRConfig,
        *,
        local_asr: LocalSenseVoiceASR | None = None,
        http_asr: HttpFastASR | None = None,
        ws_asr: WebSocketStreamingASR | None = None,
        siada_asr: SiadaBridgeASR | None = None,
    ):
        self.cfg = cfg
        self._local = local_asr
        self._http = http_asr
        self._ws = ws_asr
        self._siada = siada_asr

    def _effective_mode(self) -> str:
        mode = (self.cfg.mode or "local").strip().lower()
        if mode == "auto":
            return "http" if self.cfg.api_key() else "local"
        return mode

    @property
    def name(self) -> str:
        m = self._effective_mode()
        if m == "local":
            return "local:sensevoice-int8"
        if m == "siada":
            return "siada:asr"
        if m == "ws":
            return f"ws:{self.cfg.model}"
        if m == "mock":
            return "mock"
        return f"http:{self.cfg.model}"

    def _active_backend(self) -> FastASR:
        m = self._effective_mode()
        if m == "local":
            if self._local is None:
                self._local = LocalSenseVoiceASR(self.cfg)
            return self._local
        if m == "siada":
            if self._siada is None:
                self._siada = SiadaBridgeASR(self.cfg)
            return self._siada
        if m == "ws":
            if self._ws is None:
                self._ws = WebSocketStreamingASR(self.cfg)
            return self._ws
        if m == "mock":
            return MockASR()
        if self._http is None:
            self._http = HttpFastASR(self.cfg)
        return self._http

    async def prewarm(self) -> None:
        if self._effective_mode() == "local":
            backend = self._active_backend()
            if hasattr(backend, "prewarm"):
                await backend.prewarm()  # type: ignore[attr-defined]
        elif self._effective_mode() == "siada":
            if self._siada is None:
                self._siada = SiadaBridgeASR(self.cfg)
            await self._siada.prewarm()

    @property
    def supports_streaming(self) -> bool:
        return self._effective_mode() == "siada"

    async def open_stream(self, rate: int = 16000) -> Any:
        if self._siada is None:
            self._siada = SiadaBridgeASR(self.cfg)
        return await self._siada.open_stream(rate)

    async def close_standby(self) -> None:
        if self._siada is not None:
            await self._siada.close_standby()

    async def siada_status(self) -> dict[str, Any]:
        if self._siada is None:
            self._siada = SiadaBridgeASR(self.cfg)
        return await self._siada.status()

    async def transcribe(self, pcm: bytes, rate: int) -> ASREvent:
        return await self._active_backend().transcribe(pcm, rate)

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
        if self._local is not None:
            await self._local.aclose()
        if self._siada is not None:
            await self._siada.aclose()


class MockASR:
    def __init__(self, text: str = "Open the browser and search"):
        self.text = text
        self.name = "mock"
        self.calls = 0

    async def transcribe(self, pcm: bytes, rate: int) -> ASREvent:
        self.calls += 1
        return ASREvent(text=self.text, is_final=True, elapsed_ms=1.0)


def make_asr(cfg: ASRConfig) -> FastASR:
    mode = cfg.mode.strip().lower()
    if mode == "mock":
        return MockASR()
    if mode in ("local", "http", "ws", "auto", "siada"):
        return DynamicASR(cfg)
    raise ValueError(f"unknown ASR mode: {cfg.mode!r}")
