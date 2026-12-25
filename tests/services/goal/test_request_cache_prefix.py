"""Compare serialized main/verifier GPT requests, not just rendered prompts."""

import copy
import hashlib
import json

import pytest

from siada.provider.responses import cache_diagnostics


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_cache_diagnostics_cover_real_main_and_verifier_bodies(goal_request_fixture, monkeypatch, streaming):
    monkeypatch.setenv("SIADA_RESPONSES_CACHE_DIAGNOSTICS", "1")
    records = []
    monkeypatch.setattr(cache_diagnostics, "_emit", lambda stage, payload: records.append((stage, payload)))
    pair = await goal_request_fixture.run_pair(
        model_name="gpt-6-luna", streaming=streaming, subagent_enabled=False,
        activated_skill_names={"long-horizon"}, with_mcp=True,
    )
    pair.assert_cache_prefix_matches()
    requests = [payload for stage, payload in records if stage == "request"]
    assert len(requests) == 2
    main, verifier = requests
    assert main["diagnostic_id"] != verifier["diagnostic_id"]
    assert main["stream"] is streaming
    assert verifier["stream"] is True
    for field in ("instructions", "tools", "params"):
        assert main[f"{field}_sha256"] == verifier[f"{field}_sha256"]
    for record, body in zip(requests, (pair.main, pair.verifier), strict=True):
        for field in ("instructions", "tools", "input"):
            encoded = json.dumps(body[field], sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
            assert record[f"{field}_sha256"] == hashlib.sha256(encoded).hexdigest()
        assert record["input_count"] == len(body["input"])
    count = main["input_count"]
    assert main["input_prefix_sha256"][count - 1] == verifier["input_prefix_sha256"][count - 1]
    responses = [payload for stage, payload in records if stage == "response"]
    assert [record["diagnostic_id"] for record in responses] == [record["diagnostic_id"] for record in requests]
    assert cache_diagnostics._active.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", [
    "gpt-5.4", "gpt-6-astra", "gpt-6-luna", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.3-astra",
    "gpt-7-nova",
])
@pytest.mark.parametrize("streaming", [False, True], ids=["run", "streamed"])
@pytest.mark.parametrize("subagent_enabled", [False, True], ids=["subagents-off", "subagents-on"])
@pytest.mark.parametrize("activated_skill_names", [set(), {"long-horizon"}], ids=["no-skill", "hidden-skill"])
@pytest.mark.parametrize("with_mcp", [False, True], ids=["local-tools", "mcp-tools"])
async def test_main_and_verifier_wire_requests_preserve_cache_prefix(
    goal_request_fixture, model_name, streaming, subagent_enabled, activated_skill_names, with_mcp
):
    pair = await goal_request_fixture.run_pair(
        model_name=model_name, streaming=streaming, subagent_enabled=subagent_enabled,
        activated_skill_names=activated_skill_names, with_mcp=with_mcp,
    )
    pair.assert_cache_prefix_matches()
    assert pair.main["model"] == model_name
    if model_name in ("gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.3-astra", "gpt-7-nova"):
        assert "instructions" not in pair.main
        instructions = pair.main["input"][0]["content"]
    else:
        instructions = pair.main["instructions"]
    if model_name in ("gpt-6.2-astra", "gpt-6.2-sol"):
        assert "# Coding Style" in instructions
        assert "Disclosure in progress updates alone is not enough." in instructions
    if model_name in ("gpt-6.3-astra", "gpt-7-nova"):
        assert "# Completing the user's task" in instructions
        assert "Exercise independent judgment." in instructions
    assert pair.main["reasoning"] == {"effort": "high", "summary": "detailed", "context": "all_turns"}
    assert pair.main["max_output_tokens"] == 1024
    assert pair.main["parallel_tool_calls"] is True
    assert pair.main["tool_choice"] == "auto"
    assert pair.main["include"] == ["reasoning.encrypted_content"]
    assert pair.main["store"] is False
    assert pair.verifier["stream"] is True
    assert "text" not in pair.verifier
    tool_names = [tool.get("name", tool["type"]) for tool in pair.main["tools"]]
    assert ("curr_time" in tool_names) is (model_name in {"gpt-6.3-astra", "gpt-7-nova"})
    assert "apply_patch" in tool_names
    assert ("run_subtask" in tool_names) is subagent_enabled
    assert ("mcp_lookup" in tool_names) is with_mcp
    for tool in pair.main["tools"]:
        if tool.get("name") == "run_subtask":
            assert set(tool["parameters"]["properties"]) == {"instruction", "agent", "fork", "display_name"}
            assert "short sleep in the main session" in tool["description"]
        if tool["type"] == "function":
            if tool["name"] == "mcp_lookup":
                assert tool["strict"] is False
            else:
                assert "strict" not in tool
    assert ("- long-horizon:" in instructions) is bool(activated_skill_names)
    assert any(item.get("encrypted_content") == "synthetic_seed" for item in pair.main["input"])
    assert any(item.get("type") == "apply_patch_call" for item in pair.main["input"])
    assert any(item.get("type") == "function_call_output" for item in pair.main["input"])


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_orca_respects_dynamic_tools_on_main_and_verifier(goal_request_fixture, streaming):
    pair = await goal_request_fixture.run_pair(
        model_name="gpt-6.3-astra", streaming=streaming, with_mcp=True, with_orca=True,
    )
    pair.assert_cache_prefix_matches()
    names = [tool.get("name", tool["type"]) for tool in pair.main["tools"]]
    assert names[:2] == ["mcp_lookup", "host_only"]
    assert names.count("read_file") == names.count("curr_time") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("model_name", ["gpt-6.3-astra", "gpt-6.3-sol", "gpt-6.10-luna", "gpt-7"])
