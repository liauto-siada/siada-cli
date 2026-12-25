"""Local WebSocket proxy for real-time streaming speech transcription."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from collections.abc import AsyncIterator, Callable
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse

from siada.provider.asr import (
    ASRSessionConfig,
    ASRUnavailableError,
    RealtimeASRProvider,
    get_asr_provider,
    resolve_asr_provider_name,
)

MAX_POLISH_TEXT_CHARS = 40_000
MIN_POLISH_MAX_TOKENS = 2048
MAX_POLISH_MAX_TOKENS = 12288
BASE_POLISH_TIMEOUT_SECONDS = 25.0
MAX_POLISH_TIMEOUT_SECONDS = 150.0
POLISH_SYSTEM_PROMPT = (
    "You are a real-time speech transcription polisher. Your output will be typed directly onto the user's screen at the active cursor. Lightly clean up the user's raw dictated transcript:\n"
    "1. Remove filler words, hesitations, and obvious false starts or repetitions.\n"
    "2. Fix punctuation, sentence boundaries, and clear homophone or speech-recognition typos.\n"
    "3. Strictly preserve the original language, meaning, tone, technical terms, English words, and numbers. "
    "Do not expand, summarize, or answer questions in the transcript.\n"
    "4. Because your output is inserted directly on screen, output only the final polished plain text with no explanations, quotes, markdown, or prefixes."
)
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
logger = logging.getLogger(__name__)


def is_allowed_ws_origin(origin: str | None, port: int) -> bool:
    """Allow local web UI origins, the isolated Electron scheme, or absent Origin."""
    if not origin:
        return True
    if origin == "siada-pixel://demo":
        return True
    parsed = urlparse(origin)
    return parsed.scheme == "http" and parsed.hostname in _LOOPBACK_HOSTS and parsed.port == port


def _build_session_config(query_params: dict[str, str]) -> ASRSessionConfig:
    """Parse protocol-neutral ASR session options while forwarding provider-specific query params."""
    audio_format = (query_params.get("format") or "pcm").strip() or "pcm"
    language = (query_params.get("language") or "").strip() or None
    request_id = (
        query_params.get("request_id")
        or query_params.get("BCS-APIHub-RequestId")
        or ""
    ).strip() or None
    sample_rate = 16000
    raw_rate = query_params.get("sample_rate")
    if raw_rate and raw_rate.isdigit():
        sample_rate = max(8000, min(48000, int(raw_rate)))
    return ASRSessionConfig(
        audio_format=audio_format,
        sample_rate=sample_rate,
        language=language,
        request_id=request_id,
        extra_params=dict(query_params),
    )


def _is_finish_control_frame(text_frame: str) -> bool:
    """Recognize client end-of-audio control frames across protocol variants."""
    stripped = text_frame.strip()
    if stripped in {"FILE_END", "END"}:
        return True
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
        except ValueError:
            return False
        if isinstance(payload, dict) and payload.get("type") in {"end", "finish", "file_end"}:
            return True
    return False


def resolve_polish_model_and_provider(
    requested_model: str | None = None,
    env: dict[str, str] | None = None,
    user_llm_config: dict[str, Any] | None = None,
) -> tuple[str, str | None]:
    """Resolve model and provider from the user's active llm_config, with optional overrides."""
    source_env = os.environ if env is None else env
    if user_llm_config is None:
        from siada.config.conf_store import get_conf_section

        user_llm_config = get_conf_section("llm_config")

    env_model = (source_env.get("SIADA_DICTATION_POLISH_MODEL") or "").strip()
    explicit_model = requested_model.strip() if isinstance(requested_model, str) and requested_model.strip() else ""
    configured_model = (
        user_llm_config.get("model").strip()
        if isinstance(user_llm_config.get("model"), str) and user_llm_config.get("model").strip()
        else ""
    )
    model_name = explicit_model or env_model or configured_model
    raw_provider = user_llm_config.get("provider")
    provider_name = raw_provider.strip() if isinstance(raw_provider, str) else None
    if not model_name or not provider_name:
        from siada.models.model_run_config import ModelRunConfig

        defaults = ModelRunConfig.get_default_config()
        model_name = model_name or defaults.model_name
        provider_name = provider_name or defaults.provider
    return model_name, provider_name


def compute_polish_limits(input_chars: int) -> tuple[int, float]:
    """Scale output token budget and request timeout with transcript length."""
    chars = max(0, int(input_chars))
    estimated_tokens = math.ceil(chars * 1.5) + 512
    max_tokens = max(MIN_POLISH_MAX_TOKENS, min(MAX_POLISH_MAX_TOKENS, estimated_tokens))
    timeout_s = min(
        MAX_POLISH_TIMEOUT_SECONDS,
        BASE_POLISH_TIMEOUT_SECONDS + math.ceil(chars / 500) * 10.0,
    )
    return max_tokens, timeout_s


