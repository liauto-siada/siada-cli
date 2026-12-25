"""Mock-HTTP coverage for independent endpoints and provider-owned clients."""

import asyncio
import json
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from openai import AsyncOpenAI

from siada.provider import one_shot, provider_factory
from siada.provider.default import chat_completions, responses_transport
from siada.provider.default.chat_completions import ChatCompletionsClient
from siada.provider.default.default_provider import DefaultProvider
from siada.provider.request_config import (
    configure_default_provider_request_config,
    default_credentials_scope,
    get_default_credentials,
    reset_default_provider_request_config,
)


class SyntheticSSEStream(httpx.AsyncByteStream):
    """Track request-body cleanup independently from HTTP-client ownership."""

    def __init__(self, events):
        self.events = events
        self.closed = False

    async def __aiter__(self):
        for event in self.events:
            await asyncio.sleep(0)
            event_name = f"event: {event['type']}\n" if "type" in event else ""
            yield f"{event_name}data: {json.dumps(event)}\n\n".encode()

    async def aclose(self):
        self.closed = True


@pytest.fixture
def runtime(monkeypatch, request):
    requests = []
    clients = []
    first_status = getattr(request, "param", 200)

    async def handler(request):
        body = json.loads(request.content)
        requests.append(request)
        await asyncio.sleep(0)
        if len(requests) == 1 and first_status != 200:
            return httpx.Response(first_status, json={"error": {"message": "try again"}})
        if request.url.path.endswith("/responses"):
            payload = {
                "id": "resp-synthetic", "object": "response", "created_at": 1,
                "status": "completed", "model": body["model"],
                "output": [{"id": "msg-synthetic", "type": "message", "role": "assistant",
                            "status": "completed", "content": [{"type": "output_text", "text": "ok", "annotations": []}]}],
                "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4,
                          "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}},
            }
        else:
            payload = {
                "id": "chatcmpl-synthetic", "object": "chat.completion", "created": 1, "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
            }
        if body.get("stream"):
            if request.url.path.endswith("/responses"):
                events = [{"type": "response.completed", "sequence_number": 1, "response": payload}]
            else:
                common = {"id": "chatcmpl-synthetic", "object": "chat.completion.chunk",
                          "created": 1, "model": body["model"]}
                events = [
                    {**common, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "o"}, "finish_reason": None}]},
                    {**common, "choices": [{"index": 0, "delta": {"content": "k"}, "finish_reason": "stop"}]},
                    {**common, "choices": [], "usage": payload["usage"]},
                ]
            stream = SyntheticSSEStream(events)
            request.extensions["synthetic_stream"] = stream
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream, request=request)
        return httpx.Response(200, json=payload, request=request)

    def make_client(client_type=AsyncOpenAI, **kwargs):
        client = client_type(
            **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        clients.append(client)
        return client

    monkeypatch.setattr(
        chat_completions, "ChatCompletionsClient", lambda **kwargs: make_client(ChatCompletionsClient, **kwargs),
    )
    monkeypatch.setattr(responses_transport, "AsyncOpenAI", make_client)
    monkeypatch.setenv("BASE_URL", "https://main.test/v1")
    monkeypatch.setenv("API_KEY", "synthetic-main-key")
    monkeypatch.setattr(provider_factory, "_discover_providers", lambda: None)
    monkeypatch.setattr(provider_factory, "provider_map", {"default": DefaultProvider()})
    return requests, clients


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_kimi_one_shot_preserves_parallel_history_on_wire(runtime, stream):
    requests, _ = runtime
    history = [{"role": "user", "content": "read two records"}]
    history.extend(
        {"type": "function_call", "call_id": call_id, "name": "lookup", "arguments": "{}"}
        for call_id in ("call-a", "call-b")
    )
    history.extend(
        {"type": "function_call_output", "call_id": call_id, "output": "found"}
        for call_id in ("call-a", "call-b")
    )
    original = deepcopy(history)
    async with provider_factory.provider_runtime():
        await one_shot.one_shot_completion(
            history, model="kimi-k3", provider="default", stream=stream,
        )

    messages = json.loads(requests[0].content)["messages"]
    assert [message["role"] for message in messages] == ["user", "assistant", "tool", "tool"]
    assert [call["id"] for call in messages[1]["tool_calls"]] == ["call-a", "call-b"]
    assert [message["tool_call_id"] for message in messages[2:]] == ["call-a", "call-b"]
    assert history == original


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["gpt-4o", "gpt-5.4"])
@pytest.mark.parametrize("stream", [False, True])
async def test_child_and_auxiliary_requests_use_main_endpoint(runtime, monkeypatch, model_name, stream):
    from types import SimpleNamespace

    from agents import Agent, Runner

    from siada.config.config_loader import LLMConfig
    from siada.models.model_run_config import ModelRunConfig
    from siada.provider import fast_llm
    from siada.services import sub_agent_run_config

    monkeypatch.setattr("siada.provider.models_dev.get_providers_for_ui", lambda: [])
    sub = LLMConfig(model=model_name, provider="default", base_url="https://child.test/v1", api_key="synthetic-child")
    monkeypatch.setattr(sub_agent_run_config, "_read_sub_agent_config", lambda: sub)
    monkeypatch.setattr(fast_llm, "_get_user_fast_llm_config", lambda: {
        "model": model_name, "provider": "li", "base_url": sub.base_url, "api_key": sub.api_key,
    })
    monkeypatch.setattr(fast_llm, "_get_user_llm_config", lambda: ("gpt-6-luna", "default"))
    parent = ModelRunConfig("gpt-6-luna")
    parent.provider = "default"
    context = SimpleNamespace(session=SimpleNamespace(siada_config=SimpleNamespace(
        llm_config=parent, tracing_disabled=True,
    )))
    requests, clients = runtime

    async def run_agent(name, config):
        agent = Agent(name=name)
        if stream:
            result = Runner.run_streamed(agent, input=f"{name} message", run_config=config)
            async for _ in result.stream_events():
                assert get_default_credentials() == ("https://main.test/v1", "synthetic-main-key")
        else:
            result = await Runner.run(agent, input=f"{name} message", run_config=config)
        assert result.final_output == "ok"

    async with provider_factory.provider_runtime():
        await asyncio.gather(
            run_agent("child", sub_agent_run_config.build_sub_agent_run_config(context)),
            run_agent("memory", fast_llm.build_fast_run_config()),
            fast_llm.fast_completion("auxiliary message", stream=stream),
        )

    assert len(requests) == 3 and all(client.is_closed() for client in clients)
    assert all(request.url.host == "main.test" for request in requests)
    assert all(request.headers["authorization"] == "Bearer synthetic-main-key" for request in requests)
    assert all(json.loads(request.content)["model"] == model_name for request in requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["gpt-4o", "gpt-5.4"])