async def test_gpt_clock_is_on_demand(goal_request_fixture, streaming, model_name):
    pair = await goal_request_fixture.run_pair(model_name=model_name, streaming=streaming)
    pair.assert_cache_prefix_matches()
    assert "instructions" not in pair.main
    clocks = [t for t in pair.main["tools"] if t.get("name") == "curr_time"]
    assert len(clocks) == 1 and clocks[0]["type"] == "function"
    assert clocks[0]["parameters"]["properties"] == {}
    assert not any(t.get("name") == "clock" for t in pair.main["tools"])
    for items in (pair.main["input"], pair.verifier["input"], pair.persisted_items):
        assert "<current_time_reminder>" not in json.dumps(items)


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True], ids=["run", "streamed"])
@pytest.mark.parametrize("model_name", ["gpt-5.4", "gpt-6.2-astra", "gpt-6.3-astra"])
async def test_migrated_jsonl_replays_identical_responses_requests(
    goal_request_fixture, tmp_path, model_name, streaming,
):
    options = {
        "workspace": tmp_path / "shared-workspace",
        "model_name": model_name, "streaming": streaming, "subagent_enabled": True,
        "activated_skill_names": {"long-horizon"}, "with_mcp": True,
    }
    legacy = await goal_request_fixture.run_pair(**options)
    migrated = await goal_request_fixture.run_pair(**options, jsonl=True)
    legacy.assert_cache_prefix_matches()
    migrated.assert_cache_prefix_matches()
    assert migrated.main == legacy.main
    assert migrated.verifier == legacy.verifier
    assert migrated.persisted_items == legacy.persisted_items


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True], ids=["run", "streamed"])
async def test_repeated_request_pairs_keep_current_reasoning_settings(goal_request_fixture, streaming):
    for effort in ("low", "none"):
        pair = await goal_request_fixture.run_pair(streaming=streaming, effort=effort)
        pair.assert_cache_prefix_matches()
        assert pair.main["reasoning"]["effort"] == effort


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_field", ["subagent_enabled", "activated_skill_names"])
@pytest.mark.parametrize(("model_name", "expected_error"), [
    ("gpt-5.4", "request parameter changed: instructions"),
    ("gpt-6.3-astra", "input prefix changed"),
])
async def test_request_fixture_reproduces_omitted_fork_fields(
    goal_request_fixture, monkeypatch, missing_field, model_name, expected_error,
):
    from siada.foundation.code_agent_context import CodeAgentContext

    original_construct = CodeAgentContext.model_construct

    def omit_prompt_field(cls, _fields_set=None, **values):
        values.pop(missing_field, None)
        return original_construct(_fields_set=_fields_set, **values)

    # Reintroduce each original defect in memory, without editing production files.
    monkeypatch.setattr(CodeAgentContext, "model_construct", classmethod(omit_prompt_field))
    pair = await goal_request_fixture.run_pair(
        model_name=model_name, subagent_enabled=False, activated_skill_names={"long-horizon"},
    )
    with pytest.raises(AssertionError, match=expected_error):
        pair.assert_cache_prefix_matches()


