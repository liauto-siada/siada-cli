"""Shared-label persistence, migration and real production SDK tool flows."""

import asyncio
import json
from threading import Event

import pytest

from tests.services.proactive.legacy_runtime import sqlite_fixture
from agents import ModelResponse
from agents.usage import Usage
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText

from siada.services.proactive.db import database as schema
from siada.services.proactive.application_database import ApplicationDatabase
from siada.services.proactive.models import ProactiveError
from siada.services.proactive.production_agent import run_production_agent
from siada.services.proactive.runtime import ProactiveRunRuntime
from siada.services.proactive.storage import ProactiveStorage
from siada.services.proactive.tags import TagService
from tests.services.proactive.test_production_agent import DatabaseModel, Provider
from tests.services.proactive.test_production import engine, ready, content, settled


@pytest.fixture
def store(tmp_path):
    storage = ProactiveStorage(tmp_path)
    storage.initialize()
    return storage


def test_many_to_many_rename_and_cleanup_preserve_independent_owners(store):
    tags = TagService(store)
    first = tags.execute({"operation": "create", "name": " 阅读 "})["tag"]
    second = tags.execute({"operation": "create", "name": "成长"})["tag"]
    topic = store.create("topics", {"name": "理解与表达"})
    goal = store.create("goals", {"title": "读书习惯", "category": "个人"})
    entry = store.create("entries", {"content": "试着复述读过的书。", "tags": ["旧记录标签"]})
    store.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": entry["id"]})
    store.relate({"application_type": "goal", "application_id": goal["id"], "entry_id": entry["id"]},
                 expected_versions={("goals", goal["id"]): goal["row_version"]})
    goal = store.get("goals", goal["id"])
    for kind, obj in (("topic", topic), ("goal", goal)):
        for tag in (first, second):
            request = {"operation": "link", "tag_id": tag["id"],
                       "application_type": kind, "application_id": obj["id"]}
            saved = tags.execute(request)
            assert tags.execute(request) == saved
    assert {item["application_type"] for item in tags.execute(
        {"operation": "applications", "id": first["id"]})["items"]} == {"topic", "goal"}
    renamed = tags.execute({"operation": "update", "id": first["id"],
                           "expected_name": "阅读", "name": "学习"})["tag"]
    assert renamed["id"] == first["id"] and renamed["create_time"] == first["create_time"]
    assert len(tags.execute({"operation": "list"})["items"]) == 2
    with pytest.raises(ProactiveError) as error:
        tags.execute({"operation": "update", "id": first["id"], "expected_name": "阅读", "name": "其他"})
    assert error.value.code == "tag_conflict"
    assert store.get("entries", entry["id"]) == entry
    assert store.get("goals", goal["id"]) == goal
    with store.transaction() as db:
        db.write("DELETE FROM topics WHERE id=?", (topic["id"],))
        assert db.scalar("SELECT count(*) FROM application_tag_relations") == 2
        db.write("DELETE FROM tags WHERE id=?", (first["id"],))
        assert db.scalar("SELECT count(*) FROM application_tag_relations") == 1
        db.write("DELETE FROM goals WHERE id=?", (goal["id"],))
        assert db.scalar("SELECT count(*) FROM application_tag_relations") == 0
    assert tags.execute({"operation": "list"})["items"][0]["id"] == second["id"]


@pytest.mark.parametrize("name", [" 阅读 ", "Creative work", "التعلم", "日本語学習", "Réflexion"])
def test_multilingual_tag_names_are_trimmed_and_blank_names_rejected(store, name):
    service = TagService(store)
    tag = service.execute({"operation": "create", "name": name})["tag"]
    assert tag["name"] == name.strip()
    tag = service.execute({"operation": "update", "id": tag["id"],
                           "expected_name": tag["name"], "name": f" {name.strip()} "})["tag"]
    for blank in (" ", "\n\t"):
        with pytest.raises(ProactiveError):
            service.execute({"operation": "create", "name": blank})
        with pytest.raises(ProactiveError):
            service.execute({"operation": "update", "id": tag["id"],
                             "expected_name": tag["name"], "name": blank})
    assert service.execute({"operation": "list"})["items"] == [tag]