@pytest.mark.parametrize("stream", [None, False, True])
async def test_concurrent_main_and_independent_endpoints_share_owned_caches(runtime, model, stream):
    requests, clients = runtime

    async def fetch(label, **options):
        response = await one_shot.one_shot_completion(
            label, model=model, provider="default", timeout=1,
            extra_headers={"X-Synthetic-Caller": label}, **options,
            **({"stream": stream} if stream is not None else {}),
        )
        assert one_shot.extract_response_text(response) == "ok"
        assert (response.usage.input_tokens, response.usage.output_tokens, response.usage.total_tokens) == (3, 1, 4)

    async with provider_factory.provider_runtime():
        await asyncio.gather(
            fetch("main"),
            fetch("aux-one", api_base="https://aux.test/v1", api_key="synthetic-aux-key"),
            fetch("aux-two", api_base="https://aux.test/v1", api_key="synthetic-aux-key"),
            fetch("other", base_url="https://other.test/v1", api_key="synthetic-other-key"),
        )
        await fetch("main-again")
        assert len(clients) == 3
        assert all(not client.is_closed() for client in clients)
        assert get_default_credentials() == ("https://main.test/v1", "synthetic-main-key")
    assert all(client.is_closed() for client in clients)
    assert len(requests) == 5
    sent = {request.headers["X-Synthetic-Caller"]: request for request in requests}
    assert sent["main"].url.host == sent["main-again"].url.host == "main.test"
    assert sent["aux-one"].url.host == sent["aux-two"].url.host == "aux.test"
    assert sent["other"].url.host == "other.test"
    assert sent["aux-one"].headers["authorization"] == "Bearer synthetic-aux-key"
    assert sent["main-again"].headers["authorization"] == "Bearer synthetic-main-key"
    for request in requests:
        body = json.loads(request.content)
        assert body.get("stream", False) is (stream is not False)
        if stream is not False:
            assert request.extensions["synthetic_stream"].closed
        assert not body.get("tools")
        assert "api_key" not in body and "api_base" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["gpt-4o", "gpt-5.4"])
