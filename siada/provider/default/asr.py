"""Default (public) real-time ASR provider placeholder."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import asynccontextmanager

from siada.provider.asr import (
    ASRSessionConfig,
    ASRUnavailableError,
    RealtimeASRProvider,
    RealtimeASRSession,
)


class DefaultRealtimeASRProvider(RealtimeASRProvider):
    """Fallback real-time ASR provider that reports unavailability until implemented."""

    def __init__(self, provider_name: str = "default") -> None:
        self.provider_name = provider_name

    def is_available(self, env: Mapping[str, str] | None = None) -> bool:
        return False

    @asynccontextmanager
    async def open_session(
        self,
        config: ASRSessionConfig,
        *,
        env: Mapping[str, str] | None = None,
    ):
        del config, env
        raise ASRUnavailableError(
            f"Realtime transcription is not available for provider '{self.provider_name}'."
        )
        yield  # pragma: no cover - unreachable, keeps asynccontextmanager typing valid
