"""Default-provider transport for OpenAI Chat Completions-compatible APIs."""

from __future__ import annotations

import threading
from typing import Any

from agents.models.openai_chatcompletions import OpenAIChatCompletionsModel
from openai import AsyncOpenAI

from siada.foundation.constants import LLM_API_POST_TIMEOUT
from siada.provider.chat_completions import (
    ChatCompletionsClient as SharedChatCompletionsClient,
    RefreshingOpenAIClientMixin,
)
from siada.provider.lifecycle import EventLoopOwnership
from siada.provider.free_trial import is_free_trial_endpoint
from siada.provider.request_config import (
    get_default_credentials,
    has_request_credentials,
    merge_default_openai_headers,
)


_CHAT_PREFIXES = frozenset(
    {"openai", "deepseek", "moonshot", "moonshotai", "moonshotai-cn", "minimax"}
)
_NATIVE_ONLY_PREFIXES = frozenset(
    {"anthropic", "gemini", "vertex_ai", "bedrock", "azure", "cohere"}
)


def get_default_chat_wire_model(model_name: str, base_url: str | None) -> str:
    """Resolve a configured/default model name to the endpoint's model ID."""
    if is_free_trial_endpoint(base_url):
        return model_name
    converted = model_name
    if model_name.startswith("deepseek-"):
        alias = {"deepseek-v3.1": "deepseek-chat-v3.1", "deepseek-v3-0324": "deepseek-chat-v3-0324"}
        converted = "deepseek/" + alias.get(model_name, model_name)
    elif model_name.startswith("kimi-"):
        converted = "moonshot/" + model_name

    if "openrouter.ai" in (base_url or ""):
        return converted.removeprefix("openrouter/")
    if converted.startswith("openrouter/"):
        raise ValueError("An openrouter/ model requires BASE_URL to point to OpenRouter.")
    if converted.startswith("openai/responses/") or converted.startswith("responses/"):
        raise ValueError(
            f"Model {model_name!r} is configured for the Responses protocol and "
            "cannot be sent through the Chat Completions transport."
        )

    prefix, separator, model_id = converted.partition("/")
    if separator and prefix in _NATIVE_ONLY_PREFIXES:
        raise ValueError(
            f"Model {model_name!r} uses the {prefix!r} native protocol, which is "
            "not supported by the default Chat Completions transport. Configure "
            "an OpenAI-compatible Chat Completions endpoint/model instead."
        )
    if separator and prefix in _CHAT_PREFIXES:
        if prefix != "openai" and not base_url:
            raise ValueError(
                f"BASE_URL is required for the {prefix!r} model route. Configure an "
                "endpoint that supports OpenAI Chat Completions for this model."
            )
        return model_id
    if separator:
        raise ValueError(
            f"Unsupported model namespace {prefix!r} for {model_name!r}. Configure a Chat-compatible model ID."
        )
    return converted


class ChatCompletionsClient(SharedChatCompletionsClient):
    """Apply default-provider request headers, including on SDK-created copies."""

    async def post(self, path: str, *, body: object | None = None, **kwargs: Any) -> Any:
        if path == "/chat/completions":
            options = kwargs.get("options") or {}
            headers = merge_default_openai_headers(self, options.get("headers"))
            if headers is not None:
                kwargs["options"] = {**options, "headers": headers}
        return await super().post(path, body=body, **kwargs)


class AnonymousTrialOpenAI(ChatCompletionsClient):
    """Authentication-free SDK client, created only for the exact trial endpoint."""

    def _validate_headers(self, headers, custom_headers) -> None:
        return


class DefaultOpenAIChatCompletionsModel(
    RefreshingOpenAIClientMixin,
    OpenAIChatCompletionsModel,
):
    """Official Agents SDK Chat Completions model with a provider-owned client."""

    def __init__(
        self,
        model: str,
        client_factory: DefaultChatClientFactory,
        should_replay_reasoning_content: Any,
    ) -> None:
        self._client_factory = client_factory
        super().__init__(
            model=model,
            openai_client=client_factory.get_client(),
            should_replay_reasoning_content=should_replay_reasoning_content,
        )

    @property
    def base_url(self) -> str | None:
        return str(self._client.base_url) if self._client.base_url is not None else None

    @property
    def api_key(self) -> str | None:
        return getattr(self._client, "api_key", None)


class DefaultChatClientFactory:
    """Reuse default-provider clients by endpoint and credentials."""

    def __init__(self, base_url: str | None = None, api_key: str | None = None) -> None:
        # Explicit configuration is immutable for the lifetime of this factory.
        self._pinned_base_url = base_url
        self._pinned_api_key = api_key
        self._client: AsyncOpenAI | None = None
        self._client_key: tuple[str | None, str | None] | None = None
        self._retired_clients: list[AsyncOpenAI] = []
        self._request_clients: dict[tuple[str | None, str | None], AsyncOpenAI] = {}
        self._lock = threading.Lock()
        self._loop_ownership = EventLoopOwnership()
        self._closed = False

    @staticmethod
    def _new_client(*, api_key: str, base_url: str | None) -> AsyncOpenAI:
        anonymous = is_free_trial_endpoint(base_url) and not api_key
        client_type = AnonymousTrialOpenAI if anonymous else ChatCompletionsClient
        return client_type(
            api_key=api_key,
            base_url=base_url,
            timeout=LLM_API_POST_TIMEOUT,
            max_retries=0,
            **({"_enforce_credentials": False, "admin_api_key": ""} if anonymous else {}),
        )

    def get_client(self) -> AsyncOpenAI:
        if self._pinned_api_key is not None:
            base_url, api_key = self._pinned_base_url, self._pinned_api_key
        else:
            base_url, api_key = get_default_credentials()
        if not api_key and not is_free_trial_endpoint(base_url):
            raise ValueError(
                "API_KEY is required for the default OpenAI Chat Completions "
                "provider. Set API_KEY and optionally BASE_URL to an "
                "OpenAI-compatible Chat Completions endpoint."
            )

        key = (base_url, api_key)
        with self._lock:
            if self._closed:
                raise RuntimeError("DefaultChatClientFactory is closed")
            self._loop_ownership.check()
            if self._pinned_api_key is None and has_request_credentials():
                client = self._request_clients.get(key)
                if client is None:
                    client = self._new_client(api_key=api_key, base_url=base_url)
                    self._request_clients[key] = client
                return client
            if self._client is None or self._client_key != key:
                if self._client is not None:
                    self._retired_clients.append(self._client)
                self._client = self._new_client(api_key=api_key, base_url=base_url)
                self._client_key = key
            return self._client

    async def aclose(self) -> None:
        """Close owned clients; cancellation retains unfinished cleanup for retry."""
        with self._lock:
            if self._closed and self._client is None and not self._retired_clients and not self._request_clients:
                return
            self._loop_ownership.check()
            self._closed = True
            clients = [*self._retired_clients, *self._request_clients.values()]
            self._retired_clients.clear()
            self._request_clients.clear()
            if self._client is not None:
                clients.append(self._client)
                self._client = None
                self._client_key = None
        errors: list[Exception] = []
        for index, client in enumerate(clients):
            try:
                await client.close()
            except Exception as exc:
                errors.append(exc)
            except BaseException:
                with self._lock:
                    self._retired_clients.extend(clients[index:])
                raise
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup("Failed to close one or more default Chat clients", errors)