async def test_independent_endpoint_does_not_require_main_credentials(runtime, monkeypatch, model):
    requests, clients = runtime
    monkeypatch.delenv("API_KEY")
    async with provider_factory.provider_runtime():
        response = await one_shot.one_shot_completion(
            "hello", model=model, provider="default",
            api_base="https://aux.test/v1", api_key="synthetic-aux-key",
        )
        assert one_shot.extract_response_text(response) == "ok"
    assert len(requests) == 1
    assert clients[0].is_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["gpt-4o", "gpt-5.4"])
async def test_missing_credentials_fail_without_http_request(runtime, monkeypatch, model):
    requests, _ = runtime
    monkeypatch.delenv("API_KEY")
    async with provider_factory.provider_runtime():
        with pytest.raises(ValueError, match="API_KEY is required"):
            await one_shot.one_shot_completion("hello", model=model, provider="default")
    assert requests == []


def test_nested_endpoint_scopes_restore_credentials_after_failure(monkeypatch):
    monkeypatch.setenv("BASE_URL", "https://main.test/v1")
    monkeypatch.setenv("API_KEY", "synthetic-main-key")
    with default_credentials_scope(base_url="https://aux.test/v1", api_key="synthetic-aux-key"):
        with pytest.raises(RuntimeError):
            with default_credentials_scope(base_url="https://other.test/v1", api_key="synthetic-other-key"):
                assert get_default_credentials() == ("https://other.test/v1", "synthetic-other-key")
                raise RuntimeError("synthetic failure")
        assert get_default_credentials() == ("https://aux.test/v1", "synthetic-aux-key")
    assert get_default_credentials() == ("https://main.test/v1", "synthetic-main-key")


@pytest.mark.asyncio
async def test_endpoint_scope_does_not_change_provider_configuration(runtime):
    async with provider_factory.provider_runtime():
        provider = provider_factory.get_provider("default")
        with provider.request_scope(base_url="https://aux.test/v1", api_key="synthetic-aux-key"):
            provider.get_model("gpt-4o")
            assert provider.base_url == "https://main.test/v1"
            assert provider.api_key == "synthetic-main-key"
        assert get_default_credentials() == ("https://main.test/v1", "synthetic-main-key")


@pytest.mark.asyncio
async def test_endpoint_hostname_does_not_rewrite_chat_model(runtime):
    requests, _ = runtime
    async with provider_factory.provider_runtime():
        await one_shot.one_shot_completion(
            "hello", model="gpt-4o", provider="default",
            base_url="https://openrouter.ai/api/v1", api_key="synthetic-openrouter-key",
        )
    assert requests[0].url.host == "openrouter.ai"
    assert json.loads(requests[0].content)["model"] == "gpt-4o"


