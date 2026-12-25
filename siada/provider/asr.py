"""Provider-neutral real-time speech transcription abstractions."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Any


class ASRUnavailableError(RuntimeError):
    """Raised when the active provider has no available real-time ASR backend."""


@dataclass(frozen=True)
class ASRSessionConfig:
    """Protocol-neutral configuration for a real-time transcription session."""

    audio_format: str = "pcm"
    sample_rate: int = 16000
    language: str | None = None
    request_id: str | None = None
    extra_params: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ASRTranscriptEvent:
    """Normalized incremental or final transcript event emitted by an ASR session."""

    text: str
    utterances: list[dict[str, Any]] = field(default_factory=list)
    duration_ms: int = 0
    is_final: bool = False
    raw: dict[str, Any] | None = None

    def to_wire_payload(self) -> dict[str, Any]:
        """Serialize to the unified /api/transcribe WebSocket JSON message format."""
        return {
            "success": True,
            "result": {
                "text": self.text,
                "utterances": self.utterances,
            },
            "audio_info": {
                "duration": self.duration_ms,
            },
            "is_final": self.is_final,
        }


class RealtimeASRSession(ABC):
    """Active bidirectional real-time transcription session."""

    @abstractmethod
    async def send_audio(self, pcm_bytes: bytes) -> None:
        """Send a chunk of raw audio bytes to the upstream ASR backend."""

    @abstractmethod
    async def finish(self) -> None:
        """Signal end-of-audio so the upstream backend can flush final results."""

    @abstractmethod
    def events(self) -> AsyncIterator[ASRTranscriptEvent]:
        """Yield normalized transcript events until the session ends."""

    @abstractmethod
    async def close(self) -> None:
        """Release underlying network or process resources."""


class RealtimeASRProvider(ABC):
    """Factory/adapter for provider-specific real-time ASR backends."""

    provider_name: str = "default"

    @abstractmethod
    def is_available(self, env: Mapping[str, str] | None = None) -> bool:
        """Return whether real-time ASR is implemented and configured."""

    @abstractmethod
    def open_session(
        self,
        config: ASRSessionConfig,
        *,
        env: Mapping[str, str] | None = None,
    ) -> AbstractAsyncContextManager[RealtimeASRSession]:
        """Open a real-time transcription session as an async context manager."""


def resolve_asr_provider_name(
    *,
    user_llm_config: Mapping[str, Any] | None = None,
) -> str:
    """Use the main model's configured or packaged provider for dictation."""
    from siada.provider.provider_factory import _normalize_provider_key

    if user_llm_config is None:
        from siada.config.conf_store import get_conf_section

        user_llm_config = get_conf_section("llm_config")

    raw_provider = user_llm_config.get("provider")
    chosen = raw_provider.strip() if isinstance(raw_provider, str) else None
    if not chosen:
        from siada.models.model_run_config import ModelRunConfig

        chosen = ModelRunConfig.get_default_config().provider
    return _normalize_provider_key(chosen) or "default"


def get_asr_provider(provider_name: str | None = None) -> RealtimeASRProvider:
    """Return the RealtimeASRProvider implementation for the given provider name."""
    from siada.provider.default.asr import DefaultRealtimeASRProvider
    from siada.provider.provider_factory import _normalize_provider_key

    key = _normalize_provider_key((provider_name or "").strip() or None) or "default"
    if key == "li":
        try:
            from siada.provider.li.asr import LiRealtimeASRProvider
        except ImportError:
            return DefaultRealtimeASRProvider(provider_name="li")
        return LiRealtimeASRProvider()
    if key == "default":
        return DefaultRealtimeASRProvider()
    return DefaultRealtimeASRProvider(provider_name=key)