@pytest.mark.asyncio
async def test_request_fixture_detects_parameter_and_history_drift(goal_request_fixture):
    pair = await goal_request_fixture.run_pair(with_mcp=True)
    pair.assert_cache_prefix_matches()

    changes = {
        "model": "gpt-other",
        "instructions": pair.verifier["instructions"] + "\nChanged instructions.",
        "tools": list(reversed(pair.verifier["tools"])),
        "reasoning": {**pair.verifier["reasoning"], "effort": "low"},
        "tool_choice": "none",
        "parallel_tool_calls": False,
        "max_output_tokens": 2048,
        "include": [],
        "store": True,
    }
    for key, value in changes.items():
        changed = copy.deepcopy(pair)
        changed.verifier[key] = value
        with pytest.raises(AssertionError, match=f"request parameter changed: {key}"):
            changed.assert_cache_prefix_matches()

    for key, value in (
        ("text", {"format": {"type": "json_schema", "name": "verdict", "schema": {"type": "object"}}}),
        ("prompt_cache_key", "unexpected-cache-route"),
        ("unexpected_future_parameter", True),
    ):
        changed = copy.deepcopy(pair)
        changed.verifier[key] = value
        with pytest.raises(AssertionError, match="request parameter keys changed"):
            changed.assert_cache_prefix_matches()

    changed = copy.deepcopy(pair)
    del changed.verifier["reasoning"]
    with pytest.raises(AssertionError, match="request parameter keys changed"):
        changed.assert_cache_prefix_matches()
    for role in ("main", "verifier"):
        changed = copy.deepcopy(pair)
        getattr(changed, role)["stream"] = role == "main"
        with pytest.raises(AssertionError, match=f"{role} stream mode changed"):
            changed.assert_cache_prefix_matches()

    for field, value in (
        ("description", "Changed tool description."),
        ("parameters", {"type": "object", "properties": {"changed": {"type": "string"}}}),
    ):
        changed = copy.deepcopy(pair)
        changed.verifier["tools"][0][field] = value
        with pytest.raises(AssertionError, match="request parameter changed: tools"):
            changed.assert_cache_prefix_matches()

    changed = copy.deepcopy(pair)
    changed.verifier["input"][0]["content"] = "Rewritten history."
    with pytest.raises(AssertionError, match="input prefix changed"):
        changed.assert_cache_prefix_matches()
    changed = copy.deepcopy(pair)
    changed.verifier["input"][len(pair.main["input"])]["encrypted_content"] = "Rewritten reasoning."
    with pytest.raises(AssertionError, match="persisted input changed"):
        changed.assert_cache_prefix_matches()
    changed = copy.deepcopy(pair)
    changed.verifier["input"][-1]["content"] = "Unexpected verifier instruction."
    with pytest.raises(AssertionError, match="verification request changed"):
        changed.assert_cache_prefix_matches()
    assert pair.verifier == goal_request_fixture.requests[1]
