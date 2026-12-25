"""Public decision providers and journal fallback; no live model calls."""

import asyncio
import json
import logging
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from openai.types.responses import ResponseOutputMessage, ResponseOutputText

from siada.provider import decision_model
from siada.provider.decision import factory, jev_provider
from siada.provider.decision.base import DecisionConfig, DecisionUnavailable, validate_answers
from siada.services.proactive.business_services.journal import configured_model
from siada.services.proactive.journal_prompts import get_journal_decision_criteria
from siada.provider.decision.logging import get_decision_log_id

QUESTIONS = {"needsQuestion": {"type": "noul", "instructions": "Is clarification needed?"}}


@pytest.fixture
def decision_logs(monkeypatch, caplog):
    for name in (
        "siada.provider.decision_model", "siada.provider.decision.jev_provider",
        "siada.daemon.proactive.journal",
    ):
        log = logging.getLogger(name)
        monkeypatch.setattr(log, "handlers", [caplog.handler])
        monkeypatch.setattr(log, "propagate", False)
        monkeypatch.setattr(log, "level", logging.INFO)
    return caplog


@pytest.fixture
def transport(monkeypatch):
    calls, clients = [], []
    outcome = {"code": 0, "message": "ok", "data": {"answers": {"needsQuestion": {"noul": 0.9}}}}
    status = [200]

    def handle(request):
        calls.append(request)
        if isinstance(outcome.get("exception"), BaseException):
            raise outcome["exception"]
        # Raw JSON also exercises rejection of non-finite response numbers.
        return httpx.Response(status[0], content=json.dumps(outcome))

    original = httpx.AsyncClient

    class Client(original):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(handle), **kwargs)
            clients.append(self)

    monkeypatch.setattr(jev_provider.httpx, "AsyncClient", Client)
    config = {"provider": "jev", "api_key": "synthetic-key"}
    monkeypatch.setattr(decision_model, "get_conf_section", lambda _: dict(config))
    return calls, outcome, status, clients, config


@pytest.fixture
def journal_answers(transport):
    """Opt in to the journal's information-sufficiency answer contract."""
    transport[1]["data"]["answers"] = {"hasEnoughInformation": {"noul": 0.1}}


@pytest.mark.asyncio
async def test_jev_native_protocol_and_credentials(transport):
    calls, _, _, clients, config = transport
    config.update(model="typesafe-ai/jev", extra_headers={
        "authorization": "must-not-override-key", "X-Custom": "test",
    })
    assert await decision_model.decision_completion({"text": "记一段经历"}, QUESTIONS) == {
        "needsQuestion": {"noul": 0.9},
    }
    request = calls[0]
    assert str(request.url) == jev_provider.JEV_ENDPOINT
    assert json.loads(request.content) == {
        "state": {"text": "记一段经历"}, "questions": QUESTIONS, "model": "typesafe-ai/jev",
    }
    assert request.headers.get_list("Authorization") == ["Bearer synthetic-key"]
    assert request.headers["X-Custom"] == "test"
    assert clients[0].is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize("probability", [True, "0.8", None, -0.1, 1.1, float("nan"), float("inf")])
async def test_invalid_probability_falls_back_once(transport, probability):
    transport[1]["data"]["answers"]["needsQuestion"]["noul"] = probability
    fallback = AsyncMock(return_value={"needsQuestion": {"noul": 0}})
    assert await decision_model.decision_completion("state", QUESTIONS, fallback=fallback) == {
        "needsQuestion": {"noul": 0},
    }
    fallback.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 429, 503])