def test_complete_inventory_and_unlink_preserve_other_assignments(store):
    service = TagService(store)
    with sqlite_fixture(store) as db:
        db.executemany("INSERT INTO tags(name,create_time,updated_at) VALUES(?,?,?)",
                       [(f"标签{i}", "2026-11-01 00:00:00", "2026-11-01 00:00:00") for i in range(205)])
    inventory = service.execute({"operation": "list"})["items"]
    assert len(inventory) == 205 and len({tag["id"] for tag in inventory}) == 205
    topic = store.create("topics", {"name": "完整目录"})
    for tag_id in (1, 2):
        service.execute({"operation": "link", "tag_id": tag_id,
                         "application_type": "topic", "application_id": topic["id"]})
    request = {"operation": "unlink", "tag_id": 1, "application_type": "topic", "application_id": topic["id"]}
    assert service.execute(request) == service.execute(request) == {"unlinked": True}
    assert service.execute({"operation": "applications", "id": 1})["items"] == []
    assert len(service.execute({"operation": "applications", "id": 2})["items"]) == 1


@pytest.mark.parametrize("kind", ["entry", "review", "todo", "topic"])
def test_invalid_or_missing_targets_rejected(store, kind):
    service = TagService(store)
    tag = service.execute({"operation": "create", "name": "学习"})["tag"]
    with pytest.raises(ProactiveError):
        service.execute({"operation": "link", "tag_id": tag["id"],
                         "application_type": kind, "application_id": 999})
    with pytest.raises(ProactiveError):
        with store.transaction() as db:
            db.write("""INSERT INTO application_tag_relations
                (tag_id,application_type,application_id,create_time) VALUES(?,?,999,?)""",
                (tag["id"], kind, tag["create_time"]))
    assert service.execute({"operation": "applications", "id": tag["id"]})["items"] == []


def legacy_v14(store):
    with sqlite_fixture(store) as db:
        for name in ("tag_target_insert", "tag_target_update", "delete_topic_tags", "delete_goal_tags"):
            db.execute(f"DROP TRIGGER {name}")
        db.execute("DROP TABLE application_tag_relations")
        db.execute("DROP TABLE tags")
        db.execute("PRAGMA user_version=14")


def test_populated_v14_upgrade_and_repeated_initialization(store):
    topic = store.create("topics", {"name": "保留主题"})
    goal = store.create("goals", {"title": "保留目标"})
    entry = store.create("entries", {"content": "保留记录", "tags": ["历史"]})
    relation = store.relate({"application_type": "topic", "application_id": topic["id"],
                            "entry_id": entry["id"]})
    legacy_v14(store)
    store.initialize()
    store.initialize()
    assert store.get("topics", topic["id"]) == topic
    assert store.get("goals", goal["id"]) == goal
    assert store.get("entries", entry["id"]) == entry
    assert store.get("application_entry_relations", relation["id"]) == relation
    assert TagService(store).execute({"operation": "list"}) == {"items": []}
    with store.transaction(write=False) as db:
        assert db.scalar("PRAGMA user_version") == schema.SCHEMA_VERSION
        assert not db.all("PRAGMA foreign_key_check")


def test_upgrade_failure_rolls_back_tables_and_version(store, monkeypatch):
    legacy_v14(store)
    real_install = schema._application_tags
    def fail(db):
        real_install(db)
        raise RuntimeError("injected migration failure")
    monkeypatch.setattr(schema, "_application_tags", fail)
    with pytest.raises(RuntimeError):
        store.initialize()
    with store.transaction(write=False) as db:
        assert db.scalar("PRAGMA user_version") == 14
        assert db.all("SELECT name FROM sqlite_master WHERE name IN ('tags','application_tag_relations')") == []
    monkeypatch.setattr(schema, "_application_tags", real_install)
    store.initialize()