def build_polish_model_settings(
    model_name: str,
    provider_name: str | None = None,
    *,
    input_chars: int = 0,
    allow_disable_reasoning: bool | None = None,
) -> Any:
    """Build protocol-compatible ModelSettings for dictation polishing.

    Disables reasoning when the model's config explicitly sets
    ``allow_disable_reasoning=True``; otherwise uses ``reasoning_effort="low"``
    so models that reject disabled reasoning continue to work.
    """
    from agents import ModelSettings

    from siada.models.model_base_config import get_model_config
    from siada.models.model_run_config import ModelRunConfig
    from siada.models.model_setting_converter import ModelSettingsConverter

    if allow_disable_reasoning is None:
        model_cfg = get_model_config(model_name)
        can_disable = bool(model_cfg and model_cfg.allow_disable_reasoning)
    else:
        can_disable = bool(allow_disable_reasoning)

    max_tokens, timeout_s = compute_polish_limits(input_chars)
    run_config = ModelRunConfig(model_name)
    run_config.model_name = model_name
    run_config.provider = provider_name or ""
    run_config.max_tokens = max_tokens
    if can_disable:
        run_config.enable_thinking = False
        run_config.reasoning_effort = None
    else:
        run_config.enable_thinking = None
        run_config.reasoning_effort = "low"
    converted = ModelSettingsConverter.convert_model_settings(run_config)
    return ModelSettings(
        max_tokens=max_tokens,
        timeout=timeout_s,
        reasoning=converted.reasoning,
        extra_body=converted.extra_body,
        extra_args=converted.extra_args,
    )


async def _default_polish_stream(
    text: str,
    model_name: str,
    provider_name: str | None = None,
) -> AsyncIterator[str]:
    """Stream polished transcript deltas via the user's selected provider with low reasoning."""
    from agents import ModelTracing

    from siada.provider.provider_factory import get_provider, resolve_provider_by_model
    from siada.services.input_processor import process_input
    from siada.services.model_wrapper import ModelProviderWrapper

    resolved_provider = resolve_provider_by_model(model_name, provider_name)
    base_provider = get_provider(resolved_provider)
    wrapped_provider = ModelProviderWrapper(
        base_provider=base_provider,
        input_processor=process_input,
    )
    selected_model = wrapped_provider.get_model(model_name)
    settings = build_polish_model_settings(
        model_name,
        resolved_provider,
        input_chars=len(text),
    )
    logger.info(
        "[dictation-polish] calling LLM stream: model=%s provider=%s input_chars=%d max_tokens=%s timeout_s=%s reasoning=%s extra_body=%s extra_args=%s",
        model_name,
        resolved_provider,
        len(text),
        settings.max_tokens,
        settings.timeout,
        settings.reasoning,
        settings.extra_body,
        settings.extra_args,
    )
    stream = selected_model.stream_response(
        system_instructions=POLISH_SYSTEM_PROMPT,
        input=text,
        model_settings=settings,
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    )
    try:
        async for event in stream:
            if event.type == "response.output_text.delta" and getattr(event, "delta", None):
                yield str(event.delta)
    finally:
        close = getattr(stream, "aclose", None)
        if close is not None:
            await close()


