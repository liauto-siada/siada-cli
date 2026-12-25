"""Built-in Qwen3-ASR-1.7B streaming + HTTP ASR server (WS /v1/audio/stream & POST /v1/audio/transcriptions)."""
from __future__ import annotations

import asyncio
import io
import json
import re
import time
import wave
from dataclasses import dataclass
from typing import Any, Protocol

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect


class ASRBackend(Protocol):
    name: str

    def transcribe_pcm(self, pcm16: bytes, sample_rate: int, language: str | None = None) -> str: ...
    def transcribe_wav(self, wav_bytes: bytes, language: str | None = None) -> str: ...


def _wav_to_pcm16(wav_bytes: bytes) -> tuple[bytes, int]:
    with wave.open(io.BytesIO(wav_bytes), "rb") as w:
        rate, channels, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if width != 2:
        raise ValueError(f"unsupported WAV width: {width}")
    if channels == 1:
        return raw, rate
    import numpy as np

    return np.frombuffer(raw, dtype=np.int16).reshape(-1, channels).mean(axis=1).astype(np.int16).tobytes(), rate


class Qwen3ASRBackend:
    """Native Qwen3-ASR-1.7B backend (qwen-asr vLLM streaming or transformers fallback)."""

    def __init__(self, model_id_or_path: str = "Qwen/Qwen3-ASR-1.7B", *, device: str = "auto", language: str | None = "zh"):
        self.model_id = model_id_or_path
        self.default_language = self._normalize_lang(language)
        self.name = f"qwen3-asr:{model_id_or_path}"
        self._mode = ""
        self._model: Any = None
        self._processor: Any = None

        try:
            from qwen_asr import Qwen3ASRModel

            if hasattr(Qwen3ASRModel, "LLM"):
                try:
                    self._model = Qwen3ASRModel.LLM(model=model_id_or_path)
                    self._mode = "qwen_asr_vllm"
                except Exception:
                    self._model = Qwen3ASRModel.from_pretrained(model_id_or_path, device_map=device)
                    self._mode = "qwen_asr_hf"
            else:
                self._model = Qwen3ASRModel.from_pretrained(model_id_or_path, device_map=device)
                self._mode = "qwen_asr_hf"
            return
        except ImportError:
            pass

        from transformers import AutoModelForMultimodalLM, AutoProcessor

        self._processor = AutoProcessor.from_pretrained(model_id_or_path, trust_remote_code=True)
        self._model = AutoModelForMultimodalLM.from_pretrained(model_id_or_path, device_map=device, trust_remote_code=True)
        self._mode = "transformers"

    @staticmethod
    def _normalize_lang(language: str | None) -> str | None:
        if not language:
            return None
        return {"zh": "Chinese", "zh-cn": "Chinese", "en": "English", "ja": "Japanese", "ko": "Korean", "auto": None}.get(
            language.strip().lower(), language
        )

    @property
    def supports_native_streaming(self) -> bool:
        return self._mode.startswith("qwen_asr") and hasattr(self._model, "init_streaming_state")

    def open_native_stream(self, language: str | None = None, chunk_size_sec: float = 1.0) -> Any:
        return self._model.init_streaming_state(
            context="",
            language=self._normalize_lang(language) or self.default_language,
            unfixed_chunk_num=2,
            unfixed_token_num=5,
            chunk_size_sec=chunk_size_sec,
        )

    @staticmethod
    def _pcm_to_f32_16k(pcm16: bytes, sample_rate: int) -> Any:
        import numpy as np

        if len(pcm16) < 2:
            return np.zeros(0, dtype=np.float32)
        audio = np.frombuffer(pcm16[: len(pcm16) - (len(pcm16) % 2)], dtype=np.int16).astype(np.float32) / 32768.0
        if sample_rate != 16000 and len(audio) > 0:
            new_len = max(1, int(round(len(audio) * 16000.0 / float(sample_rate))))
            audio = np.interp(np.linspace(0, len(audio) - 1, new_len), np.arange(len(audio)), audio).astype(np.float32)
        return audio

    @staticmethod
    def _extract_text(res: Any) -> str:
        if res is None:
            return ""
        if isinstance(res, str):
            return res.strip()
        if isinstance(res, list) and res:
            return str(getattr(res[0], "text", res[0])).strip()
        return str(getattr(res, "text", res)).strip()

    def stream_step(self, state: Any, pcm16: bytes, sample_rate: int) -> str:
        return self._extract_text(self._model.streaming_step(state, self._pcm_to_f32_16k(pcm16, sample_rate)))

    def stream_finish(self, state: Any) -> str:
        return self._extract_text(self._model.finish_streaming(state))

    def transcribe_pcm(self, pcm16: bytes, sample_rate: int, language: str | None = None) -> str:
        audio = self._pcm_to_f32_16k(pcm16, sample_rate)
        if len(audio) == 0:
            return ""
        lang = self._normalize_lang(language) or self.default_language
        if self._mode.startswith("qwen_asr"):
            return self._extract_text(self._model.transcribe(audio=(audio, 16000), language=lang))
        inputs = self._processor.apply_transcription_request(audio=audio, sampling_rate=16000)
        inputs = inputs.to(self._model.device, self._model.dtype)
        out_ids = self._model.generate(**inputs, max_new_tokens=256)
        gen = out_ids[:, inputs["input_ids"].shape[1] :]
        return self._processor.batch_decode(gen, skip_special_tokens=True)[0].strip()

    def transcribe_wav(self, wav_bytes: bytes, language: str | None = None) -> str:
        pcm, rate = _wav_to_pcm16(wav_bytes)
        return self.transcribe_pcm(pcm, rate, language=language)