@pytest.fixture
def default_request_config():
    reset_default_provider_request_config()

    def configure(**kwargs):
        return configure_default_provider_request_config(**kwargs)

    yield configure
    reset_default_provider_request_config()


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["gpt-4o", "gpt-5.4"])
@pytest.mark.parametrize("stream", [False, True])
async def test_default_provider_sends_configured_extra_headers(
    runtime, default_request_config, model_name, stream,
):
    default_request_config(
        extra_headers={"X-Sticky-Key": 1},
        base_url="https://main.test/v1",
    )
    requests, _ = runtime
    async with provider_factory.provider_runtime():
        response = await one_shot.one_shot_completion(
            "hello", model=model_name, provider="default", stream=stream,
        )
        assert one_shot.extract_response_text(response) == "ok"

    assert len(requests) == 1
    assert requests[0].headers.get_list("x-sticky-key") == ["1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", [429], indirect=True)
@pytest.mark.parametrize("stream", [False, True])
async def test_chat_runner_retry_preserves_headers_on_both_attempts(runtime, default_request_config, stream):
    from agents import Agent, ModelRetrySettings, ModelSettings, RetryDecision, RunConfig, Runner

    default_request_config(
        extra_headers={"X-Sticky-Key": 1, "User-Agent": "startup"},
        base_url="https://main.test/v1",
    )
    requests, _ = runtime
    async with provider_factory.provider_runtime() as pool:
        agent = Agent(
            name="test",
            model=pool.get_provider("default").get_model("gpt-4o"),
            model_settings=ModelSettings(
                extra_headers={"X-Caller": "yes"},
                retry=ModelRetrySettings(max_retries=1, policy=lambda _: RetryDecision(retry=True, delay=0)),
            ),
        )
        config = RunConfig(tracing_disabled=True)
        if stream:
            result = Runner.run_streamed(agent, "hello", run_config=config)
            async for _ in result.stream_events():
                pass
        else:
            result = await Runner.run(agent, "hello", run_config=config)
        assert result.final_output == "ok"

    assert len(requests) == 2
    for request in requests:
        assert str(request.url) == "https://main.test/v1/chat/completions"
        assert request.headers.get_list("X-Sticky-Key") == ["1"]
        assert request.headers.get_list("X-Caller") == ["yes"]
        assert request.headers.get_list("Authorization") == ["Bearer synthetic-main-key"]
        assert request.headers["User-Agent"].startswith("Agents/Python ")


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["gpt-4o", "gpt-5.4"])
@pytest.mark.parametrize("stream", [False, True])
async def test_process_and_caller_headers_keep_sdk_omit_semantics(
    runtime, default_request_config, model_name, stream,
):
    from openai import omit

    default_request_config(
        extra_headers={
            "X-Sticky-Key": "1", "X-Shared": "startup", "X-Remove": "startup",
            "Authorization": "Bearer startup",
        },
        base_url="https://main.test/v1",
    )
    requests, _ = runtime
    async with provider_factory.provider_runtime():
        await one_shot.one_shot_completion(
            "hello", model=model_name, provider="default", stream=stream,
            extra_headers={
                "User-Agent": omit, "X-Caller": "yes", "x-shared": "caller",
                "x-remove": omit, "authorization": "Bearer caller",
            },
        )

    assert len(requests) == 1
    assert requests[0].headers.get_list("x-sticky-key") == ["1"]
    assert requests[0].headers["x-caller"] == "yes"
    assert requests[0].headers.get_list("x-shared") == ["caller"]
    assert requests[0].headers.get_list("authorization") == ["Bearer caller"]
    assert "x-remove" not in requests[0].headers
    user_agent = requests[0].headers.get("user-agent", "")
    assert "<openai.Omit" not in user_agent
    assert not user_agent.startswith("AsyncOpenAI/")


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["gpt-4o", "gpt-5.4"])
@pytest.mark.parametrize("stream", [False, True])
async def test_independent_endpoint_does_not_receive_process_headers(
    runtime, default_request_config, model_name, stream,
):
    default_request_config(extra_headers={"X-Sticky-Key": "1"})
    requests, _ = runtime
    async with provider_factory.provider_runtime():
        await one_shot.one_shot_completion(
            "hello", model=model_name, provider="default", stream=stream,
            base_url="https://aux.test/v1", api_key="synthetic-aux-key",
            extra_headers={"X-Caller": "yes"},
        )

    assert len(requests) == 1
    assert requests[0].url.host == "aux.test"
    assert "x-sticky-key" not in requests[0].headers
    assert requests[0].headers["x-caller"] == "yes"


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["gpt-4o", "gpt-5.4"])
async def test_configured_headers_require_matching_endpoint_path(
    runtime, default_request_config, model_name,
):
    default_request_config(
        extra_headers={"X-Sticky-Key": "1"},
        base_url="https://main.test/v2",
    )
    requests, _ = runtime
    async with provider_factory.provider_runtime():
        await one_shot.one_shot_completion("hello", model=model_name, provider="default")

    assert len(requests) == 1
    assert "x-sticky-key" not in requests[0].headers


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["gpt-4o", "gpt-5.4"])
async def test_default_clients_reuse_pool_when_process_headers_change(
    runtime, default_request_config, model_name,
):
    default_request_config(
        extra_headers={"X-Sticky-Key": "one"},
        base_url="https://main.test/v1",
    )
    requests, clients = runtime
    async with provider_factory.provider_runtime():
        await one_shot.one_shot_completion("first", model=model_name, provider="default")
        default_request_config(
            extra_headers={"X-Sticky-Key": "two"},
            base_url="https://main.test/v1",
        )
        await one_shot.one_shot_completion("second", model=model_name, provider="default")

    assert len(clients) == 1
    assert requests[0].headers.get_list("x-sticky-key") == ["one"]
    assert requests[1].headers.get_list("x-sticky-key") == ["two"]


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["gpt-4o", "gpt-5.4"])
async def test_configured_lowercase_authorization_replaces_sdk_auth_header(
    runtime, default_request_config, model_name,
):
    default_request_config(
        extra_headers={"authorization": "Bearer configured"},
        base_url="https://main.test/v1",
    )
    requests, _ = runtime
    async with provider_factory.provider_runtime():
        await one_shot.one_shot_completion("hello", model=model_name, provider="default")

    assert len(requests) == 1
    assert requests[0].headers.get_list("authorization") == ["Bearer configured"]


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["gpt-4o", "gpt-5.4"])
async def test_non_ascii_configured_header_is_not_sent(
    runtime, default_request_config, model_name,
):
    default_request_config(
        extra_headers={"X-Sticky-Key": "1", "X-Note": "中文"},
        base_url="https://main.test/v1",
    )
    requests, _ = runtime
    async with provider_factory.provider_runtime():
        response = await one_shot.one_shot_completion(
            "hello", model=model_name, provider="default",
        )
        assert one_shot.extract_response_text(response) == "ok"

    assert len(requests) == 1
    assert requests[0].headers.get_list("x-sticky-key") == ["1"]
    assert "x-note" not in requests[0].headers


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["gpt-4o", "gpt-5.4"])
async def test_responses_preserves_caller_omit_header_without_config_headers(
    runtime, default_request_config, model_name,
):
    from openai import omit

    requests, _ = runtime
    async with provider_factory.provider_runtime():
        await one_shot.one_shot_completion(
            "hello", model=model_name, provider="default",
            extra_headers={"User-Agent": omit},
        )

    assert len(requests) == 1
    user_agent = requests[0].headers.get("user-agent", "")
    assert "<openai.Omit" not in user_agent
    assert not user_agent.startswith("AsyncOpenAI/")