async def test_http_error_falls_back_without_retry(transport, status):
    transport[2][0] = status
    fallback = AsyncMock(return_value={"needsQuestion": {"noul": 1}})
    await decision_model.decision_completion("state", QUESTIONS, fallback=fallback)
    assert len(transport[0]) == 1 and transport[3][0].is_closed
    fallback.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"code": 1, "data": {"answers": {"needsQuestion": {"noul": 1}}}},
    {"code": False, "data": {"answers": {"needsQuestion": {"noul": 1}}}},
    {"code": 0, "data": {}},
    {"code": 0, "data": {"answers": {}}},
    {"code": 0, "data": {"answers": {"needsQuestion": {"type": "score", "noul": 1}}}},
])
async def test_business_errors_and_missing_answers(transport, payload):
    transport[1].clear()
    transport[1].update(payload)
    assert await decision_model.decision_completion("state", QUESTIONS) is None


@pytest.mark.asyncio
async def test_timeout_and_transport_failure_close_client(transport):
    transport[1]["exception"] = httpx.ReadTimeout("synthetic timeout")
    assert await decision_model.decision_completion("state", QUESTIONS) is None
    assert transport[3][0].is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"api_key": None}, {"enabled": False}, {"provider": "unknown"},
    {"timeout": 0}, {"timeout": 6}, {"enabled": "false"}, {"unknown_setting": True},
])
async def test_unconfigured_disabled_and_invalid_settings_skip_network(transport, change):
    transport[4].update(change)
    fallback = AsyncMock(return_value={"needsQuestion": {"noul": 0}})
    await decision_model.decision_completion("state", QUESTIONS, fallback=fallback)
    assert transport[0] == []
    fallback.assert_awaited_once()


@pytest.mark.asyncio
async def test_jev_body_limit_preserves_full_input_in_fallback(transport):
    state = {"messages": [{"content": "经" * 12000}]}
    fallback = AsyncMock(return_value={"needsQuestion": {"noul": 0}})
    result = await decision_model.decision_completion(state, QUESTIONS, fallback=fallback)
    assert result["needsQuestion"]["noul"] == 0
    assert transport[0] == [] and len(state["messages"][0]["content"]) == 12000
    fallback.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["http://example.test/api", "https://user:key@example.test/api"])
async def test_jev_rejects_unsafe_endpoint_before_network(transport, endpoint):
    transport[4]["endpoint"] = endpoint
    assert await decision_model.decision_completion("state", QUESTIONS) is None
    assert transport[0] == []


@pytest.mark.asyncio
async def test_credentials_are_fresh_and_default_model_is_omitted(transport):
    await decision_model.decision_completion("first", QUESTIONS)
    transport[4]["api_key"] = "second-synthetic-key"
    await decision_model.decision_completion("second", QUESTIONS)
    assert transport[0][0].headers["Authorization"] == "Bearer synthetic-key"
    assert transport[0][1].headers["Authorization"] == "Bearer second-synthetic-key"
    assert "model" not in json.loads(transport[0][0].content)
    assert all(client.is_closed for client in transport[3])


@pytest.mark.asyncio
async def test_deadline_and_cancellation_do_not_retry(transport, monkeypatch):
    provider = SimpleNamespace(decide=AsyncMock(), uses_managed_defaults=False)

    async def blocked(*args):
        await asyncio.Event().wait()

    provider.decide.side_effect = blocked
    monkeypatch.setattr(decision_model, "get_decision_provider", lambda _: provider)
    transport[4]["timeout"] = 0.01
    fallback = AsyncMock(return_value={"needsQuestion": {"noul": 0}})
    await decision_model.decision_completion("state", QUESTIONS, fallback=fallback)
    fallback.assert_awaited_once()
    task = asyncio.create_task(decision_model.decision_completion("state", QUESTIONS, fallback=fallback))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fallback.await_count == 1


@pytest.mark.asyncio
async def test_fallback_failure_propagates(transport):
    transport[4]["enabled"] = False
    fallback = AsyncMock(side_effect=RuntimeError("synthetic general model failure"))
    with pytest.raises(RuntimeError):
        await decision_model.decision_completion("state", QUESTIONS, fallback=fallback)
    fallback.assert_awaited_once()