class MockASRBackend:
    def __init__(self, reply: str = "Open browser"):
        self.name = "mock"
        self.reply = reply

    def transcribe_pcm(self, pcm16: bytes, sample_rate: int, language: str | None = None) -> str:
        return self.reply if pcm16 else ""

    def transcribe_wav(self, wav_bytes: bytes, language: str | None = None) -> str:
        return self.reply if wav_bytes else ""


@dataclass
class ASRServerConfig:
    backend: str = "qwen3-asr"
    model: str = "Qwen/Qwen3-ASR-1.7B"
    device: str = "auto"
    language: str = "zh"
    partial_step_ms: int = 500


def create_asr_backend(cfg: ASRServerConfig) -> ASRBackend:
    b = cfg.backend.strip().lower()
    if b == "mock":
        return MockASRBackend()
    if b in ("qwen3-asr", "qwen-asr", "qwen"):
        return Qwen3ASRBackend(cfg.model, device=cfg.device, language=cfg.language)
    if b == "faster-whisper":
        from faster_whisper import WhisperModel
        import numpy as np

        class _FW:
            name = f"faster-whisper:{cfg.model}"

            def __init__(self):
                self._m = WhisperModel(cfg.model, device="cpu" if cfg.device == "auto" else cfg.device, compute_type="int8")

            def transcribe_pcm(self, pcm16: bytes, sample_rate: int, language: str | None = None) -> str:
                audio = np.frombuffer(pcm16[: len(pcm16) - (len(pcm16) % 2)], dtype=np.int16).astype(np.float32) / 32768.0
                segs, _ = self._m.transcribe(audio, language=language or cfg.language, beam_size=1)
                return "".join(s.text for s in segs).strip()

            def transcribe_wav(self, wav_bytes: bytes, language: str | None = None) -> str:
                p, r = _wav_to_pcm16(wav_bytes)
                return self.transcribe_pcm(p, r, language)

        return _FW()
    if b == "funasr":
        from funasr import AutoModel
        import numpy as np

        class _Fun:
            name = f"funasr:{cfg.model}"

            def __init__(self):
                self._m = AutoModel(model=cfg.model, device="cpu" if cfg.device == "auto" else cfg.device, disable_update=True)

            def transcribe_pcm(self, pcm16: bytes, sample_rate: int, language: str | None = None) -> str:
                audio = np.frombuffer(pcm16[: len(pcm16) - (len(pcm16) % 2)], dtype=np.int16).astype(np.float32) / 32768.0
                res = self._m.generate(input=audio, fs=sample_rate, language=language or "auto", use_itn=True)
                return re.sub(r"<\|[^|]+\|>", "", str(res[0].get("text", ""))).strip() if res else ""

            def transcribe_wav(self, wav_bytes: bytes, language: str | None = None) -> str:
                p, r = _wav_to_pcm16(wav_bytes)
                return self.transcribe_pcm(p, r, language)

        return _Fun()
    raise ValueError(f"unknown ASR backend: {cfg.backend!r}")


def create_asr_app(cfg: ASRServerConfig | None = None, *, backend: ASRBackend | None = None) -> Starlette:
    c = cfg or ASRServerConfig()
    engine = backend or create_asr_backend(c)

    async def health(_req: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "backend": engine.name, "language": c.language})

    async def transcriptions(req: Request) -> JSONResponse:
        t0 = time.perf_counter()
        form = await req.form()
        upload = form.get("file")
        if upload is None:
            return JSONResponse({"error": "missing file"}, status_code=400)
        raw = await upload.read()  # type: ignore[union-attr]
        lang = str(form.get("language") or c.language or "") or None
        text = await asyncio.to_thread(engine.transcribe_wav, raw, lang)
        return JSONResponse({"text": text, "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1)})

    async def stream_ws(ws: WebSocket) -> None:
        await ws.accept()
        rate = int(ws.query_params.get("sample_rate", "16000"))
        lang = ws.query_params.get("language") or c.language or None
        buf = bytearray()
        last_pos = 0
        step_bytes = max(2, int(rate * (c.partial_step_ms / 1000.0)) * 2)
        native_state = (
            engine.open_native_stream(language=lang, chunk_size_sec=c.partial_step_ms / 1000.0)
            if isinstance(engine, Qwen3ASRBackend) and engine.supports_native_streaming
            else None
        )
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes"):
                    buf.extend(msg["bytes"])
                    if len(buf) - last_pos >= step_bytes:
                        delta = bytes(buf[last_pos:])
                        last_pos = len(buf)
                        if native_state is not None:
                            partial = await asyncio.to_thread(engine.stream_step, native_state, delta, rate)
                        else:
                            partial = await asyncio.to_thread(engine.transcribe_pcm, bytes(buf), rate, lang)
                        if partial:
                            await ws.send_json({"partial": partial, "is_final": False})
                elif msg.get("text"):
                    try:
                        ctrl = json.loads(msg["text"])
                    except json.JSONDecodeError:
                        continue
                    if isinstance(ctrl, dict) and ctrl.get("type") in ("eof", "CloseStream"):
                        if native_state is not None:
                            tail = bytes(buf[last_pos:])
                            if tail:
                                await asyncio.to_thread(engine.stream_step, native_state, tail, rate)
                            final_text = await asyncio.to_thread(engine.stream_finish, native_state)
                        else:
                            final_text = await asyncio.to_thread(engine.transcribe_pcm, bytes(buf), rate, lang)
                        await ws.send_json({"text": final_text, "is_final": True, "speech_final": True})
                        await ws.close()
                        break
        except WebSocketDisconnect:
            pass

    return Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/v1/audio/transcriptions", transcriptions, methods=["POST"]),
            WebSocketRoute("/v1/audio/stream", stream_ws),
        ]
    )
