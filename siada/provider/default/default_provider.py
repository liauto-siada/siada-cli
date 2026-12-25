from __future__ import annotations
import os
from contextlib import AbstractContextManager

from agents import Model, ModelProvider

from siada.provider.default.chat_completions import (
    DefaultChatClientFactory,
    DefaultOpenAIChatCompletionsModel,
    get_default_chat_wire_model,
)
from siada.provider.reasoning_replay import should_replay_reasoning_content
from siada.provider.request_config import (
    default_credentials_scope,
    get_default_credentials,
)
from siada.provider.token_counting import TokenCountingInfo

class DefaultProvider(ModelProvider):
    """Provider for OpenAI Chat Completions and retained Claude/Gemini routes.

    OpenAI Chat-compatible endpoints use ``BASE_URL`` and ``API_KEY``. Claude
    uses the official Anthropic SDK and Gemini uses the Google Gen AI SDK.
    """

    def __init__(self):
        # NOTE:
        # Provider instances are created eagerly by provider_factory at import time.
        # API key login, however, may update BASE_URL/API_KEY later at runtime.
        # So we must not cache credentials only once in __init__.
        self.base_url = None
        self.api_key = None
        self._chat_client_factory = DefaultChatClientFactory()
        from siada.provider.default.responses_transport import (
            DefaultResponsesTransport,
        )

        self._responses_transport = DefaultResponsesTransport()
        self._gemini_transport = None
        self._gemini_closed = False
        self._pinned_chat_client_factories = {}
        self._pinned_gemini_transports = {}
        self._closed = False

    def _refresh_credentials(self):
        """Refresh credentials from environment for runtime login / reconfigure flows."""
        self.base_url = os.getenv("BASE_URL", None)
        self.api_key = os.getenv("API_KEY", None)

    def request_scope(
        self, *, base_url: str | None = None, api_key: str | None = None
    ) -> AbstractContextManager[None]:
        """Use isolated endpoint credentials while retaining runtime ownership."""
        return default_credentials_scope(base_url=base_url, api_key=api_key)

    def _resolve_model_route(self, raw_model_name: str, base_url: str | None) -> tuple[str, TokenCountingInfo]:
        """Share pure routing between token estimation and model construction."""
        from siada.provider.responses import is_responses_only_model

        name = raw_model_name.removeprefix("openai/responses/").removeprefix("responses/")
        if is_responses_only_model(raw_model_name):
            return "responses", TokenCountingInfo(name, "responses", "siada_responses")
        from siada.provider.gemini.routing import is_gemini_model, wire_model_name

        if is_gemini_model(raw_model_name):
            return "gemini", TokenCountingInfo(wire_model_name(raw_model_name), "gemini", "siada_gemini", replay_domain="default:gemini_api")
        if raw_model_name.startswith("anthropic/") or ("/" not in raw_model_name and "claude" in raw_model_name.lower()):
            name = raw_model_name.removeprefix("anthropic/")
            return "anthropic", TokenCountingInfo(f"anthropic/{name}")
        return "chat", TokenCountingInfo(get_default_chat_wire_model(raw_model_name, base_url))

    def get_token_counting_info(self, model_name: str | None) -> TokenCountingInfo:
        """Describe the configured route without creating a model or HTTP client."""
        base_url, _ = get_default_credentials()
        _, info = self._resolve_model_route(model_name or os.getenv("MODEL_NAME") or "", base_url)
        return info

    def get_model(self, model_name: str | None) -> Model:
        """Get a model by name.

        Args:
            model_name: The name of the model to get. If None, uses MODEL_NAME from environment.

        Returns:
            The model.
        """
        self._refresh_credentials()
        base_url, api_key = get_default_credentials()
        return self._build_model(model_name, base_url=base_url, api_key=api_key, pinned=False)

    def get_model_with_credentials(
        self, model_name: str | None, *, base_url: str | None = None, api_key: str | None = None
    ) -> Model:
        """Pin explicit credentials without modifying process-global state."""
        active_base_url, active_api_key = get_default_credentials()
        return self._build_model(
            model_name, base_url=base_url if base_url is not None else active_base_url,
            api_key=api_key if api_key is not None else active_api_key, pinned=True,
        )

    def _build_model(self, model_name: str | None, *, base_url: str | None, api_key: str | None, pinned: bool) -> Model:
        """Keep native routing while binding persistent fast models to credentials."""
        if self._closed:
            raise RuntimeError("DefaultProvider is closed")
        # Responses-API-only models (GPT-5.x family) go through the native
        # Responses protocol layer instead of LiteLLM's responses bridge.
        raw_model_name = model_name or os.getenv("MODEL_NAME") or ""
        route, info = self._resolve_model_route(raw_model_name, base_url)
        effective_model_name = info.model_name
        from siada.provider.responses import ResponsesModel
        if route == "anthropic":
            from siada.models.model_base_config import is_claude_model
            from siada.provider.anthropic_messages import AnthropicMessagesModel

            return AnthropicMessagesModel(
                effective_model_name, base_url, api_key,
                cache_prompt_prefix=is_claude_model(effective_model_name.removeprefix("anthropic/")),
            )
        if route == "gemini":
            if self._gemini_closed:
                raise RuntimeError("Default Gemini provider resources are closed.")
            from siada.provider.gemini import GeminiModel
            from siada.provider.default.gemini_transport import DefaultGeminiTransport

            if self._gemini_transport is None:
                self._gemini_transport = DefaultGeminiTransport()
            if pinned:
                from siada.provider.default.gemini_transport import PinnedDefaultGeminiTransport

                credentials = (base_url, api_key)
                transport = self._pinned_gemini_transports.get(credentials)
                if transport is None:
                    transport = PinnedDefaultGeminiTransport(base_url, api_key)
                    self._pinned_gemini_transports[credentials] = transport
                return GeminiModel(model=effective_model_name, transport=transport)
            return GeminiModel(model=effective_model_name, transport=self._gemini_transport)
        if route == "responses":
            if pinned and (base_url, api_key) != get_default_credentials():
                raise ValueError(
                    "fast_llm_config credentials cannot be applied to a bare "
                    "Responses-API-only model. Use fast_completion() for isolated "
                    "Responses requests, or a chat-completions model."
                )
            return ResponsesModel(
                model=effective_model_name,
                transport=self._responses_transport,
            )

        client_factory = self._chat_client_factory
        if pinned:
            credentials = (base_url, api_key)
            client_factory = self._pinned_chat_client_factories.get(credentials)
            if client_factory is None:
                client_factory = DefaultChatClientFactory(base_url=base_url, api_key=api_key)
                self._pinned_chat_client_factories[credentials] = client_factory
        return DefaultOpenAIChatCompletionsModel(
            model=effective_model_name,
            client_factory=client_factory,
            should_replay_reasoning_content=should_replay_reasoning_content,
        )

    def get_asr_provider(self):
        """Return the real-time ASR adapter for the default provider."""
        from siada.provider.default.asr import DefaultRealtimeASRProvider

        return DefaultRealtimeASRProvider()

    async def aclose(self) -> None:
        """Close all model clients owned by this provider."""
        if self._gemini_transport is not None:
            self._gemini_transport._loop.check(bind=False)
        for transport in self._pinned_gemini_transports.values():
            transport._loop.check(bind=False)
        self._closed = True
        self._gemini_closed = True
        errors: list[Exception] = []
        for close in (
            self._chat_client_factory.aclose,
            self._responses_transport.aclose,
            *((self._gemini_transport.aclose,) if self._gemini_transport is not None else ()),
            *(factory.aclose for factory in self._pinned_chat_client_factories.values()),
            *(transport.aclose for transport in self._pinned_gemini_transports.values()),
        ):
            try:
                await close()
            except Exception as exc:
                errors.append(exc)
        self._pinned_chat_client_factories.clear()
        self._pinned_gemini_transports.clear()

        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup(
                "Failed to close one or more default provider resources",
                errors,
            )
