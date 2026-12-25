"""Private, persistent stdio connection to Siada CLI's provider runtime."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from pathlib import Path
from typing import Any, AsyncIterator

from .. import voice_timing as timing


def _report_cli(stage: str, data: dict[str, Any]) -> None:
    # Never forward text, errors, usage or arbitrary fields from a child process.
    stats = data.get("timing")
    if not isinstance(stats, dict):
        return
    metrics = {key: stats.get(key) for key in (
        "total_ms", "auth_ms", "connect_ms", "session_source", "session_acquire_ms", "prewarm_open_ms",
        "prewarm_auth_ms", "prewarm_connect_ms", "first_packet_ms", "first_event_ms",
        "first_text_ms", "has_final", "asr_end_to_finish_ms", "finish_to_upstream_end_ms",
        "tail_after_text_ms", "model_start_ms", "model_resolve_ms", "model_settings_ms",
        "model_first_event_ms", "model_first_text_ms", "model_total_ms",
    )}
    timing.mark(stage, ok=data.get("type") in ("asr_done", "done"), **metrics)


class BridgeDisconnected(RuntimeError):
    """The local provider process stopped before a request completed."""


class SiadaASRStream:
    """Per-utterance full-duplex ASR stream backed by the bridge's hot-standby pool."""

    def __init__(
        self,
        bridge: "SiadaProviderBridge",
        process: asyncio.subprocess.Process,
        stream_id: int,
    ) -> None:
        self._bridge = bridge
        self._process = process
        self.stream_id = stream_id
        self._started_at = time.perf_counter()
        self._write_lock = asyncio.Lock()
        self._finished = False
        self._closed = False

    async def _send_json(self, payload: dict[str, Any]) -> None:
        if self._closed or self._process.returncode is not None:
            return
        assert self._process.stdin is not None
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode()
        async with self._write_lock:
            if self._closed or self._process.returncode is not None:
                return
            self._process.stdin.write(line)
            await self._process.stdin.drain()

    async def send_chunk(self, pcm: bytes) -> None:
        if not pcm or self._finished or self._closed:
            return
        await self._send_json({
            "type": "asr_chunk",
            "stream_id": self.stream_id,
            "audio_b64": base64.b64encode(pcm).decode("ascii"),
        })

    async def finish(self) -> None:
        if self._finished or self._closed:
            return
        self._finished = True
        await self._send_json({"type": "asr_end", "stream_id": self.stream_id})

    async def cancel(self, *, close_standby: bool = False) -> None:
        if self._closed:
            return
        try:
            await self._send_json({
                "type": "asr_cancel",
                "stream_id": self.stream_id,
                "close_standby": close_standby,
            })
        except Exception:
            pass
        self._release()

    def _release(self) -> None:
        if not self._closed:
            self._closed = True
            self._bridge._release_stream_lock()

    async def events(self) -> AsyncIterator[tuple[str, bool, float]]:
        """Yield ``(text, is_final, elapsed_ms)`` events until ``asr_done`` or error."""
        assert self._process.stdout is not None
        completed = False
        try:
            while line := await asyncio.wait_for(self._process.stdout.readline(), timeout=35.0):
                data = json.loads(line)
                if data.get("stream_id") != self.stream_id:
                    continue
                etype = data.get("type")
                elapsed_ms = (time.perf_counter() - self._started_at) * 1000.0
                if etype in ("asr_done", "asr_error"):
                    _report_cli("cli_asr", data)
                if etype == "asr_partial":
                    text = str(data.get("text") or "").strip()
                    if text:
                        yield text, False, elapsed_ms
                elif etype == "asr_done":
                    completed = True
                    text = str(data.get("text") or "").strip()
                    if data.get("provider"):
                        self._bridge.provider = str(data["provider"])
                    yield text, True, elapsed_ms
                    return
                elif etype == "asr_error":
                    completed = True
                    raise RuntimeError(data.get("message", "Siada CLI 语音识别失败"))
            raise BridgeDisconnected("Siada CLI 语音识别连接已断开。")
        finally:
            if not completed:
                await self._bridge._close_process()
            self._release()