def test_provider_selection_is_explicit_and_default_is_optional(monkeypatch):
    internal, public = object(), object()
    loaded = []

    def load(name):
        loaded.append(name)
        return {"li": internal, "jev": public}[name]

    monkeypatch.setattr(factory, "_load_provider", load)
    assert factory.get_decision_provider() is internal and loaded == ["li"]
    loaded.clear()
    assert factory.get_decision_provider("jev") is public and loaded == ["jev"]
    internal = None
    loaded.clear()
    assert factory.get_decision_provider() is public and loaded == ["li", "jev"]
    with pytest.raises(DecisionUnavailable):
        factory.get_decision_provider("li")


def test_choice_and_score_contracts():
    questions = {
        "category": {"type": "choice", "criteria": {"one": "first", "other": "other"}},
        "quality": {"type": "score", "criteria": ["low", "medium", "high"]},
    }
    answers = {"category": {"choice": "one", "confidence": 0.9}, "quality": {"score": 1.25}}
    assert validate_answers(questions, answers) == answers
    with pytest.raises(ValueError):
        validate_answers(questions, {**answers, "category": {"choice": "unlisted"}})
    with pytest.raises(ValueError):
        validate_answers(questions, {**answers, "quality": {"score": 3}})


def model_response(text):
    return SimpleNamespace(output=[ResponseOutputMessage(
        id="synthetic", type="message", role="assistant", status="completed",
        content=[ResponseOutputText(type="output_text", text=text, annotations=[])],
    )])


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 503])
@pytest.mark.usefixtures("journal_answers")
async def test_recent_records_reach_dedicated_request_and_fallback(monkeypatch, transport, status):
    from siada.provider import fast_llm
    from siada.services.proactive.journal_prompts import get_journal_decision_instructions

    transport[2][0] = status
    records = [{"id": 3, "content": "之前在准备阅读分享。",
                "create_time": "2026-01-01 10:00:00", "occurred_time": None},
               {"id": 2, "create_time": "2025-12-31 10:00:00", "occurred_time": None,
                "messages": [
                    {"sequence": 1, "role": "user", "content": "有个分享想法。",
                     "created_at": "2025-12-31 10:00:00"},
                    {"sequence": 2, "role": "assistant", "content": "可以先画一个提纲。",
                     "created_at": "2025-12-31 10:00:01"},
                    {"sequence": 3, "role": "user", "content": "我更喜欢从实例开始。",
                     "created_at": "2025-12-31 10:00:02"},
                ]}]
    messages = [{"role": "user", "content": "今天准备好了。"}]
    fallback = AsyncMock(return_value=model_response('{"hasEnoughInformation": false}'))
    monkeypatch.setattr(fast_llm, "fast_completion", fallback)
    assert await configured_model(
        "deciding", messages, "2026-01-02 11:00:00", recent_records=records,
    ) == {"needsQuestion": True}
    body = json.loads(transport[0][0].content)
    instructions = body["questions"]["hasEnoughInformation"]["instructions"]
    assert instructions == get_journal_decision_instructions(records)
    assert instructions.index("## Task") < instructions.index("## Current information")
    assert instructions.index("## Current information") < instructions.index(records[0]["content"])
    background = json.loads(instructions.split("\n\n## Historical reference\n")[1].splitlines()[-1])
    assert background == records
    assert body["questions"]["hasEnoughInformation"]["criteria"] == get_journal_decision_criteria()
    assert body["state"]["messages"] == messages
    assert fallback.await_count == int(status == 503)
    if status == 503:
        assert fallback.await_args.kwargs["system_instructions"].startswith(instructions)
        assert json.loads(fallback.await_args.args[0]) == body["state"]


