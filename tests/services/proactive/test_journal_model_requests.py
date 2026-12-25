"""Journal tasks reach the real SDK request body with system instructions."""

import asyncio
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import pytest_asyncio
from openai import AsyncOpenAI
from openai.types.responses import ResponseOutputMessage, ResponseOutputText

from siada.config import conf_store
from siada.config.desktop_settings import save_settings
from siada.models.model_run_config import ModelRunConfig
from siada.provider import decision_model, fast_llm, one_shot, provider_factory
from siada.provider.default.responses_transport import DefaultResponsesTransport
from siada.provider.responses.responses_model import ResponsesModel
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.services.proactive.business_services.journal import Answer, CreateNote
from siada.services.proactive.journal_prompts import (
    get_journal_decision_criteria, get_journal_followup_agent_instructions, get_journal_image_instruction,
    journal_system_instructions,
)
from siada.services.proactive import production_references
from siada.services.proactive.models import ProactiveError

read_cli_memory = production_references.memory_references
PNG_DATA_URL = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
    "/x8AAwMCAO+aT1sAAAAASUVORK5CYII="
)


@pytest_asyncio.fixture
async def journal_services(tmp_path):
    services = ProactiveWebServices(tmp_path)
    await services.initialize()
    services.start()
    try:
        yield services
    finally:
        await services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("stage", "feedback"), [
    ("deciding", None),
    ("time", None),
    ("summary", None),
    ("question", "question"),
    ("question", "summarize"),
    ("question", "search"),
    ("question", "search_then_summarize"),
    ("question", "interrupted"),
    ("question", "memory_disabled"),
])
@pytest.mark.parametrize("with_history", [False, True])
@pytest.mark.parametrize("with_images", [False, True])
async def test_journal_system_prefix_reaches_responses_wire_body(
    monkeypatch, journal_services, stage, feedback, with_history, with_images, tmp_path,
):
    from functools import partial

    from siada.services.memory import memory_store
    from siada.tools.memory import memory_tool

    (tmp_path / "USER.md").write_text("synthetic preference", encoding="utf-8")
    (tmp_path / "MEMORY.md").write_text("synthetic fact", encoding="utf-8")
    monkeypatch.setattr(memory_store, "MemoryStore", partial(memory_store.MemoryStore, memory_dir=tmp_path))
    monkeypatch.setattr(production_references, "memory_references", read_cli_memory)
    memory_enabled = feedback != "memory_disabled"
    use_search = feedback in {"search", "search_then_summarize"}
    memory = {"user": ["synthetic preference"], "memory": ["synthetic fact"]} if memory_enabled else {}
    search = AsyncMock(return_value="synthetic search result")
    monkeypatch.setattr(memory_tool, "_search_memory_impl_v2", search)
    preview_delivered = asyncio.Event()
    requests = []
    outputs = {
        "deciding": {"hasEnoughInformation": True},
        "question": {"question": "有什么变化？"},
        "time": {"occurred_time": None},
        "summary": {"content": "理解更清楚。", "occurred_time": None},
    }
    messages = [{"role": "user", "content": "今天读了一章。",
                 "created_at": "2026-01-02 10:00:00"}]
    expected_messages = messages
    if with_images:
        expected_messages = [{**messages[0], "image_numbers": [1]}]
        messages[0]["images"] = [PNG_DATA_URL]
    current_time = "2026-01-02 11:00:00"
    services = journal_services
    records = []
    if with_history:
        for index in range(35):
            storage = services.runtime.storage
            values = {
                "content": f"历史记录 {index}。\n保留完整内容。",
                "create_time": f"2026-01-01 10:00:{index:02d}",
                # Recency uses creation time, regardless of event time.
                "occurred_time": f"2025-12-01 10:00:{34 - index:02d}",
            }
            dialogue = []
            if index % 3:
                session_id = str(uuid.uuid4())
                turns = [("user", f"原始想法 {index}。\n保留原话。")]
                if index % 3 == 1:
                    turns.extend([
                        ("assistant", "想先验证哪部分？"),
                        ("user", "先验证交互。"),
                        ("assistant", "可以先画一个简单原型。"),
                        ("user", "我更习惯直接写代码。"),
                    ])
                for sequence, (role, content) in enumerate(turns, 1):
                    dialogue.append(await services.runtime.call(
                        storage.append_recording, session_id, role, content, sequence,
                    ))
                snapshot = await services.runtime.call(storage.snapshot_recording, session_id)
                values.update(record_type="organized", recording_session_path=str(snapshot))
                # Later live-session messages must not leak into the saved log's history.
                await services.runtime.call(
                    storage.append_recording, session_id, "user", "后续未整理的消息", len(turns) + 1,
                )
            entry = await services.runtime.call(storage.create, "entries", values)
            record = {key: entry[key] for key in ("id", "create_time", "occurred_time")}
            if index % 3 == 1:
                record["messages"] = dialogue
            else:
                record["content"] = entry["content"]
            records.append(record)
            if index % 3:
                await services.runtime.call(storage.release_snapshot, snapshot)
    recent_records = list(reversed(records))[:20] if stage in {"deciding", "question"} else None
    monkeypatch.setattr("siada.services.proactive.business_services.journal.now", lambda: current_time)

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        # Model the instruction-field admission boundary before generating output.
        if stage == "question":
            expected_instructions = get_journal_followup_agent_instructions(
                stage, recent_records, memory, search_enabled=memory_enabled,
            )
            expected_tools = ["summarize_note"]
            if memory_enabled and len(requests) == 1:
                expected_tools.append("search_memory")
            assert [tool["name"] for tool in body["tools"]] == expected_tools
            assert set(body["tools"][0]["parameters"]["properties"]) == {"content", "occurred_time"}
        else:
            expected_instructions = journal_system_instructions(stage, recent_records)
        if with_images:
            expected_instructions += "\n" + get_journal_image_instruction()
        assert body["instructions"] == expected_instructions
        if stage == "summary":
            assert [tool["name"] for tool in body["tools"]] == ["summarize_note"]
            assert body["tool_choice"] == {"type": "function", "name": "summarize_note"}
            assert "synthetic preference" not in body["instructions"]
            assert "synthetic fact" not in body["instructions"]
            assert "synthetic search result" not in request.content.decode()
        assert body["instructions"].startswith("# Journal task\n")
        assert body["instructions"].count("# Journal task\n") == 1
        if stage == "deciding":
            for answer, description in get_journal_decision_criteria().items():
                assert f"{answer}: {description}" in body["instructions"]
        if stage in {"deciding", "question"}:
            background = (
                body["instructions"].split("\n\n## Historical reference\n")[1]
                .split("\n\n## ")[0].splitlines()[-1]
            )
            assert json.loads(background) == recent_records
            assert len(recent_records) == (20 if with_history else 0)
            if with_history:
                assert [record["id"] for record in recent_records] == list(range(35, 15, -1))
                for record in recent_records:
                    if "messages" in record:
                        assert "content" not in record
                        assert [item["role"] for item in record["messages"]] == [
                            "user", "assistant", "user", "assistant", "user",
                        ]
                assert "后续未整理的消息" not in body["instructions"]
                assert "recording_session_path" not in body["instructions"]
        else:
            assert "## Historical reference" not in body["instructions"]
            assert "tags" not in body["instructions"]
            assert "occurred_time" in body["instructions"]
        model_input = body["input"]
        if isinstance(model_input, list):
            if use_search and len(requests) == 2:
                assert any(
                    item.get("type") == "function_call_output"
                    and item["output"] == "synthetic search result"
                    for item in model_input
                )
            model_input = model_input[0]["content"]
        if with_images:
            text, image = model_input
            assert text["type"] == "input_text"
            assert image == {"type": "input_image", "image_url": PNG_DATA_URL, "detail": "auto"}
            model_input = text["text"]
        assert json.loads(model_input) == {
            "messages": expected_messages, "current_local_time": current_time,
        }
        response = {
            "id": "resp_synthetic", "created_at": 1, "object": "response",
            "model": "gpt-5.4", "status": "completed", "parallel_tool_calls": False,
            "tool_choice": "auto", "tools": [],
            "output": [{
                "id": "msg_synthetic", "type": "message", "role": "assistant",
                "status": "completed", "content": [{
                    "type": "output_text", "annotations": [],
                    "text": outputs[stage]["question"] if stage == "question" else json.dumps(outputs[stage]),
                }],
            }],
        }
        summarize = feedback == "summarize" or (feedback == "search_then_summarize" and len(requests) == 2)
        if stage == "summary" or summarize:
            response["output"] = [{
                "type": "function_call", "id": "fc_summary", "call_id": "call_summary",
                "name": "summarize_note", "arguments": json.dumps(outputs["summary"]),
            }]
        if use_search and len(requests) == 1:
            response["output"] = [{
                "type": "function_call", "id": "fc_synthetic", "call_id": "call_synthetic",
                "name": "search_memory", "arguments": json.dumps({"query": "阅读方法"}),
            }]
        if stage == "question":
            assert body["stream"] is True
        if not body.get("stream"):
            return httpx.Response(200, json=response)
        events = []
        if stage == "question":
            item = response["output"][0]
            events.append({"type": "response.created", "response": response})
            events.append({"type": "response.output_item.added", "output_index": 0, "item": item})
            if item["type"] == "message":
                for delta in ("有什么", "变化？"):
                    events.append({
                        "type": "response.output_text.delta", "delta": delta, "logprobs": [],
                        "item_id": item["id"], "output_index": 0, "content_index": 0,
                    })
            events.append({"type": "response.output_item.done", "output_index": 0, "item": item})
        if feedback == "interrupted":
            events = events[:3]
        else:
            events.append({"type": "response.completed", "response": response})
        sse = "".join(
            f"data: {json.dumps(event | {'sequence_number': index})}\n\n"
            for index, event in enumerate(events)
        )
        if feedback == "interrupted":
            class InterruptedStream(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield sse.encode()
                    await asyncio.wait_for(preview_delivered.wait(), timeout=2)
                    yield b"data: [DONE]\n\n"

            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=InterruptedStream(),
            )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            content=sse + "data: [DONE]\n\n",
        )

    monkeypatch.setattr(ModelRunConfig, "get_default_config", staticmethod(
        lambda: SimpleNamespace(model_name="gpt-5.4", provider="default")))
    sections = {
        "decision_model_config": {"enabled": False},
        "memory": {"enabled": memory_enabled},
        "llm_config": {"model": "gpt-5.4", "provider": "default"},
    }
    monkeypatch.setattr("siada.config.conf_store.get_conf_section", sections.__getitem__)
    monkeypatch.setattr(decision_model, "get_conf_section", lambda _: {"enabled": False})
    decision = AsyncMock(wraps=decision_model.decision_completion)
    monkeypatch.setattr(decision_model, "decision_completion", decision)
    monkeypatch.setattr(fast_llm, "_get_fast_model_and_provider",
                        lambda: ("gpt-5.4", "default", {}))
    async with AsyncOpenAI(
        api_key="synthetic-key", base_url="https://responses.example/v1", max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    ) as client:
        transport = DefaultResponsesTransport()
        monkeypatch.setattr(transport, "_get_client", lambda: client)
        model = ResponsesModel(model="gpt-5.4", transport=transport)
        provider = SimpleNamespace(get_model=Mock(return_value=model))
        monkeypatch.setattr(one_shot, "get_provider", lambda _: provider)
        monkeypatch.setattr(provider_factory, "get_provider", lambda _: provider)
        expected = {"needsQuestion": False} if stage == "deciding" else outputs[stage]
        if feedback in {"summarize", "search_then_summarize"}:
            expected = outputs["summary"]
        previews = []
        if feedback == "interrupted":
            def receive_preview(text):
                previews.append(text)
                preview_delivered.set()

            with pytest.raises(ProactiveError, match="模型处理未完成"):
                await services.journal.call_model(stage, messages, on_question_preview=receive_preview)
            assert previews == ["有什么"]
        else:
            assert await services.journal.call_model(stage, messages, on_question_preview=previews.append) == expected
            assert previews == (["有什么", "有什么变化？"] if "question" in expected else [])
    assert len(requests) == (2 if use_search else 1)
    if stage == "deciding" and not with_images:
        decision.assert_awaited_once()
    else:
        decision.assert_not_called()
    if use_search:
        search.assert_awaited_once()
        assert search.await_args.args[1:] == ("阅读方法", "brief")
    else:
        search.assert_not_awaited()