class SiadaProviderBridge:
    def __init__(self) -> None:
        self._process: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._next_stream_id = 0
        self.model = ""
        self.provider = ""
        self.text = ""
        self.usage: dict[str, Any] = {}
        self._model_selection = False
        self._model_override: str | None = None
        self._models: list[str] = []

    async def _ensure_process(self) -> asyncio.subprocess.Process:
        if self._process is not None and self._process.returncode is None:
            return self._process
        command = Path(os.environ.get("SIADA_VOICE_CLI", str(Path.home() / ".local/bin/siada-cli")))
        if not command.is_absolute() or not os.access(command, os.X_OK):
            raise RuntimeError("未找到 Siada CLI，请从 Siada App 启动语音助手。")
        process = await asyncio.create_subprocess_exec(
            str(command), "--voice-provider-bridge", stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            limit=1024 * 1024,
        )
        self._process = process
        try:
            assert process.stdout is not None
            line = await asyncio.wait_for(process.stdout.readline(), timeout=5.0)
            try:
                ready = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                ready = {}
            if not isinstance(ready, dict) or ready.get("type") != "ready" or ready.get("version") != 1:
                raise RuntimeError("当前 Siada CLI 版本不支持语音助手，请从新版 Siada App 启动或更新 CLI。")
            capabilities = ready.get("capabilities")
            self._model_selection = isinstance(capabilities, list) and "model_selection" in capabilities
            return process
        except BaseException:
            await self._close_process()
            raise

    async def _close_process(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()

    async def request(self, payload: dict[str, Any], *, reflect: bool = False) -> AsyncIterator[str]:
        trace = timing.current.get()
        if payload.get("type") not in ("transcribe", "completion"):
            trace = None
        if trace is not None:
            payload = {**payload, "trace_id": trace.trace_id}
        stage = "cli_batch_asr" if payload.get("type") == "transcribe" else (
            "cli_reflect" if reflect or payload.get("thinking") else "cli_fast"
        )
        queued = time.monotonic()
        async with self._lock:
            lock_ms = timing.elapsed(queued)
            self.usage = {}
            for attempt in range(2):
                completed = False
                yielded = False
                try:
                    start = time.monotonic()
                    cold = self._process is None or self._process.returncode is not None
                    process = await self._ensure_process()
                    if (payload.get("type") == "model_list" or payload.get("model")) and not self._model_selection:
                        completed = True
                        raise RuntimeError("当前 Siada CLI 版本不支持选择语音模型，请更新 CLI。")
                    ready_ms = timing.elapsed(start)
                    assert process.stdin is not None and process.stdout is not None
                    writing = time.monotonic()
                    process.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())
                    await process.stdin.drain()
                    if trace is not None:
                        timing.mark(stage + "_sent", lock_ms=lock_ms if not attempt else None,
                                    cold=cold, ready_ms=ready_ms, write_ms=timing.elapsed(writing), retry=attempt)
                    while line := await asyncio.wait_for(process.stdout.readline(), timeout=125):
                        data = json.loads(line)
                        if trace is not None and data.get("type") in ("done", "error"):
                            _report_cli(stage, data)
                        if data.get("type") == "delta":
                            yielded = True
                            yield data["text"]
                        elif data.get("type") == "done":
                            if model := data.get("model"):
                                self.model = model
                                self._model_override = payload.get("model")
                            self.provider = data.get("provider", "") or self.provider
                            self.text = data.get("text", "")
                            self.usage = data.get("usage", {})
                            if payload.get("type") == "model_list":
                                models = data.get("models")
                                self._models = [name for name in models if isinstance(name, str)] if isinstance(models, list) else []
                            completed = True
                            return
                        elif data.get("type") == "error":
                            completed = True
                            raise RuntimeError(data.get("message", "Siada CLI provider error"))
                    raise BridgeDisconnected("Siada CLI provider 已退出。")
                except (BrokenPipeError, ConnectionResetError, BridgeDisconnected) as exc:
                    if yielded or attempt == 1:
                        raise RuntimeError("Siada CLI 连接已断开，请重新开启监听。") from exc
                    # No model output escaped: restart one dead local connection and retry.
                finally:
                    if not completed:
                        if trace is not None:
                            timing.mark(stage + "_interrupted", retry=attempt, elapsed_ms=timing.elapsed(start))
                        await self._close_process()

    async def status(self, model: str = "") -> dict[str, Any]:
        # Avoid fighting an in-flight model call when settings poll every 3s.
        if self._lock.locked() and self.model and self._model_override == (model or None):
            return {"model": self.model, "provider": self.provider}
        payload = {"type": "status"}
        if model:
            payload["model"] = model
        async for _ in self.request(payload):
            pass
        return {"model": self.model, "provider": self.provider}

    async def list_models(self) -> list[str]:
        async for _ in self.request({"type": "model_list"}):
            pass
        return self._models

    async def asr_status(self) -> dict[str, Any]:
        if self._lock.locked() and self.provider:
            return {"provider": self.provider}
        async for _ in self.request({"type": "asr_status"}):
            pass
        return {"provider": self.provider}

    async def transcribe(self, pcm: bytes, rate: int, *, language: str = "") -> str:
        payload: dict[str, Any] = {
            "type": "transcribe",
            "audio_b64": base64.b64encode(pcm).decode("ascii"),
            "sample_rate": int(rate),
        }
        if language:
            payload["language"] = language
        async for _ in self.request(payload):
            pass
        return self.text

    def _release_stream_lock(self) -> None:
        if self._lock.locked():
            self._lock.release()

    async def prewarm_asr(self, rate: int = 16000, *, language: str = "") -> None:
        if self._lock.locked():
            return
        async with self._lock:
            process = await self._ensure_process()
            payload: dict[str, Any] = {"type": "asr_prewarm", "sample_rate": int(rate)}
            if language:
                payload["language"] = language
            assert process.stdin is not None
            process.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())
            await process.stdin.drain()

    async def close_asr_standby(self) -> None:
        if self._process is None or self._process.returncode is not None:
            return
        if self._lock.locked():
            return
        async with self._lock:
            if self._process is None or self._process.returncode is not None:
                return
            assert self._process.stdin is not None
            self._process.stdin.write((json.dumps({"type": "asr_cancel", "close_standby": True}) + "\n").encode())
            await self._process.stdin.drain()

    async def open_asr_stream(self, rate: int = 16000, *, language: str = "") -> SiadaASRStream:
        queued = time.monotonic()
        await self._lock.acquire()
        try:
            start = time.monotonic()
            cold = self._process is None or self._process.returncode is not None
            process = await self._ensure_process()
            ready_ms = timing.elapsed(start)
            self._next_stream_id += 1
            stream_id = self._next_stream_id
            payload: dict[str, Any] = {
                "type": "asr_start",
                "stream_id": stream_id,
                "sample_rate": int(rate),
            }
            trace = timing.current.get()
            if trace is not None:
                payload["trace_id"] = trace.trace_id
            if language:
                payload["language"] = language
            assert process.stdin is not None
            process.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())
            await process.stdin.drain()
            timing.mark("cli_asr_sent", lock_ms=(start - queued) * 1000, cold=cold, ready_ms=ready_ms)
            return SiadaASRStream(self, process, stream_id)
        except BaseException:
            await self._close_process()
            self._release_stream_lock()
            raise

    async def aclose(self) -> None:
        async with self._lock:
            await self._close_process()