@pytest.mark.asyncio
async def test_inventory_guard_query_and_cancelled_link_receipt(tmp_path, monkeypatch):
    runtime = ProactiveRunRuntime(ProactiveStorage(tmp_path))
    await runtime.initialize()
    runtime.start()
    database = ApplicationDatabase(runtime, {"application_type": "topic"}, {})
    try:
        with pytest.raises(ProactiveError) as error:
            await database.tags({"operation": "create", "name": "阅读"})
        assert error.value.code == "tag_inventory_required"
        assert await database.tags({"operation": "list"}) == {"items": []}
        tag = (await database.tags({"operation": "create", "name": "阅读"}))["tag"]
        topic = runtime.storage.create("topics", {"name": "理解"})
        assert (await database({"operation": "query", "sql": "SELECT * FROM tags"}))["rows"] == [tag]
        entered, release = Event(), Event()
        real_execute = database.tags.service.execute
        def delayed(request):
            entered.set()
            assert release.wait(5)
            return real_execute(request)
        monkeypatch.setattr(database.tags.service, "execute", delayed)
        operation = asyncio.create_task(database.tags({
            "operation": "link", "tag_id": tag["id"],
            "application_type": "topic", "application_id": topic["id"]}))
        assert await asyncio.to_thread(entered.wait, 5)
        operation.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await operation
        assert database.result["topicIds"] == [topic["id"]]
        await runtime.call(database.tags.validate, "topic")
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["topic", "goal"])
@pytest.mark.parametrize("existing", [False, True])
async def test_real_sdk_generates_then_lists_reuses_or_creates_and_links(tmp_path, monkeypatch, kind, existing):
    from siada.provider import provider_factory
    from siada.services.proactive.journal_prompts import goal_task, topic_task
    runtime = ProactiveRunRuntime(ProactiveStorage(tmp_path))
    await runtime.initialize()
    runtime.start()
    label = TagService(runtime.storage)
    if existing:
        label.execute({"operation": "create", "name": "学习"})
    task = {"application_type": kind, "instructions": topic_task() if kind == "topic" else goal_task(),
            "reference": {}, "work_dir": str(runtime.storage.root)}
    database = ApplicationDatabase(runtime, task, {})
    table = "topics" if kind == "topic" else "goals"

    class TaggingModel(DatabaseModel):
        async def get_response(self, *args, **kwargs):
            phase = len(self.inputs)
            self.inputs.append(kwargs["input"])
            assert "Tag generated topics and goals" in kwargs["system_instructions"]
            requests = [
                ("application_database", {"operation": "insert", "table": table,
                 "values": {"name": "阅读理解"} if kind == "topic" else {"title": "形成读书习惯"}}),
                ("application_tags", {"operation": "list"}),
            ]
            if not existing:
                requests.append(("application_tags", {"operation": "create", "name": "学习"}))
            requests.append(("application_tags", {"operation": "link", "tag_id": 1,
                                                   "application_type": kind, "application_id": 1}))
            if phase < len(requests):
                if phase == 1:
                    assert runtime.storage.get(table, 1)
                name, request = requests[phase]
                output = [ResponseFunctionToolCall(type="function_call", name=name, call_id=f"tag-{phase}",
                          arguments=json.dumps({"request_json": json.dumps(request)}))]
            else:
                output = [ResponseOutputMessage(type="message", id="done", status="completed", role="assistant",
                          content=[ResponseOutputText(type="output_text", text="已完成", annotations=[])])]
            return ModelResponse(output=output, usage=Usage(), response_id=f"tagging-{phase}")

    model = TaggingModel()
    monkeypatch.setattr(provider_factory, "get_provider", lambda _: Provider(model))
    monkeypatch.setattr("siada.config.conf_store.get_conf_section", lambda _: {"model": "gpt-5.4"})
    try:
        task["storage"] = await runtime.call(database.description)
        result = await run_production_agent(task, {}, database)
        assert result["topicIds" if kind == "topic" else "goalIds"] == [1]
        assert len(label.execute({"operation": "list"})["items"]) == 1
        assert label.execute({"operation": "applications", "id": 1})["items"][0]["application_type"] == kind
        assert len(model.inputs) == (4 if existing else 5)
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_new_application_without_tagging_rejected_after_later_update(tmp_path, monkeypatch):
    from siada.provider import provider_factory
    from siada.services.proactive.journal_prompts import topic_task
    runtime = ProactiveRunRuntime(ProactiveStorage(tmp_path))
    await runtime.initialize()
    runtime.start()
    task = {"application_type": "topic", "reference": {}, "instructions": topic_task(),
            "work_dir": str(runtime.storage.root)}
    database = ApplicationDatabase(runtime, task, {})
    monkeypatch.setattr(provider_factory, "get_provider", lambda _: Provider(DatabaseModel()))
    monkeypatch.setattr("siada.config.conf_store.get_conf_section", lambda _: {"model": "gpt-5.4"})
    try:
        task["storage"] = await runtime.call(database.description)
        with pytest.raises(ProactiveError) as error:
            await run_production_agent(task, {}, database)
        assert error.value.code == "application_tag_required"
        topic_id = database.result["topicIds"][0]
        await database({"operation": "update", "table": "topics", "id": topic_id,
                        "values": {"name": "更新后的新主题"}})
        with pytest.raises(ProactiveError):
            database.tags.validate("topic")
        assert runtime.storage.get("topics", topic_id)
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_engine_retry_tags_previously_saved_application_without_regenerating(engine, monkeypatch):
    from siada.provider import provider_factory
    from siada.services.proactive.production import TopicStrategy
    engine.strategies = {"TopicStrategy": TopicStrategy()}
    engine.agent = run_production_agent
    model = DatabaseModel()
    monkeypatch.setattr(provider_factory, "get_provider", lambda _: Provider(model))
    monkeypatch.setattr("siada.config.conf_store.get_conf_section",
                        lambda _: {"model": "gpt-5.4", "enabled": False})
    entry = ready(engine, "阅读笔记帮助我理解同一问题。")
    run_ids = await engine.trigger("record_persisted", content([entry]))
    first = (await settled(engine, run_ids))[0]
    assert first["status"] == "failed" and first["error"] == "application_tag_required"
    topic_id = first["result"]["topicIds"][0]
    assert first["input"]["task"]["tagging_application_ids"] == [topic_id]

    class RepairModel(DatabaseModel):
        async def get_response(self, *args, **kwargs):
            phase = len(self.inputs)
            self.inputs.append(kwargs["input"])
            requests = [{"operation": "list"}, {"operation": "create", "name": "学习"},
                        {"operation": "link", "tag_id": 1, "application_type": "topic",
                         "application_id": topic_id}]
            if phase < len(requests):
                output = [ResponseFunctionToolCall(type="function_call", name="application_tags",
                          call_id=f"repair-{phase}",
                          arguments=json.dumps({"request_json": json.dumps(requests[phase])}))]
            else:
                output = [ResponseOutputMessage(type="message", id="done", status="completed", role="assistant",
                          content=[ResponseOutputText(type="output_text", text="已补标", annotations=[])])]
            return ModelResponse(output=output, usage=Usage(), response_id=f"repair-{phase}")
    model = RepairModel()
    await engine.retry(run_ids[0])
    repaired = (await settled(engine, run_ids))[0]
    assert repaired["status"] == "succeeded"
    assert len(engine.storage.list("topics")) == 1
    assert TagService(engine.storage).execute(
        {"operation": "applications", "id": 1})["items"][0]["application"]["id"] == topic_id


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["topic", "goal"])
@pytest.mark.parametrize("change", ["keep", "add", "replace"])
async def test_sdk_reads_current_tags_and_updates_associations_only_when_needed(tmp_path, monkeypatch, kind, change):
    from siada.provider import provider_factory
    from siada.services.proactive.journal_prompts import goal_task, topic_task
    runtime = ProactiveRunRuntime(ProactiveStorage(tmp_path))
    await runtime.initialize()
    runtime.start()
    table = "topics" if kind == "topic" else "goals"
    application = runtime.storage.create(table, {"name": "原主题"} if kind == "topic" else {"title": "原目标"})
    service = TagService(runtime.storage)
    for name in ("学习", "生活"):
        service.execute({"operation": "create", "name": name})
    service.execute({"operation": "link", "tag_id": 1, "application_type": kind,
                     "application_id": application["id"]})
    task = {"application_type": kind, "instructions": topic_task() if kind == "topic" else goal_task(),
            "reference": {}, "work_dir": str(runtime.storage.root)}
    database = ApplicationDatabase(runtime, task, {})
    requests = [
        ("application_database", {"operation": "get", "table": table, "id": application["id"]}),
        ("application_database", {"operation": "update", "table": table, "id": application["id"],
         "values": {"name": "更新后的主题"} if kind == "topic" else {"content": "更新后的目标内容"},
         **({"expected_row_version": application["row_version"]} if kind == "goal" else {})}),
    ]
    if change != "keep":
        requests.append(("application_tags", {"operation": "list"}))
        if change == "replace":
            requests.append(("application_tags", {"operation": "unlink", "tag_id": 1,
                                                 "application_type": kind, "application_id": application["id"]}))
        requests.append(("application_tags", {"operation": "link", "tag_id": 2,
                                             "application_type": kind, "application_id": application["id"]}))

    class UpdateModel(DatabaseModel):
        async def get_response(self, *args, **kwargs):
            phase = len(self.inputs)
            self.inputs.append(kwargs["input"])
            if phase == 1:
                receipts = [item for item in kwargs["input"] if isinstance(item, dict)
                            and item.get("type") == "function_call_output"]
                assert json.loads(receipts[-1]["output"])["row"]["tags"] == [{"id": 1, "name": "学习"}]
            if phase < len(requests):
                name, request = requests[phase]
                output = [ResponseFunctionToolCall(type="function_call", name=name, call_id=f"update-{phase}",
                          arguments=json.dumps({"request_json": json.dumps(request)}))]
            else:
                output = [ResponseOutputMessage(type="message", id="done", status="completed", role="assistant",
                          content=[ResponseOutputText(type="output_text", text="已更新", annotations=[])])]
            return ModelResponse(output=output, usage=Usage(), response_id=f"update-{phase}")

    model = UpdateModel()
    monkeypatch.setattr(provider_factory, "get_provider", lambda _: Provider(model))
    monkeypatch.setattr("siada.config.conf_store.get_conf_section", lambda _: {"model": "gpt-5.4"})
    try:
        task["storage"] = await runtime.call(database.description)
        result = await run_production_agent(task, {}, database)
        assert result["topicIds" if kind == "topic" else "goalIds"] == [application["id"]]
        current = await database({"operation": "get", "table": table, "id": application["id"]})
        expected = [{"id": 1, "name": "学习"}] if change == "keep" else (
            [{"id": 1, "name": "学习"}, {"id": 2, "name": "生活"}] if change == "add"
            else [{"id": 2, "name": "生活"}])
        assert current["row"]["tags"] == expected
        assert not database.tags.created[kind]
        assert len(service.execute({"operation": "list"})["items"]) == 2
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_get_returns_empty_tags_and_does_not_admit_writes_or_unknown_tables(tmp_path):
    runtime = ProactiveRunRuntime(ProactiveStorage(tmp_path))
    await runtime.initialize()
    runtime.start()
    database = ApplicationDatabase(runtime, {}, {})
    try:
        topic = runtime.storage.create("topics", {"name": "未打标旧主题"})
        response = await database({"operation": "get", "table": "topics", "id": topic["id"]})
        assert response["row"] == {**topic, "tags": []}
        assert response["file_paths"]["content_path"].endswith("未打标旧主题.md")
        await database({"operation": "update", "table": "topics", "id": topic["id"],
                        "values": {"name": "改名后的旧主题"}})
        await runtime.call(database.tags.validate, "topic")
        for table in ("entries", "reviews", "tags", "topics; DELETE FROM tags"):
            with pytest.raises(ProactiveError):
                await database({"operation": "get", "table": table, "id": topic["id"]})
    finally:
        await runtime.close()