@pytest.mark.asyncio
async def test_new_note_and_answer_refresh_background_without_persisting_it(
    monkeypatch, journal_services, tmp_path,
):
    services = journal_services
    calls = []
    question_count = 0
    monkeypatch.setattr(conf_store, "SIADA_HOME", tmp_path)
    save_settings({"journal.followup_before_save": True})
    monkeypatch.setattr(decision_model, "get_conf_section", lambda _: {"enabled": False})
    monkeypatch.setattr("siada.config.conf_store.get_conf_section",
                        lambda _: {"model": "gpt-5.4", "provider": "default"})

    async def respond(prompt, *, system_instructions, **kwargs):
        nonlocal question_count
        calls.append((system_instructions, json.loads(prompt)))
        if "hasEnoughInformation (a boolean)" in system_instructions:
            output = {"hasEnoughInformation": False}
        else:
            question_count += 1
            output = {"question": f"第{question_count}次具体有什么变化？"}
        return SimpleNamespace(output=[ResponseOutputMessage(
            id="synthetic", type="message", role="assistant", status="completed",
            content=[ResponseOutputText(type="output_text", text=json.dumps(output), annotations=[])],
        )])

    monkeypatch.setattr(fast_llm, "fast_completion", respond)
    async def agent(stage, messages, current_time, *, recent_records, **kwargs):
        from siada.services.proactive.journal_prompts import journal_input

        response = await respond(journal_input(messages, current_time), system_instructions=(
            get_journal_followup_agent_instructions(stage, recent_records, {}, search_enabled=False)
        ))
        return json.loads(one_shot.extract_response_text(response))

    monkeypatch.setattr("siada.services.proactive.journal_followup_agent.run_journal_followup_agent", agent)
    first = await services.runtime.call(services.runtime.storage.create, "entries", {"content": "之前在阅读。"})
    receipt = await services.journal.create(CreateNote(requestId="with-history", content="今天有了变化。"))

    async def awaiting(sequence):
        async with asyncio.timeout(3):
            while True:
                run = await services.runtime.call(services.journal.snapshot, receipt["runId"])
                if run["status"] == "awaiting" and run["inputSequence"] == sequence:
                    return run
                await asyncio.sleep(0.01)

    pending = await awaiting(1)
    second = await services.runtime.call(services.runtime.storage.create, "entries", {"content": "后来尝试了朗读。"})
    await services.journal.command(receipt["runId"], Answer(
        requestId="history-answer", interactionId=pending["question"]["interactionId"],
        inputSequence=pending["inputSequence"], answer="感觉更容易理解了。",
    ), "answer")
    pending = await awaiting(2)
    assert len(calls) == 3
    for index, (instructions, state) in enumerate(calls):
        background = json.loads(
            instructions.split("\n\n## Historical reference\n")[1]
            .split("\n\n## ")[0].splitlines()[-1]
        )
        assert [record["id"] for record in background] == (
            [first["id"]] if index < 2 else [second["id"], first["id"]]
        )
        assert all(record["content"] not in str(state["messages"]) for record in background)
    path = services.runtime.storage.files.session_path(
        services.runtime.storage.run(receipt["runId"])["input"]["sessionId"]
    )
    saved = services.runtime.storage.read_recording(path)
    assert saved == pending["messages"]
    assert [item["role"] for item in saved] == ["user", "assistant", "user", "assistant"]
    assert all(first["content"] not in item["content"] and second["content"] not in item["content"] for item in saved)