@pytest.mark.asyncio
async def test_process_headers_survive_default_model_switch(runtime, default_request_config):
    default_request_config(
        extra_headers={"X-Sticky-Key": "1"},
        base_url="https://main.test/v1",
    )
    requests, clients = runtime
    async with provider_factory.provider_runtime():
        await one_shot.one_shot_completion("chat", model="gpt-4o", provider="default")
        await one_shot.one_shot_completion("responses", model="gpt-5.4", provider="default")
        await one_shot.one_shot_completion("chat-again", model="gpt-4o", provider="default")

    assert len(requests) == 3
    assert len(clients) == 2
    assert all(request.headers.get_list("x-sticky-key") == ["1"] for request in requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["gpt-4o", "gpt-5.4"])
async def test_running_file_edit_keeps_startup_headers_on_wire(
    runtime, default_request_config, tmp_path, monkeypatch, model_name,
):
    import yaml

    from siada.config import conf_store, config_loader
    from siada.config.config_loader import initialize_process_request_config, load_conf

    conf_path = tmp_path / "conf.yaml"

    def write_conf(value):
        conf_path.write_text(yaml.safe_dump({
            "llm_config": {
                "provider": "default",
                "base_url": "https://main.test/v1",
                "api_key": "synthetic-main-key",
                "extra_headers": {"X-Sticky-Key": value},
            },
        }), encoding="utf-8")

    write_conf(1)
    monkeypatch.setattr(conf_store, "get_conf_path", lambda: conf_path)
    monkeypatch.setattr(conf_store, "_warned_errors", set())
    monkeypatch.setattr(config_loader.MCPConfigLoader, "load_config", lambda: None)
    monkeypatch.setattr(config_loader, "load_user_model_config", lambda: None)
    monkeypatch.setattr(config_loader, "_load_sub_agent_registry_config", lambda: None)
    requests, _ = runtime
    async with provider_factory.provider_runtime():
        initialize_process_request_config(load_conf())
        write_conf(2)
        await one_shot.one_shot_completion("before restart", model=model_name, provider="default")
        initialize_process_request_config(load_conf())
        await one_shot.one_shot_completion("after restart", model=model_name, provider="default")

    assert requests[0].headers.get_list("x-sticky-key") == ["1"]
    assert requests[1].headers.get_list("x-sticky-key") == ["2"]