@pytest.mark.asyncio
@pytest.mark.parametrize("probability,has_enough_information", [
    (0, False), (0.29, False), (0.3, False), (1, False),
    (None, False), (None, True),
])
@pytest.mark.usefixtures("journal_answers")
async def test_journal_provider_and_fallback_use_business_threshold(
    monkeypatch, transport, probability, has_enough_information,
):
    from siada.provider import fast_llm

    if probability is None:
        transport[2][0] = 503
    else:
        transport[1]["data"]["answers"]["hasEnoughInformation"]["noul"] = probability
    fallback = AsyncMock(return_value=model_response(json.dumps({
        "hasEnoughInformation": has_enough_information,
    })))
    monkeypatch.setattr(fast_llm, "fast_completion", fallback)
    messages = [
        {"role": "user", "content": "一次尝试", "created_at": "2026-01-01 10:00:00"},
        {"role": "assistant", "content": "有什么变化？"},
        {"role": "user", "content": "现在更容易理解"},
    ]
    result = await configured_model("deciding", messages, "2026-01-01 11:00:00")
    assert result == {"needsQuestion": (
        probability < 0.3 if probability is not None else not has_enough_information
    )}
    body = json.loads(transport[0][0].content)
    assert body["state"] == {"messages": messages, "current_local_time": "2026-01-01 11:00:00"}
    assert set(body["questions"]) == {"hasEnoughInformation"}
    question = body["questions"]["hasEnoughInformation"]
    assert question["type"] == "noul"
    assert question["criteria"] == get_journal_decision_criteria()
    assert set(question["criteria"]) == {"true", "false"}
    instructions = question["instructions"]
    assert instructions.startswith("# Journal task\n")
    assert instructions.count("# Journal task\n") == 1
    assert "This is a work log." in instructions
    assert "Does this work log contain enough key information?" in instructions
    assert "follow-up" not in instructions
    assert "Stop when" not in instructions
    assert all(item["content"] not in instructions for item in messages)
    assert fallback.await_count == (1 if probability is None else 0)
    if probability is None:
        fallback_instructions = fallback.await_args.kwargs["system_instructions"]
        assert fallback_instructions.startswith(instructions)
        for answer, description in question["criteria"].items():
            assert f"{answer}: {description}" in fallback_instructions
        assert json.loads(fallback.await_args.args[0]) == body["state"]


@pytest.mark.asyncio
async def test_generation_uses_main_model_without_decision(monkeypatch):
    from siada.models.model_run_config import ModelRunConfig

    monkeypatch.setattr(ModelRunConfig, "get_default_config", staticmethod(
        lambda: SimpleNamespace(model_name="synthetic-default", provider="default")))
    dedicated = AsyncMock()
    main = AsyncMock(return_value={"question": "发生了什么变化？"})
    monkeypatch.setattr(decision_model, "decision_completion", dedicated)
    monkeypatch.setattr("siada.services.proactive.journal_followup_agent.run_journal_followup_agent", main)
    monkeypatch.setattr("siada.config.conf_store.get_conf_section", lambda _: {
        "model": "synthetic-main", "provider": "default",
    })
    assert await configured_model("question", [], "2026-01-01 11:00:00") == {
        "question": "发生了什么变化？",
    }
    dedicated.assert_not_called()
    assert main.await_args.kwargs["model"] == "synthetic-main"
    assert main.await_args.args[0] == "question"


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit,installed,expected", [
    ("default", True, "default"), (None, True, "li"), (None, False, "default"),
])
async def test_journal_generation_resolves_default_provider(
    monkeypatch, explicit, installed, expected,
):
    from siada.provider import provider_factory
    from siada.models.model_run_config import ModelRunConfig

    defaults = SimpleNamespace(model_name="synthetic-default", provider="li")
    monkeypatch.setattr(ModelRunConfig, "get_default_config", staticmethod(lambda: defaults))
    config = {"model": "synthetic-main"}
    if explicit:
        config["provider"] = explicit
    monkeypatch.setattr("siada.config.conf_store.get_conf_section", lambda _: config)
    resolutions = []

    def resolve(provider):
        resolutions.append(provider)
        if not installed:
            raise ValueError("Optional provider not installed")
        return object()

    monkeypatch.setattr(provider_factory, "get_provider", resolve)
    output = {"question": "有什么变化？"}
    main = AsyncMock(return_value=output)
    monkeypatch.setattr("siada.services.proactive.journal_followup_agent.run_journal_followup_agent", main)
    assert await configured_model("question", [], "2026-01-01 11:00:00") == output
    assert main.await_args.kwargs["provider"] == expected
    assert main.await_args.kwargs["model"] == "synthetic-main"
    assert main.await_args.args[0] == "question"
    assert resolutions == ([] if explicit else ["li"])


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_key", [False, True])
@pytest.mark.usefixtures("journal_answers")
async def test_real_journal_admission_with_jev_or_general_fallback(tmp_path, monkeypatch, transport, missing_key):
    from siada.agent_hub.proactive.web.services import ProactiveWebServices
    from siada.config import conf_store
    from siada.config.desktop_settings import save_settings
    from siada.services.proactive.business_services import journal

    monkeypatch.setattr(conf_store, "SIADA_HOME", tmp_path)
    save_settings({"journal.followup_before_save": True})
    transport[1]["data"]["answers"]["hasEnoughInformation"]["noul"] = 0.9
    if missing_key:
        transport[4]["api_key"] = None
    general = AsyncMock(side_effect=lambda stage, *_, recent_records=None: {
        "deciding": {"hasEnoughInformation": True},
        "time": {"occurred_time": None},
    }[stage])
    monkeypatch.setattr(journal, "_general_model", general)
    services = ProactiveWebServices(tmp_path)
    await services.initialize()
    services.start()
    try:
        body = journal.CreateNote(requestId="synthetic-admission", content="保留完整原话。")
        receipt = await services.journal.create(body)
        stored = await services.runtime.call(services.runtime.storage.get, "entries", receipt["entry"]["id"])
        assert stored["content"] == body.content and stored["record_type"] == "raw"
        assert receipt["needsQuestion"] is False
        assert await services.journal.create(body) == receipt
        assert sum(call.args[0] == "deciding" for call in general.await_args_list) == int(missing_key)
        assert len(transport[0]) == int(not missing_key)
    finally:
        await services.close()


