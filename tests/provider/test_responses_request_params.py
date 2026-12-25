"""Responses requests use full-turn reasoning replay without server storage."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from agents import Agent, ModelSettings, RunContextWrapper, function_tool
from agents.mcp import MCPServerStdio
from agents.models.interface import ModelTracing
from agents.tool import Tool, tool_namespace
from mcp.types import Tool as MCPTool
from openai import AsyncOpenAI
from openai.types.shared import Reasoning

from siada.provider.default.responses_transport import DefaultResponsesTransport
from siada.provider.responses.responses_model import ResponsesModel
from siada.provider.token_counting import TokenCountingInfo, project_request_schemas


def _build(
    model: str = "gpt-5.4",
    *,
    settings: ModelSettings | None = None,
    instructions: str | None = None,
    input_text: str | None = None,
    conversation_id: str | None = None,
    tools: list[Tool] | None = None,
) -> dict[str, Any]:
    return ResponsesModel(model=model, transport=MagicMock())._build_request_params(
        system_instructions=instructions,
        input=input_text if input_text is not None else [{"role": "user", "content": "synthetic prompt"}],
        model_settings=settings or ModelSettings(),
        tools=tools or [],
        output_schema=None,
        handoffs=[],
        previous_response_id="resp_previous",
        conversation_id=conversation_id,
        prompt=None,
    )


@pytest.mark.parametrize(("model", "conversation_id", "prepend"), [
    ("gpt-6.2-sol", None, True),
    ("openai/responses/gpt-6.2-astra", None, True),
    ("azure-gpt-6_2-sol", None, True),
    ("gpt-6.2-luna", None, True),
    ("gpt-6.3-astra", None, True),
    ("AZURE-GPT_6_3_ASTRA", None, True),
    ("gpt-6.10", None, True),
    ("gpt-7", None, True),
    ("gpt-6.1-sol", None, False),
    ("gpt-6-astra", None, False),
    ("xgpt-6.3-astra", None, False),
    ("astra", None, False),
    ("gpt-6.2-sol", "conv_synthetic", False),
    ("gpt-6.3-astra", "conv_synthetic", False),
])
def test_gpt62_and_newer_prepend_instructions_to_stateless_input(model, conversation_id, prepend):
    params = _build(
        model, instructions="Stable instructions", input_text="synthetic prompt", conversation_id=conversation_id,
    )
    if prepend:
        assert "instructions" not in params
        assert params["input"] == [
            {"role": "developer", "content": "Stable instructions"},
            {"role": "user", "content": "synthetic prompt"},
        ]
    else:
        assert params["instructions"] == "Stable instructions"
        assert params["input"] == "synthetic prompt"


@pytest.mark.parametrize("model", ["gpt-5.4", "gpt-6", "o3-mini"])
def test_reasoning_models_default_to_full_turn_stateless_replay(model):
    params = _build(model)

    assert params["reasoning"] == {
        "effort": "low", "summary": "detailed", "context": "all_turns",
    }
    assert params["store"] is False
    assert params["include"] == ["reasoning.encrypted_content"]
    assert "previous_response_id" not in params


@pytest.mark.parametrize("source", ["reasoning", "extra_body", "extra_args"])
def test_full_turn_context_preserves_reasoning_settings_and_caller_state(source):
    reasoning = {"effort": "high", "context": "current_turn", "summary": "auto"}
    if source == "reasoning":
        settings = ModelSettings(reasoning=Reasoning(**reasoning))
    else:
        settings = ModelSettings(**{source: {"reasoning": reasoning, "custom_option": "keep"}})
    before = deepcopy(settings)

    params = _build(settings=settings)

    assert params["reasoning"] == {
        "effort": "high", "summary": "detailed", "context": "all_turns",
    }
    assert settings == before
    if source == "extra_body":
        assert params["extra_body"] == {"custom_option": "keep"}
    elif source == "extra_args":
        assert params["custom_option"] == "keep"


@pytest.mark.parametrize(
    "settings",
    [
        ModelSettings(),
        ModelSettings(store=False),
        ModelSettings(store=True),
        ModelSettings(extra_args={"store": True}),
        ModelSettings(extra_body={"store": True}),
        ModelSettings(extra_body={"store": True, "custom_option": "keep"}),
        ModelSettings(extra_args={"extra_body": {"store": True, "custom_option": "keep"}}),
    ],
)
def test_stateless_storage_cannot_be_overridden_by_model_settings(settings):
    before = deepcopy(settings)

    params = _build(settings=settings)

    assert params["store"] is False
    assert "store" not in params.get("extra_body", {})
    assert settings == before
    if "custom_option" in (settings.extra_body or (settings.extra_args or {}).get("extra_body", {})):
        assert params["extra_body"]["custom_option"] == "keep"


def test_disabling_reasoning_preserves_full_turn_context_without_summary():
    params = _build(settings=ModelSettings(reasoning={"effort": "none", "summary": "auto"}))

    assert params["reasoning"] == {"effort": "none", "context": "all_turns"}
    assert params["store"] is False


def test_empty_reasoning_config_still_requests_full_turn_context():
    params = _build(settings=ModelSettings(reasoning={}))

    assert params["reasoning"] == {"context": "all_turns"}
    assert params["include"] == ["reasoning.encrypted_content"]


def test_nested_extra_args_cannot_override_full_turn_context():
    settings = ModelSettings(extra_args={
        "extra_body": {
            "reasoning": {"effort": "high", "context": "current_turn"},
            "store": True, "custom_option": "keep",
        },
        "include": None,
    })
    before = deepcopy(settings)

    params = _build(settings=settings)

    assert params["reasoning"] == {
        "effort": "high", "summary": "detailed", "context": "all_turns",
    }
    assert params["store"] is False
    assert params["extra_body"] == {"custom_option": "keep"}
    assert params["include"] == ["reasoning.encrypted_content"]
    assert settings == before


def test_non_reasoning_model_does_not_receive_reasoning_fields():
    params = _build("gpt-4o")

    assert "reasoning" not in params
    assert "include" not in params
    assert params["store"] is False


@pytest.mark.parametrize("source", ["extra_body", "extra_args"])
def test_explicit_reasoning_requests_encrypted_content_from_all_sources(source):
    params = _build("gpt-4o", settings=ModelSettings(**{source: {"reasoning": {"effort": "medium"}}}))

    assert params["reasoning"]["context"] == "all_turns"
    assert params["include"] == ["reasoning.encrypted_content"]


def test_caller_include_is_merged_with_encrypted_reasoning():
    params = _build(settings=ModelSettings(extra_args={"include": ["file_search_call.results"]}))

    assert params["include"] == ["file_search_call.results", "reasoning.encrypted_content"]


@pytest.mark.asyncio
async def test_mcp_tools_opt_out_of_strict_without_changing_local_tools(monkeypatch):
    @function_tool
    def local_lookup(query: str) -> str:
        """Look up a query locally."""
        return query

    server = MCPServerStdio(params={"command": "never-run"}, name="synthetic-mcp")
    monkeypatch.setattr(server, "list_tools", AsyncMock(return_value=[
        MCPTool(name=name, description="Look up a query remotely.", inputSchema={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        })
        for name in ("mcp_lookup", "mcp_namespaced_lookup")
    ]))
    agent = Agent(name="test", mcp_servers=[server], mcp_config={"convert_schemas_to_strict": True})
    mcp_lookup, mcp_namespaced_lookup = await agent.get_all_tools(RunContextWrapper(context=None))
    tools = [
        mcp_lookup,
        local_lookup,
        *tool_namespace(
            name="lookups", description="Search tools.", tools=[mcp_namespaced_lookup, local_lookup],
        ),
    ]

    mcp_wire, local_wire, namespace_wire = _build(tools=tools)["tools"]

    assert mcp_lookup.strict_json_schema is True
    assert mcp_wire["strict"] is False
    assert "strict" not in local_wire
    assert namespace_wire["tools"][0]["strict"] is False
    assert namespace_wire["tools"][1]["strict"] is True
    info = TokenCountingInfo("gpt-5.4", "responses", "siada_responses")
    assert project_request_schemas(info, tools, [], None)["tools"] == [
        mcp_wire, local_wire, namespace_wire,
    ]


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("model_name", ["gpt-5.4", "gpt-6.2-sol", "gpt-6.3-astra"])
@pytest.mark.asyncio
async def test_real_sdk_sends_stateless_full_turn_params_and_replays_history(monkeypatch, streaming, model_name):
    requests = []
    instructions = "Stable synthetic developer instructions"

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        turn = len(requests)
        response = {
            "id": f"resp_synthetic_{turn}", "created_at": 1, "object": "response",
            "model": model_name, "status": "completed", "parallel_tool_calls": False,
            "tool_choice": "auto", "tools": [],
            "output": [
                {
                    "id": f"rs_synthetic_{turn}", "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": "synthetic summary"}],
                    "encrypted_content": f"synthetic_encrypted_{turn}",
                },
                {
                    "id": f"msg_synthetic_{turn}", "type": "message", "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "synthetic reply", "annotations": []}],
                },
            ],
            "usage": {
                "input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 3},
            },
        }
        if streaming:
            event = {"type": "response.completed", "sequence_number": 0, "response": response}
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                content=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n",
            )
        return httpx.Response(200, json=response)

    async with AsyncOpenAI(
        api_key="synthetic-key", base_url="https://responses.example/v1", max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    ) as client:
        transport = DefaultResponsesTransport()
        monkeypatch.setattr(transport, "_get_client", lambda: client)
        model = ResponsesModel(model=model_name, transport=transport)
        history = [{"role": "user", "content": "synthetic first prompt"}]
        for turn in range(3):
            kwargs = {
                "system_instructions": instructions, "input": history, "model_settings": ModelSettings(),
                "tools": [], "output_schema": None, "handoffs": [],
                "tracing": ModelTracing.DISABLED, "previous_response_id": None,
                "conversation_id": None, "prompt": None,
            }
            if streaming:
                events = [event async for event in model.stream_response(**kwargs)]
                response = events[-1].response
            else:
                response = await model.get_response(**kwargs)
            history.extend(item.model_dump(exclude_none=True) for item in response.output)
            history.append({"role": "user", "content": f"synthetic follow-up {turn}"})

    assert len(requests) == 3
    for turn, body in enumerate(requests):
        if model_name in ("gpt-6.2-sol", "gpt-6.3-astra"):
            assert "instructions" not in body
            assert [item for item in body["input"] if item.get("role") == "developer"] == [
                {"role": "developer", "content": instructions},
            ]
            assert body["input"][0]["role"] == "developer"
        else:
            assert body["instructions"] == instructions
            assert body["input"][0]["role"] == "user"
        if turn:
            previous_input = requests[turn - 1]["input"]
            assert body["input"][:len(previous_input)] == previous_input
        assert body["reasoning"] == {
            "effort": "low", "summary": "detailed", "context": "all_turns",
        }
        assert body["store"] is False
        assert body["include"] == ["reasoning.encrypted_content"]
        assert body.get("stream", False) is streaming
        assert "previous_response_id" not in body
        reasoning_items = [item for item in body["input"] if item.get("type") == "reasoning"]
        assert [item["encrypted_content"] for item in reasoning_items] == [
            f"synthetic_encrypted_{index + 1}" for index in range(turn)
        ]