@pytest.mark.asyncio
async def test_native_chat_wire_preserves_history_images_and_settings(runtime):
    requests, _ = runtime
    history = [
        {"role": "user", "content": "update a.py"},
        {"type": "apply_patch_call", "id": "apc", "call_id": "call-synthetic", "status": "completed",
         "operation": {"type": "update_file", "path": "a.py", "diff": "@@"}},
        {"role": "assistant", "content": "interleaved"},
        {"type": "apply_patch_call_output", "id": "apco", "call_id": "call-synthetic", "status": "completed", "output": "done"},
        {"role": "user", "content": [
            {"type": "input_text", "text": "read this image"},
            {"type": "input_image", "image_url": "data:image/png;base64,c3ludGhldGlj", "detail": "low"},
        ]},
    ]
    async with provider_factory.provider_runtime():
        await one_shot.one_shot_completion(
            history, model="gpt-4o", provider="default", temperature=0.2,
            max_tokens=256, extra_body={"reasoning_effort": "low"},
        )
    body = json.loads(requests[0].content)
    assert body["temperature"] == 0.2 and body["max_tokens"] == 256
    assert body["reasoning_effort"] == "low"
    assert body["messages"][1]["tool_calls"][0]["id"] == "call-synthetic"
    assert body["messages"][2]["role"] == "tool"
    assert body["messages"][-1]["content"][1]["image_url"]["detail"] == "low"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [None, False, True])