def test_real_public_tree_imports_and_journal_falls_back_without_internal(tmp_path):
    source = Path(__file__).resolve().parents[2] / "siada"
    shutil.copytree(source, tmp_path / "siada", ignore=shutil.ignore_patterns("internal", "__pycache__"))
    script = """
import asyncio
from pathlib import Path
import siada
from siada.provider import decision_model
from siada.provider.decision.factory import get_decision_provider
from siada.services.proactive.business_services import journal
assert not (Path(siada.__file__).parent / 'internal').exists()
assert type(get_decision_provider()).__name__ == 'JevDecisionProvider'
decision_model.get_conf_section = lambda _: {}
calls = []
async def general(stage, messages, current_time, *, recent_records=None):
    calls.append(stage)
    return {'hasEnoughInformation': False}
journal._general_model = general
assert asyncio.run(journal.configured_model('deciding', [], '2026-01-01 10:00:00')) == {'needsQuestion': True}
assert calls == ['deciding']
print('public import and journal fallback passed')
"""
    result = subprocess.run([sys.executable, "-c", script], cwd=tmp_path,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "public import and journal fallback passed" in result.stdout


@pytest.mark.asyncio
@pytest.mark.usefixtures("journal_answers")
async def test_success_logs_http_attempt_result_and_elapsed_time(transport, decision_logs):
    result = await configured_model("deciding", [{"role": "user", "content": "合成经历"}],
                                    "2026-01-01 10:00:00")
    assert result["needsQuestion"] is True
    messages = [record.getMessage() for record in decision_logs.records]
    assert any("provider_selected" in text and "provider=JevDecisionProvider" in text for text in messages)
    assert any("request_started" in text for text in messages)
    assert any("request_finished" in text and "http_status=200" in text for text in messages)
    assert any("completed" in text and "source=dedicated" in text and "elapsed_ms=" in text for text in messages)
    assert any("journal_result" in text and "needs_question=true" in text for text in messages)
    assert not any("fallback_started" in text for text in messages)
    ids = {re.search(r"\bid=([^\s]+)", text).group(1) for text in messages}
    assert len(ids) == 1 and "-" not in ids
    assert get_decision_log_id() == "-"


@pytest.mark.asyncio
@pytest.mark.parametrize("change,reason,attempted", [
    ({"enabled": False}, "disabled", False),
    ({"api_key": None}, "missing_credentials", False),
    ({"provider": "unknown"}, "unknown_provider", False),
    ({"timeout": 0}, "invalid_config", False),
    ({}, "http_error", True),
])
async def test_logs_distinguish_network_attempt_from_fallback(
    transport, decision_logs, monkeypatch, change, reason, attempted,
):
    from siada.services.proactive.business_services import journal

    transport[4].update(change)
    transport[2][0] = 503
    monkeypatch.setattr(journal, "_general_model", AsyncMock(return_value={"hasEnoughInformation": True}))
    assert await configured_model("deciding", [], "2026-01-01 10:00:00") == {"needsQuestion": False}
    messages = [record.getMessage() for record in decision_logs.records]
    assert any("fallback_started" in text and f"reason={reason}" in text for text in messages)
    assert any("completed" in text and "source=general" in text and "fallback_elapsed_ms=" in text for text in messages)
    assert any("journal_result" in text and "source=general" in text and "needs_question=false" in text for text in messages)
    assert any("request_started" in text for text in messages) == attempted


@pytest.mark.asyncio
async def test_log_privacy_on_provider_and_fallback_failure(transport, decision_logs):
    private = "synthetic-private-body-and-key"
    transport[4].update(api_key=private, endpoint=f"https://example.test/{private}")
    transport[1]["exception"] = httpx.ReadTimeout(private)
    fallback = AsyncMock(side_effect=RuntimeError(private))
    with pytest.raises(RuntimeError):
        await decision_model.decision_completion(private, QUESTIONS, fallback=fallback)
    messages = [record.getMessage() for record in decision_logs.records]
    assert private not in "\n".join(messages)
    assert any("provider_failed" in text and "reason=timeout" in text for text in messages)
    assert any("fallback_failed" in text and "error_type=RuntimeError" in text for text in messages)
    assert not any("completed" in text for text in messages)
    assert get_decision_log_id() == "-"


@pytest.mark.asyncio
@pytest.mark.usefixtures("journal_answers")
async def test_concurrent_log_ids_do_not_mix(transport, decision_logs):
    await asyncio.gather(
        configured_model("deciding", [], "2026-01-01 10:00:00"),
        configured_model("deciding", [], "2026-01-01 10:00:00"),
    )
    messages = [record.getMessage() for record in decision_logs.records]
    starts = {re.search(r"\bid=([^\s]+)", text).group(1)
              for text in messages if "[decision] started " in text}
    assert len(starts) == 2
    for decision_id in starts:
        grouped = [text for text in messages if f"id={decision_id}" in text]
        assert sum("request_started" in text for text in grouped) == 1
        assert sum("journal_result" in text for text in grouped) == 1
    assert get_decision_log_id() == "-"


@pytest.mark.asyncio
async def test_cancelled_decision_logs_and_cleans_scope(transport, decision_logs, monkeypatch):
    ready = asyncio.Event()

    async def blocked(*args):
        ready.set()
        await asyncio.Event().wait()

    provider = SimpleNamespace(decide=blocked, uses_managed_defaults=False)
    monkeypatch.setattr(decision_model, "get_decision_provider", lambda _: provider)
    fallback = AsyncMock()
    task = asyncio.create_task(decision_model.decision_completion("state", QUESTIONS, fallback=fallback))
    await ready.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    messages = [record.getMessage() for record in decision_logs.records]
    assert any("cancelled" in text and "elapsed_ms=" in text for text in messages)
    assert not any("completed" in text for text in messages)
    fallback.assert_not_called()
    assert get_decision_log_id() == "-"