def configure_transcribe_routes(
    app: FastAPI,
    port: int,
    *,
    asr_provider_factory: Callable[[str | None], RealtimeASRProvider] = get_asr_provider,
    env_provider: Callable[[], dict[str, str]] | None = None,
    polish_streamer: Callable[[str, str, str | None], AsyncIterator[str]] = _default_polish_stream,
    user_llm_config_provider: Callable[[], dict[str, Any]] | None = None,
) -> None:
    """Mount /api/transcribe WebSocket proxy and /api/transcribe/polish SSE route."""

    def resolve_asr() -> RealtimeASRProvider:
        user_cfg = user_llm_config_provider() if user_llm_config_provider is not None else None
        return asr_provider_factory(resolve_asr_provider_name(user_llm_config=user_cfg))

    @app.get("/api/transcribe/availability")
    def transcribe_availability() -> dict[str, bool]:
        env = env_provider() if env_provider is not None else dict(os.environ)
        return {"available": resolve_asr().is_available(env)}

    @app.post("/api/transcribe/polish")
    async def polish_transcript(request: Request) -> Any:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "JSON body must be an object"}, status_code=400)
        raw_text = body.get("text")
        if not isinstance(raw_text, str) or not raw_text.strip():
            return JSONResponse({"error": "text is required"}, status_code=400)
        if len(raw_text) > MAX_POLISH_TEXT_CHARS:
            return JSONResponse({"error": "text exceeds maximum length"}, status_code=400)

        env = env_provider() if env_provider is not None else dict(os.environ)
        user_cfg = user_llm_config_provider() if user_llm_config_provider is not None else None
        requested_model = body.get("model") if isinstance(body.get("model"), str) else None
        model_name, provider_name = resolve_polish_model_and_provider(
            requested_model=requested_model,
            env=env,
            user_llm_config=user_cfg,
        )

        async def event_stream() -> AsyncIterator[str]:
            chunks: list[str] = []
            started = time.monotonic()
            first_delta_ms: int | None = None
            logger.info(
                "[dictation-polish] request received: model=%s provider=%s input_chars=%d",
                model_name,
                provider_name,
                len(raw_text.strip()),
            )
            try:
                async for delta in polish_streamer(raw_text.strip(), model_name, provider_name):
                    if not delta:
                        continue
                    if first_delta_ms is None:
                        first_delta_ms = int((time.monotonic() - started) * 1000)
                        logger.info(
                            "[dictation-polish] first delta: model=%s ttft_ms=%d",
                            model_name,
                            first_delta_ms,
                        )
                    chunks.append(delta)
                    yield f"data: {json.dumps({'type': 'delta', 'delta': delta}, ensure_ascii=False)}\n\n"
                final_text = "".join(chunks)
                logger.info(
                    "[dictation-polish] completed: model=%s chunks=%d output_chars=%d total_ms=%d",
                    model_name,
                    len(chunks),
                    len(final_text),
                    int((time.monotonic() - started) * 1000),
                )
                yield f"data: {json.dumps({'type': 'done', 'text': final_text}, ensure_ascii=False)}\n\n"
            except Exception as exc:
                logger.warning(
                    "[dictation-polish] failed: model=%s provider=%s elapsed_ms=%d error=%s: %s",
                    model_name,
                    provider_name,
                    int((time.monotonic() - started) * 1000),
                    type(exc).__name__,
                    exc,
                )
                yield f"data: {json.dumps({'type': 'error', 'message': str(exc)}, ensure_ascii=False)}\n\n"

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.websocket("/api/transcribe")
    async def transcribe_stream(websocket: WebSocket) -> None:
        origin = websocket.headers.get("origin")
        if not is_allowed_ws_origin(origin, port):
            await websocket.close(code=1008, reason="Forbidden origin")
            return

        await websocket.accept()
        env = env_provider() if env_provider is not None else dict(os.environ)
        query_params = dict(websocket.query_params)
        query_params.pop("provider", None)
        asr_provider = resolve_asr()
        session_config = _build_session_config(query_params)

        try:
            async with asr_provider.open_session(session_config, env=env) as asr_session:
                async def client_to_upstream() -> None:
                    while True:
                        message = await websocket.receive()
                        msg_type = message.get("type")
                        if msg_type == "websocket.disconnect":
                            break
                        if message.get("bytes") is not None:
                            await asr_session.send_audio(message["bytes"])
                        elif message.get("text") is not None:
                            if _is_finish_control_frame(message["text"]):
                                await asr_session.finish()

                async def upstream_to_client() -> None:
                    async for event in asr_session.events():
                        await websocket.send_text(
                            json.dumps(event.to_wire_payload(), ensure_ascii=False)
                        )

                c2u = asyncio.create_task(client_to_upstream())
                u2c = asyncio.create_task(upstream_to_client())
                done, pending = await asyncio.wait(
                    {c2u, u2c},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    exc = task.exception()
                    if exc is not None and not isinstance(exc, WebSocketDisconnect):
                        raise exc
        except WebSocketDisconnect:
            return
        except ASRUnavailableError as exc:
            try:
                await websocket.send_text(
                    json.dumps(
                        {
                            "success": False,
                            "code": "asr_unavailable",
                            "msg": str(exc),
                        },
                        ensure_ascii=False,
                    )
                )
                await websocket.close(code=1000)
            except Exception:
                pass
            return
        except Exception as exc:
            logger.warning("Transcribe upstream session failed (provider=%s): %s", asr_provider.provider_name, exc)
            try:
                await websocket.send_text(
                    json.dumps(
                        {"success": False, "msg": "语音识别上游连接失败或中断。"},
                        ensure_ascii=False,
                    )
                )
                await websocket.close(code=1011)
            except Exception:
                pass
            return

        try:
            await websocket.close(code=1000)
        except Exception:
            pass