@pytest.mark.parametrize("use_wrapper", [False, True], ids=["one-shot", "scoped-wrapper"])
async def test_native_claude_wire_returns_final_response_and_preserves_input(runtime, monkeypatch, stream, use_wrapper):
    requests, _ = runtime
    responses = []

    async def send(client, request, **kwargs):
        assert request.url.host == "aux.test" and request.url.path == "/v1/messages"
        requests.append(request)
        body = json.loads(request.content)
        message = {
            "id": "msg-synthetic", "type": "message", "role": "assistant", "model": body["model"],
            "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 3, "output_tokens": 1},
        }
        if body.get("stream"):
            events = [
                {"type": "message_start", "message": {**message, "content": [], "stop_reason": None,
                                                     "usage": {"input_tokens": 3, "output_tokens": 0}}},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                 "usage": {"output_tokens": 1}},
                {"type": "message_stop"},
            ]
            request_stream = SyntheticSSEStream(events)
            request.extensions["synthetic_stream"] = request_stream
            response = httpx.Response(200, headers={"content-type": "text/event-stream"},
                                      stream=request_stream, request=request)
            responses.append(response)
            return response
        return httpx.Response(200, json=message, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    history = [
        {"type": "reasoning", "id": "reasoning-synthetic", "summary": []},
        {"role": "user", "content": "synthetic prompt"},
    ]
    original = deepcopy(history)
    async with provider_factory.provider_runtime():
        if use_wrapper:
            from functools import partial
            from agents import Agent, ModelSettings, RunConfig, Runner
            from siada.services.model_wrapper import ModelProviderWrapper

            config = RunConfig(
                model="claude-sonnet-4.6", tracing_disabled=True,
                model_provider=ModelProviderWrapper(
                    provider_factory.get_provider("default"),
                    request_scope=partial(default_credentials_scope, base_url="https://aux.test", api_key="synthetic-key"),
                ),
                model_settings=ModelSettings(max_tokens=64, extra_args={"num_retries": 0}),
            )
            if stream is False:
                run = await Runner.run(Agent(name="child"), input=history, run_config=config)
            else:
                run = Runner.run_streamed(Agent(name="child"), input=history, run_config=config)
                async for _ in run.stream_events():
                    pass
            assert run.final_output == "ok"
        else:
            response = await one_shot.one_shot_completion(
                history, model="claude-sonnet-4.6", provider="default",
                base_url="https://aux.test", api_key="synthetic-key", max_tokens=64,
                extra_args={"num_retries": 0},
                **({"stream": stream} if stream is not None else {}),
            )
            assert one_shot.extract_response_text(response) == "ok"
    assert len(requests) == 1 and history == original
    body = json.loads(requests[0].content)
    assert body.get("stream", False) is (stream is not False)
    assert body["model"] == "claude-sonnet-4.6" and body["max_tokens"] == 64
    assert requests[0].headers.get("x-api-key") == "synthetic-key"
    assert not body.get("tools")
    assert body["messages"][0]["content"][0]["text"] == "synthetic prompt"
    assert all(response.is_closed for response in responses)


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["chat", "responses"])
async def test_shutdown_closes_independent_clients_even_after_close_failure(monkeypatch, protocol):
    clients = []

    def make_client(**kwargs):
        client = MagicMock()
        client.close = AsyncMock(side_effect=OSError("synthetic close failure") if not clients else None)
        clients.append(client)
        return client

    monkeypatch.setenv("BASE_URL", "https://main.test/v1")
    monkeypatch.setenv("API_KEY", "synthetic-main-key")
    if protocol == "chat":
        monkeypatch.setattr(chat_completions, "ChatCompletionsClient", make_client)
        factory = chat_completions.DefaultChatClientFactory()
        lookup = factory.get_client
    else:
        monkeypatch.setattr(responses_transport, "AsyncOpenAI", make_client)
        factory = responses_transport.DefaultResponsesTransport()
        lookup = factory._get_client
    lookup()
    with default_credentials_scope(base_url="https://aux.test/v1", api_key="synthetic-aux-key"):
        lookup()
        assert lookup() is clients[1]
    with pytest.raises(OSError, match="synthetic close failure"):
        await factory.aclose()
    assert len(clients) == 2
    for client in clients:
        client.close.assert_awaited_once()
    await factory.aclose()