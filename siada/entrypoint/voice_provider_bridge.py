"""Private stdio bridge for the desktop voice companion's model requests."""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import re
import sys
import time
from contextlib import aclosing, redirect_stdout
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from siada.internal.provider.li.asr import LiASRTiming
    from siada.provider.asr import ASRSessionConfig

_MAX_AUDIO_BYTES = 20 * 1024 * 1024
_ASR_CHUNK_BYTES = 3200  # 100ms at 16kHz, 16-bit mono PCM
_ASR_TIMEOUT_S = 30.0
_STANDBY_MAX_AGE_S = 25.0
_TRACE_ID = re.compile(r"[0-9a-f]{32}")


def _ms(start: float, end: float) -> float:
    return (end - start) * 1000


class _RequestTiming:
    """Measure request-local spans; prewarm work is reported separately."""

    def __init__(self, req_type: str) -> None:
        self.started_at = time.monotonic()
        self.fields: dict[str, float | bool | str] = {}
        if req_type != "completion":
            self.fields["has_final"] = False
        self.li: LiASRTiming | None = None
        self.model_started_at: float | None = None
        self.asr_end_at: float | None = None
        self.finish_sent_at: float | None = None
        self.last_text_at: float | None = None
        self.upstream_end_at: float | None = None

    def observe_asr_event(self, text: str, is_final: bool) -> None:
        now = time.monotonic()
        elapsed = _ms(self.started_at, now)
        self.fields.setdefault("first_event_ms", elapsed)
        if text:
            self.fields.setdefault("first_text_ms", elapsed)
            self.last_text_at = now
        if is_final:
            self.fields["has_final"] = True

    def attach(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = time.monotonic()
        fields = {**self.fields, "total_ms": _ms(self.started_at, now)}
        if self.model_started_at is not None:
            fields["model_total_ms"] = _ms(self.model_started_at, now)
        if self.finish_sent_at is not None:
            if self.asr_end_at is not None:
                fields["asr_end_to_finish_ms"] = _ms(self.asr_end_at, self.finish_sent_at)
            # Do not turn an upstream end that preceded the send into a zero wait.
            if self.upstream_end_at is not None and self.upstream_end_at >= self.finish_sent_at:
                fields["finish_to_upstream_end_ms"] = _ms(self.finish_sent_at, self.upstream_end_at)
                if self.last_text_at is not None:
                    # Only count the part after finish, even if text arrived mid-speech.
                    fields["tail_after_text_ms"] = _ms(
                        max(self.last_text_at, self.finish_sent_at), self.upstream_end_at,
                    )
        if self.li is not None:
            prefix = "prewarm_" if fields.get("session_source") in {"warm", "wait"} else ""
            if self.li.auth_ms is not None:
                fields[f"{prefix}auth_ms"] = self.li.auth_ms
            if self.li.connect_ms is not None:
                fields[f"{prefix}connect_ms"] = self.li.connect_ms
            if self.li.first_packet_at is not None:
                fields["first_packet_ms"] = _ms(self.started_at, self.li.first_packet_at)
            if self.li.has_final:
                fields["has_final"] = True
        return {**payload, "timing": fields}


def _request_timing(req_type: Any, trace_id: Any) -> _RequestTiming | None:
    if (
        req_type in ("asr_start", "transcribe", "completion")
        and isinstance(trace_id, str)
        and _TRACE_ID.fullmatch(trace_id)
    ):
        return _RequestTiming(req_type)
    return None


def _with_timing(payload: dict[str, Any], timing: _RequestTiming | None) -> dict[str, Any]:
    return timing.attach(payload) if timing is not None else payload


def _open_asr_session(
    provider: Any, config: ASRSessionConfig, *, collect_timing: bool,
) -> tuple[Any, LiASRTiming | None]:
    if collect_timing:
        try:
            from siada.provider.li.asr import LiASRTiming, LiRealtimeASRProvider
        except ImportError:
            pass  # The internal provider is optional in public builds.
        else:
            if isinstance(provider, LiRealtimeASRProvider):
                timing = LiASRTiming()
                return provider.open_session(config, timing=timing), timing
    return provider.open_session(config), None


class VoiceConfigurationError(ValueError):
    pass


def resolve_voice_asr() -> tuple[str, Any]:
    from siada.provider.asr import get_asr_provider, resolve_asr_provider_name

    provider_name = resolve_asr_provider_name()
    asr_provider = get_asr_provider(provider_name)
    if not asr_provider.is_available():
        raise VoiceConfigurationError(
            f"当前 Siada CLI provider（{provider_name}）未配置可用的语音识别服务。"
        )
    return provider_name, asr_provider


async def transcribe_voice_audio(
    pcm_bytes: bytes,
    *,
    sample_rate: int = 16000,
    language: str | None = None,
    timing: _RequestTiming | None = None,
) -> tuple[str, str]:
    from siada.provider.asr import ASRSessionConfig

    provider_name, asr_provider = resolve_voice_asr()
    if len(pcm_bytes) < 320:
        return "", provider_name

    config = ASRSessionConfig(
        audio_format="pcm",
        sample_rate=sample_rate,
        language=language or None,
    )
    latest_text = ""
    final_text = ""

    async with asyncio.timeout(_ASR_TIMEOUT_S):
        acquire_started = time.monotonic() if timing is not None else 0.0
        cm, li_timing = _open_asr_session(asr_provider, config, collect_timing=timing is not None)
        if timing is not None:
            timing.li = li_timing
        async with cm as session:
            if timing is not None:
                timing.fields["session_source"] = "fresh"
                timing.fields["session_acquire_ms"] = _ms(acquire_started, time.monotonic())

            async def _send() -> None:
                for offset in range(0, len(pcm_bytes), _ASR_CHUNK_BYTES):
                    await session.send_audio(pcm_bytes[offset : offset + _ASR_CHUNK_BYTES])
                await session.finish()
                if timing is not None:
                    timing.finish_sent_at = time.monotonic()

            send_task = asyncio.create_task(_send())
            try:
                async for event in session.events():
                    text = (event.text or "").strip()
                    if timing is not None:
                        timing.observe_asr_event(text, event.is_final)
                    if text:
                        latest_text = text
                        if event.is_final:
                            final_text = text
                if timing is not None:
                    timing.upstream_end_at = time.monotonic()
                await send_task
            finally:
                if not send_task.done():
                    send_task.cancel()
                    await asyncio.gather(send_task, return_exceptions=True)

    return (final_text or latest_text), provider_name


def _custom_voice_models() -> list[str]:
    from siada.config.model_config import load_user_model_config

    config = load_user_model_config()
    return [model.model_name for model in (config.models or []) if model.supports_images] if config else []


def list_voice_models() -> list[str]:
    from siada.config.conf_store import get_conf_section
    from siada.models.model_run_config import ModelRunConfig
    from siada.provider.provider_factory import resolve_provider_by_model
    from siada.services.model_info_service import ModelInfoService

    section = get_conf_section("llm_config")
    provider = resolve_provider_by_model(None, section.get("provider") or ModelRunConfig.get_default_config().provider)
    if provider in (None, "default"):
        names = _custom_voice_models()
    else:
        ModelInfoService.get_selectable_model_names()
        names = [model.model_name for model in ModelInfoService.get_models_with_images()]
    return list(dict.fromkeys(names))


def resolve_voice_model(selected_model: str | None = None) -> tuple[str, str, dict[str, Any]]:
    from siada.config.conf_store import get_conf_section, resolve_llm_api_key
    from siada.models.model_run_config import ModelRunConfig
    from siada.models.model_base_config import get_model_config
    from siada.provider.provider_factory import resolve_provider_by_model

    section = get_conf_section("llm_config")
    defaults = ModelRunConfig.get_default_config()
    model = selected_model or section.get("model") or defaults.model_name
    provider = resolve_provider_by_model(model, section.get("provider") or defaults.provider) or "default"
    if not model:
        raise VoiceConfigurationError("请先在 Siada CLI 中配置模型。")
    config = get_model_config(model)
    if selected_model:
        if provider == "default":
            available = model in _custom_voice_models()
        else:
            available = config.supports_images if config else model in list_voice_models()
        if not available:
            raise VoiceConfigurationError("所选语音模型不在当前视觉模型目录中，请重新选择。")
    elif config is not None and config.supports_images is False:
        vision = section.get("vision_model")
        if not vision:
            raise VoiceConfigurationError("当前 Siada CLI 模型不支持图片输入，请配置支持视觉的模型或 llm_config.vision_model。")
        model = vision
        provider = resolve_provider_by_model(model, section.get("vision_provider") or provider) or "default"
        vision_config = get_model_config(model)
        if vision_config is not None and vision_config.supports_images is False:
            raise VoiceConfigurationError("Siada CLI 配置的 vision_model 不支持图片输入。")
    options: dict[str, Any] = {}
    if provider == "default":
        if section.get("base_url"):
            options["base_url"] = section["base_url"]
        key = resolve_llm_api_key(section.get("api_key"))
        if key:
            options["api_key"] = key
    return model, provider, options


async def handle_request(
    request: dict[str, Any],
    emit: Callable[[dict[str, Any]], None],
    *,
    timing: _RequestTiming | None = None,
) -> None:
    req_type = request.get("type")
    if timing is None:
        timing = _request_timing(req_type, request.get("trace_id"))
    if req_type == "asr_status":
        provider_name, _ = resolve_voice_asr()
        emit({"type": "done", "provider": provider_name})
        return
    if req_type == "model_list":
        emit({"type": "done", "models": await asyncio.to_thread(list_voice_models)})
        return
    if req_type == "transcribe":
        audio_b64 = request.get("audio_b64")
        if not isinstance(audio_b64, str):
            raise ValueError("Invalid voice transcribe request")
        try:
            pcm_bytes = base64.b64decode(audio_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("Invalid base64 audio payload") from exc
        if len(pcm_bytes) > _MAX_AUDIO_BYTES:
            raise ValueError("Audio payload exceeds maximum size")
        sample_rate = int(request.get("sample_rate", 16000))
        language = request.get("language")
        text, provider_name = await transcribe_voice_audio(
            pcm_bytes,
            sample_rate=sample_rate,
            language=language if isinstance(language, str) and language.strip() else None,
            timing=timing,
        )
        emit(_with_timing({"type": "done", "text": text, "provider": provider_name}, timing))
        return

    from siada.models.model_run_config import ModelRunConfig
    from siada.models.model_setting_converter import ModelSettingsConverter
    from siada.config.conf_store import get_conf_section
    from siada.provider.one_shot import stream_one_shot_completion

    resolve_started = time.monotonic() if timing is not None else 0.0
    selected_model = request.get("model")
    if selected_model is not None and not isinstance(selected_model, str):
        raise VoiceConfigurationError("无效的语音模型设置。")
    model, provider, options = (
        await asyncio.to_thread(resolve_voice_model, selected_model)
        if selected_model else resolve_voice_model()
    )
    settings_started = time.monotonic() if timing is not None else 0.0
    if timing is not None:
        timing.fields["model_resolve_ms"] = _ms(resolve_started, settings_started)
    if req_type == "status":
        emit({"type": "done", "model": model, "provider": provider})
        return
    if req_type != "completion" or not isinstance(request.get("messages"), list):
        raise ValueError("Invalid voice provider request")
    config = ModelRunConfig.for_provider(model, provider)
    config.model_name = model
    config.enable_thinking = bool(request.get("thinking"))
    if config.enable_thinking:
        effort = get_conf_section("llm_config").get("reasoning_effort") or request.get("effort", "low")
        config.set_reasoning_effort(effort)
    else:
        config.thinking_tokens = None
        config.reasoning_effort = None
    settings = ModelSettingsConverter.convert_model_settings(config)
    settings = settings.resolve({"max_tokens": int(request.get("max_tokens", 768)), "timeout": 120})
    model_started_at = time.monotonic() if timing is not None else 0.0
    if timing is not None:
        timing.model_started_at = model_started_at
        timing.fields["model_start_ms"] = _ms(timing.started_at, model_started_at)
        timing.fields["model_settings_ms"] = _ms(settings_started, model_started_at)
    completion = stream_one_shot_completion(
        "", messages=request["messages"], model=model, provider=provider,
        model_settings=settings, agent_name="siada-voice", **options,
    )
    # Close inside the request task so the provider can reset its ContextVars.
    async with aclosing(completion):
        async for event in completion:
            if timing is not None and "model_first_event_ms" not in timing.fields:
                timing.fields["model_first_event_ms"] = _ms(model_started_at, time.monotonic())
            if event.type == "response.output_text.delta" and event.delta:
                if timing is not None and "model_first_text_ms" not in timing.fields:
                    timing.fields["model_first_text_ms"] = _ms(model_started_at, time.monotonic())
                emit({"type": "delta", "text": event.delta})
            elif event.type in {"response.failed", "response.incomplete", "error", "response.error"}:
                raise RuntimeError("Siada provider 未完整返回模型结果。")
            elif event.type == "response.completed":
                usage = event.response.usage
                break
        else:
            raise RuntimeError("Siada provider stream ended without completion")
    emit(_with_timing({"type": "done", "model": model, "provider": provider, "usage": {
        "prompt_tokens": usage.input_tokens, "completion_tokens": usage.output_tokens,
        "total_tokens": usage.total_tokens,
    } if usage else {}}, timing))


class _StandbySession:
    """A pre-opened, ready-to-stream ASR session waiting for the next utterance."""

    def __init__(
        self,
        *,
        cm: Any,
        session: Any,
        provider_name: str,
        sample_rate: int,
        language: str | None,
        opened_at: float,
        prewarm_open_ms: float | None = None,
        li_timing: LiASRTiming | None = None,
    ) -> None:
        self.cm = cm
        self.session = session
        self.provider_name = provider_name
        self.sample_rate = sample_rate
        self.language = language
        self.opened_at = opened_at
        self.prewarm_open_ms = prewarm_open_ms
        self.li_timing = li_timing

    def is_healthy(self, *, sample_rate: int, language: str | None) -> bool:
        if self.sample_rate != sample_rate or self.language != language:
            return False
        if (time.monotonic() - self.opened_at) >= _STANDBY_MAX_AGE_S:
            return False
        upstream = getattr(self.session, "_upstream", None)
        if upstream is not None:
            if getattr(upstream, "closed", False) is True:
                return False
            state = getattr(upstream, "state", None)
            if state is not None and getattr(state, "name", None) in {"CLOSING", "CLOSED"}:
                return False
        return True

    async def close(self) -> None:
        try:
            await self.cm.__aexit__(None, None, None)
        except Exception:
            pass


class _StreamingASRManager:
    """Full-duplex per-utterance streaming ASR backed by a 1-slot hot-standby pool.

    One pre-warmed WebSocket session sits ready in the background so each spoken
    utterance starts with zero handshake latency while still closing cleanly on
    ``FILE_END`` (avoiding upstream text accumulation drift and idle disconnects).
    """

    def __init__(self, emit: Callable[[dict[str, Any]], None]) -> None:
        self._emit = emit
        self._stream_id: int | None = None
        self._queue: asyncio.Queue[bytes | None] | None = None
        self._task: asyncio.Task[None] | None = None
        self._timing: _RequestTiming | None = None
        self._standby: _StandbySession | None = None
        self._prewarm_task: asyncio.Task[None] | None = None
        self._last_sample_rate: int = 16000
        self._last_language: str | None = None

    async def _open_fresh(
        self,
        *,
        sample_rate: int,
        language: str | None,
        prewarm: bool = False,
        timing: _RequestTiming | None = None,
    ) -> _StandbySession:
        open_started = time.monotonic() if prewarm else 0.0
        from siada.provider.asr import ASRSessionConfig

        provider_name, asr_provider = resolve_voice_asr()
        config = ASRSessionConfig(
            audio_format="pcm",
            sample_rate=sample_rate,
            language=language or None,
        )
        cm, li_timing = _open_asr_session(
            asr_provider, config, collect_timing=prewarm or timing is not None,
        )
        if timing is not None:
            timing.li = li_timing
        session = await cm.__aenter__()
        opened_at = time.monotonic()
        return _StandbySession(
            cm=cm,
            session=session,
            provider_name=provider_name,
            sample_rate=sample_rate,
            language=language,
            opened_at=opened_at,
            prewarm_open_ms=_ms(open_started, opened_at) if prewarm else None,
            li_timing=li_timing,
        )

    async def _discard_standby(self) -> None:
        task, self._prewarm_task = self._prewarm_task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        standby, self._standby = self._standby, None
        if standby is not None:
            await standby.close()

    def schedule_prewarm(self, *, sample_rate: int = 16000, language: str | None = None) -> None:
        self._last_sample_rate = sample_rate
        self._last_language = language
        if self._standby is not None and self._standby.is_healthy(
            sample_rate=sample_rate, language=language
        ):
            return
        if self._prewarm_task is not None and not self._prewarm_task.done():
            return

        async def _warm() -> None:
            stale, self._standby = self._standby, None
            if stale is not None:
                await stale.close()
            try:
                fresh = await asyncio.wait_for(
                    self._open_fresh(sample_rate=sample_rate, language=language, prewarm=True),
                    timeout=15.0,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                return
            if self._standby is None:
                self._standby = fresh
            else:
                await fresh.close()

        self._prewarm_task = asyncio.create_task(_warm())

    async def _acquire_session(
        self,
        *,
        sample_rate: int,
        language: str | None,
        timing: _RequestTiming | None = None,
    ) -> _StandbySession:
        standby = self._standby
        if standby is not None:
            self._standby = None
            if standby.is_healthy(sample_rate=sample_rate, language=language):
                if timing is not None:
                    timing.fields["session_source"] = "warm"
                return standby
            await standby.close()

        prewarm_task = self._prewarm_task
        if prewarm_task is not None and not prewarm_task.done():
            try:
                await prewarm_task
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            standby = self._standby
            if standby is not None:
                self._standby = None
                if standby.is_healthy(sample_rate=sample_rate, language=language):
                    if timing is not None:
                        timing.fields["session_source"] = "wait"
                    return standby
                await standby.close()

        fresh = await self._open_fresh(sample_rate=sample_rate, language=language, timing=timing)
        if timing is not None:
            timing.fields["session_source"] = "fresh"
        return fresh

    async def cancel(self, stream_id: int | None = None, *, close_standby: bool = False) -> None:
        if stream_id is None or self._stream_id == stream_id:
            task, self._task = self._task, None
            self._queue = None
            self._timing = None
            self._stream_id = None
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if close_standby:
            await self._discard_standby()

    async def start(
        self,
        stream_id: int,
        *,
        sample_rate: int = 16000,
        language: str | None = None,
        timing: _RequestTiming | None = None,
    ) -> None:
        await self.cancel()
        self._last_sample_rate = sample_rate
        self._last_language = language
        queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._stream_id = stream_id
        self._queue = queue
        self._timing = timing
        self._task = asyncio.create_task(
            self._run(stream_id, queue, sample_rate=sample_rate, language=language, timing=timing)
        )

    def feed(self, stream_id: int, audio_b64: str) -> None:
        if self._stream_id != stream_id or self._queue is None:
            return
        pcm_bytes = base64.b64decode(audio_b64, validate=True)
        if pcm_bytes:
            self._queue.put_nowait(pcm_bytes)

    def finish(self, stream_id: int) -> None:
        if self._stream_id != stream_id or self._queue is None:
            return
        if self._timing is not None and self._timing.asr_end_at is None:
            self._timing.asr_end_at = time.monotonic()
        self._queue.put_nowait(None)
        # Immediately warm up the next standby connection in the background.
        self.schedule_prewarm(sample_rate=self._last_sample_rate, language=self._last_language)

    async def _run(
        self,
        stream_id: int,
        queue: asyncio.Queue[bytes | None],
        *,
        sample_rate: int,
        language: str | None,
        timing: _RequestTiming | None = None,
    ) -> None:
        latest_text = ""
        final_text = ""
        held: _StandbySession | None = None
        try:
            acquire_started = time.monotonic() if timing is not None else 0.0
            held = await self._acquire_session(sample_rate=sample_rate, language=language, timing=timing)
            if timing is not None:
                timing.fields["session_acquire_ms"] = _ms(acquire_started, time.monotonic())
                timing.li = held.li_timing
                if held.prewarm_open_ms is not None:
                    timing.fields["prewarm_open_ms"] = held.prewarm_open_ms
            session = held.session
            provider_name = held.provider_name

            async def _send() -> None:
                while True:
                    chunk = await queue.get()
                    if chunk is None:
                        await session.finish()
                        if timing is not None:
                            timing.finish_sent_at = time.monotonic()
                        return
                    for offset in range(0, len(chunk), _ASR_CHUNK_BYTES):
                        await session.send_audio(chunk[offset : offset + _ASR_CHUNK_BYTES])

            send_task = asyncio.create_task(_send())
            try:
                async for event in session.events():
                    text = (event.text or "").strip()
                    if timing is not None:
                        timing.observe_asr_event(text, event.is_final)
                    if text and text != latest_text:
                        latest_text = text
                        self._emit({
                            "type": "asr_partial",
                            "stream_id": stream_id,
                            "text": text,
                            "is_final": bool(event.is_final),
                        })
                    if text and event.is_final:
                        final_text = text
                if timing is not None:
                    timing.upstream_end_at = time.monotonic()
                await send_task
            finally:
                if not send_task.done():
                    send_task.cancel()
                    await asyncio.gather(send_task, return_exceptions=True)

            if self._stream_id == stream_id:
                self._emit(_with_timing({
                    "type": "asr_done",
                    "stream_id": stream_id,
                    "text": final_text or latest_text,
                    "provider": provider_name,
                }, timing))
        except asyncio.CancelledError:
            raise
        except VoiceConfigurationError as exc:
            if self._stream_id == stream_id:
                self._emit(_with_timing(
                    {"type": "asr_error", "stream_id": stream_id, "message": str(exc)}, timing,
                ))
        except Exception as exc:
            if self._stream_id == stream_id:
                status = getattr(exc, "status_code", None)
                kind = f"HTTP {status}" if isinstance(status, int) else type(exc).__name__
                self._emit(_with_timing({
                    "type": "asr_error",
                    "stream_id": stream_id,
                    "message": f"Siada 语音识别请求失败 ({kind})",
                }, timing))
        finally:
            if held is not None:
                await held.close()
            if self._stream_id == stream_id:
                self._stream_id = None
                self._queue = None
                self._timing = None
                self._task = None
                self.schedule_prewarm(sample_rate=sample_rate, language=language)


async def serve(emit: Callable[[dict[str, Any]], None]) -> None:
    from siada.provider.provider_factory import provider_runtime

    asr_manager = _StreamingASRManager(emit)
    async with provider_runtime():
        emit({"type": "ready", "version": 1, "capabilities": ["model_selection"]})
        try:
            while line := await asyncio.to_thread(sys.stdin.readline):
                timing = None
                try:
                    request = json.loads(line)
                    req_type = request.get("type")
                    timing = _request_timing(req_type, request.get("trace_id"))
                    if req_type == "asr_prewarm":
                        sample_rate = int(request.get("sample_rate", 16000))
                        language = request.get("language")
                        asr_manager.schedule_prewarm(
                            sample_rate=sample_rate,
                            language=language if isinstance(language, str) and language.strip() else None,
                        )
                    elif req_type == "asr_start":
                        stream_id = int(request.get("stream_id", 0))
                        sample_rate = int(request.get("sample_rate", 16000))
                        language = request.get("language")
                        await asr_manager.start(
                            stream_id,
                            sample_rate=sample_rate,
                            language=language if isinstance(language, str) and language.strip() else None,
                            timing=timing,
                        )
                    elif req_type == "asr_chunk":
                        stream_id = int(request.get("stream_id", 0))
                        audio_b64 = request.get("audio_b64")
                        if isinstance(audio_b64, str):
                            asr_manager.feed(stream_id, audio_b64)
                    elif req_type == "asr_end":
                        asr_manager.finish(int(request.get("stream_id", 0)))
                    elif req_type == "asr_cancel":
                        raw_id = request.get("stream_id")
                        await asr_manager.cancel(
                            int(raw_id) if raw_id is not None else None,
                            close_standby=bool(request.get("close_standby", False)),
                        )
                    else:
                        await handle_request(request, emit, timing=timing)
                except VoiceConfigurationError as exc:
                    emit(_with_timing({"type": "error", "message": str(exc)}, timing))
                except Exception as exc:
                    # Do not forward provider response bodies, credentials or image data.
                    status = getattr(exc, "status_code", None)
                    kind = f"HTTP {status}" if isinstance(status, int) else type(exc).__name__
                    emit(_with_timing(
                        {"type": "error", "message": f"Siada provider 请求失败 ({kind})"}, timing,
                    ))
        finally:
            await asr_manager.cancel(close_standby=True)


def main() -> int:
    protocol = sys.stdout

    def emit(payload: dict[str, Any]) -> None:
        print(json.dumps(payload, ensure_ascii=False), file=protocol, flush=True)

    with redirect_stdout(sys.stderr):
        asyncio.run(serve(emit))
    return 0
