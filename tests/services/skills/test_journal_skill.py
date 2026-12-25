"""Exercise the packaged journal script against real HTTP, IPC and SQLite."""

import asyncio
import importlib.util
import json
import socket
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from multiprocessing.connection import Client, Listener
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
import uvicorn

from siada.agent_hub.proactive.web.app import create_app
from siada.agent_hub.proactive.web.resources import locate_public_directory
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.foundation.ipc import IPC_AUTHKEY
from siada.services.skills import SkillScope, parse_skill_file, render_skills_section


SKILL_DIR = Path(__file__).resolve().parents[3] / "siada/resources/skills/siada-journal"


@pytest.fixture
def script():
    path = SKILL_DIR / "scripts/read_journal.py"
    assert path.is_file(), "The built-in journal query script is missing"
    spec = importlib.util.spec_from_file_location("read_journal_skill", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def web(tmp_path):
    """Run production routes with synthetic storage and no queued model work."""
    ready = threading.Event()
    state = {}
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    status = {"status": "ready", "http_ready": True, "business_ready": True,
              "port": port, "url": f"http://127.0.0.1:{port}"}

    async def serve():
        service = ProactiveWebServices(tmp_path)
        try:
            await service.initialize()
            storage = service.runtime.storage
            raw = storage.create("entries", {
                "content": "评估平台需要可重跑。" + "背景" * 250,
                "tags": ["评估"], "create_time": "2026-10-01 10:00:00",
                "important_meaning": "重要性专用关键词。" + "理由" * 250,
            })
            session_id = str(uuid.uuid4())
            storage.files.append(session_id, "user", "平台必须保留逐条评分依据。", 1)
            storage.files.append(session_id, "assistant", "需要在线评分吗？", 2)
            storage.files.append(session_id, "user", "仅离线评估，不接在线评分。", 3)
            snapshot = storage.files.snapshot(session_id)
            storage.files.save_sources(snapshot, [raw["id"]])
            organized = storage.create("entries", {
                "record_type": "organized", "content": "评估平台采用离线重跑。",
                "recording_session_path": str(snapshot),
                "tags": ["评估"], "create_time": "2026-10-02 10:00:00",
            })
            app = create_app(locate_public_directory(), port, lambda: status, service.configure_routes)
            server = uvicorn.Server(uvicorn.Config(
                app, log_config=None, access_log=False, lifespan="off", ws="none",
            ))
            state.update(server=server, storage=storage, raw=raw, organized=organized, service=service)
            task = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(5):
                    while not server.started:
                        if task.done():
                            await task
                        await asyncio.sleep(0.01)
                service.start()
                ready.set()
                await task
            finally:
                server.should_exit = True
                await task
        except BaseException as exc:
            state["error"] = exc
            ready.set()
        finally:
            await service.close()

    thread = threading.Thread(target=lambda: asyncio.run(serve()), daemon=True)
    thread.start()
    assert ready.wait(10), "Synthetic journal HTTP server did not start"
    if "error" in state:
        raise state["error"]
    try:
        yield status, state
    finally:
        state["server"].should_exit = True
        thread.join(10)
        listener.close()
        assert not thread.is_alive(), "Journal HTTP server leaked"
        if "error" in state:
            raise state["error"]


@pytest.fixture
def ipc(monkeypatch):
    """Use the real IPC client with an isolated status-only server."""
    from siada.foundation import ipc_client
    # macOS limits Unix socket paths to 104 bytes; pytest paths can exceed it.
    directory = TemporaryDirectory(prefix="sj-", dir="/tmp")
    address = str(Path(directory.name) / "journal.sock")
    monkeypatch.setattr(ipc_client, "get_ipc_address", lambda: address)
    status = {}
    calls = []
    listener = Listener(address, authkey=IPC_AUTHKEY)

    def serve():
        while True:
            with listener.accept() as connection:
                request = connection.recv()
                if request["method"] == "test.stop":
                    return
                calls.append(request["method"])
                connection.send({"result": dict(status), "id": request["id"]})

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield status, calls
    finally:
        with Client(address, authkey=IPC_AUTHKEY) as connection:
            connection.send({"method": "test.stop"})
        thread.join(5)
        listener.close()
        directory.cleanup()
        assert not thread.is_alive(), "Status IPC server leaked"


def invoke(script, capsys, *arguments):
    code = script.main(list(arguments))
    output = capsys.readouterr()
    return code, json.loads(output.out)


def test_skill_is_advertised_by_existing_renderer():
    assert (SKILL_DIR / "SKILL.md").is_file(), "The built-in journal skill is missing"
    metadata = parse_skill_file(SKILL_DIR, SkillScope.SYSTEM)
    assert metadata.name == "siada-journal"
    assert "revise saved topics or goals" in metadata.description
    assert "siada-journal" in render_skills_section([metadata])


@pytest.fixture
def no_page_models(monkeypatch):
    from siada.services.proactive import interactive_pages

    async def retain_page(data):
        return {"should_update": False, "reason": "This test does not generate pages."}
    monkeypatch.setattr(interactive_pages, "decide_interactive_page", retain_page)


@pytest.mark.parametrize("kind", ["topic", "goal"])
def test_tag_relations_through_skill(no_page_models, script, web, ipc, applications, capsys, kind):
    from siada.services.proactive.tags import TagService

    ipc[0].update(web[0])
    storage = web[1]["storage"]
    service = TagService(storage)
    tag = service.execute({"operation": "create", "name": "方法"})["tag"]
    other = service.execute({"operation": "create", "name": "实践"})["tag"]
    object_id = applications[0 if kind == "topic" else 1]["id"]
    target = ("--type", kind, "--id", str(object_id))
    code, result = invoke(script, capsys, "tags")
    assert code == 0 and {item["id"] for item in result["items"]} == {tag["id"], other["id"]}
    code, result = invoke(script, capsys, "tags", *target)
    assert code == 0 and result["items"] == []
    for label in (tag, other, tag):
        code, result = invoke(script, capsys, "link-tag", *target, "--tag-id", str(label["id"]))
        assert code == 0 and result["relation"]["application_type"] == kind
    code, result = invoke(script, capsys, "tags", *target)
    assert code == 0 and {item["id"] for item in result["items"]} == {tag["id"], other["id"]}
    code, result = invoke(script, capsys, "tag-applications", str(tag["id"]))
    assert code == 0 and result["items"][0]["application"]["id"] == object_id
    assert result["items"][0]["application_type"] == kind
    sibling_kind = "goal" if kind == "topic" else "topic"
    sibling_id = applications[1 if kind == "topic" else 0]["id"]
    code, result = invoke(script, capsys, "link-tag", "--type", sibling_kind, "--id",
                          str(sibling_id), "--tag-id", str(tag["id"]))
    assert code == 0
    code, result = invoke(script, capsys, "tag-applications", str(tag["id"]))
    assert code == 0 and {item["application_type"] for item in result["items"]} == {"topic", "goal"}
    for _ in range(2):
        code, result = invoke(script, capsys, "unlink-tag", *target, "--tag-id", str(tag["id"]))
        assert code == 0 and result["unlinked"] is True
    code, result = invoke(script, capsys, "tags", *target)
    assert code == 0 and result["items"] == [{"id": other["id"], "name": other["name"]}]
    with storage.transaction(write=False) as db:
            assert db.scalar("SELECT COUNT(*) FROM application_tag_relations") == 2
    code, result = invoke(script, capsys, "tag-applications", str(tag["id"]))
    assert code == 0 and [item["application_type"] for item in result["items"]] == [sibling_kind]
    code, result = invoke(script, capsys, "link-tag", *target, "--tag-id", "9223372036854775807")
    assert code == 1 and result["code"] == "tag_not_found" and result["http_status"] == 404
    code, result = invoke(script, capsys, "tags", "--type", kind, "--id", "9223372036854775807")
    assert code == 1 and result["http_status"] == 404
    code, result = invoke(script, capsys, "link-tag", "--type", kind, "--id",
                          "9223372036854775807", "--tag-id", str(tag["id"]))
    assert code == 1 and result["http_status"] == 404


def test_tag_routes_validate_targets_and_origin(no_page_models, script, web):
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    base = web[0]["url"]
    for parameters in ({"type": "topic"}, {"id": 1}, {"type": "entry", "id": 1}):
        with pytest.raises(script.JournalError) as exc:
            script.read_json(base, "/api/journal/tags", parameters)
        assert exc.value.result["code"] == "invalid_tag_target"
    for method in ("POST", "DELETE"):
        request = Request(base + "/api/journal/tag-relations", method=method,
                          data=b'{"application_type":"topic","application_id":1,"tag_id":1}',
                          headers={"Content-Type": "application/json"})
        with pytest.raises(HTTPError) as exc:
            urlopen(request, timeout=5)
        assert exc.value.code == 403
        with exc.value:
            assert json.load(exc.value)["code"] == "invalid_origin"
        with pytest.raises(script.JournalError) as exc:
            script.read_json(base, "/api/journal/tag-relations", method=method,
                             data={"application_type": "entry", "application_id": 1, "tag_id": 1})
        assert exc.value.result["http_status"] == 422


@pytest.mark.parametrize("arguments", [
    ["tags", "--type", "topic"], ["tags", "--id", "1"],
    ["tags", "--type", "entry", "--id", "1"],
    ["link-tag", "--type", "topic", "--id", "1"],
    ["unlink-tag", "--type", "goal", "--id", "0", "--tag-id", "1"],
])
def test_invalid_tag_arguments_do_not_discover_service(script, monkeypatch, arguments):
    def unexpected_discovery():
        pytest.fail("Invalid arguments must be rejected before accessing the service")
    monkeypatch.setattr(script, "discover_service", unexpected_discovery)
    with pytest.raises(SystemExit) as exc:
        script.main(arguments)
    assert exc.value.code == 2


@pytest.fixture
def applications(web):
    storage = web[1]["storage"]
    topic = storage.create("topics", {"name": "开发方法"})
    storage.publish_file("topics", topic["id"], "content", "先确认需求，减少返工。")
    goal = storage.create("goals", {
        "title": "完善平台", "content": "建立评估工作流", "lifecycle": "active",
    })
    goal = storage.publish_file("goals", goal["id"], "overview", "支持离线重跑和评分溯源。",
                                expected_row_version=goal["row_version"])
    goal = storage.publish_file("goals", goal["id"], "detailed", "保存每次运行的输入和结果。",
                                expected_row_version=goal["row_version"])
    storage.create("application_entry_relations", {
        "application_type": "topic", "application_id": topic["id"],
        "entry_id": web[1]["raw"]["id"],
    })
    storage.create("application_entry_relations", {
        "application_type": "goal", "application_id": goal["id"],
        "entry_id": web[1]["raw"]["id"],
    }, expected_versions={("goals", goal["id"]): goal["row_version"]})
    return topic, goal


def test_topic_and_goal_search_full_content_and_get(script, web, ipc, applications, capsys):
    ipc[0].update(web[0])
    topic, goal = applications
    code, result = invoke(script, capsys, "search", "--type", "topic", "--query", "减少返工")
    assert code == 0 and result["total"] == 1, result
    assert result["items"][0]["id"] == topic["id"]
    assert result["items"][0]["content"] == "先确认需求，减少返工。"
    assert result["items"][0]["sourceIds"] == [str(web[1]["raw"]["id"])]
    code, result = invoke(script, capsys, "get", "--type", "topic", str(topic["id"]))
    assert code == 0 and result["content"] == "先确认需求，减少返工。"
    assert result["sourceIds"] == [str(web[1]["raw"]["id"])]
    code, result = invoke(script, capsys, "search", "--type", "goal",
                          "--query", "评分溯源", "--lifecycle", "active")
    assert code == 0 and result["total"] == 1, result
    assert result["items"][0]["id"] == goal["id"]
    assert result["items"][0]["content"] == "建立评估工作流"
    assert result["items"][0]["plans"]["overview"]["content"] == "支持离线重跑和评分溯源。"
    assert result["items"][0]["plans"]["detailed"]["content"] == "保存每次运行的输入和结果。"
    assert result["items"][0]["relations"][0]["entry_id"] == web[1]["raw"]["id"]
    code, result = invoke(script, capsys, "get", "--type", "goal", str(goal["id"]))
    assert code == 0 and result["goal"]["title"] == "完善平台"
    assert result["relations"][0]["entry_id"] == web[1]["raw"]["id"]
    code, result = invoke(script, capsys, "get", "--type", "goal",
                          str(goal["id"]), "--part", "overview")
    assert code == 0 and result["content"] == "支持离线重跑和评分溯源。"
    code, result = invoke(script, capsys, "list", "--type", "goal", "--lifecycle", "completed")
    assert code == 0 and result["total"] == 0


def test_updates_use_real_routes_and_reject_stale_versions(
    script, web, ipc, applications, capsys, tmp_path,
):
    ipc[0].update(web[0])
    topic, goal = applications
    payload_file = tmp_path / "update.json"

    def update(kind, object_id, payload, *extra):
        payload_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return invoke(script, capsys, "update", "--type", kind, str(object_id),
                      "--data-file", str(payload_file), *extra)

    code, current = invoke(script, capsys, "get", "--type", "topic", str(topic["id"]))
    payload = {
        "name": "开发实践", "content": "实施前先确认需求与验收条件。",
        "expected_name": current["topic"]["name"],
        "expected_updated_at": current["topic"]["updated_at"],
        "expected_content_hash": current["contentHash"],
    }
    code, result = update("topic", topic["id"], payload)
    assert code == 0 and result["content"] == payload["content"], result
    assert result["topic"]["name"] == "开发实践"
    code, result = update("topic", topic["id"], payload)
    assert code == 1 and result["code"] == "topic_conflict"
    version = web[1]["storage"].get("goals", goal["id"])["row_version"]
    payload = {"title": "完善离线平台", "expected_row_version": version}
    code, result = update("goal", goal["id"], payload)
    assert code == 0 and result["goal"]["title"] == "完善离线平台", result
    code, result = update("goal", goal["id"], payload)
    assert code == 1 and result["code"] == "version_conflict", result
    version = web[1]["storage"].get("goals", goal["id"])["row_version"]
    code, result = update("goal", goal["id"], {
        "content": "先保存评分依据，再实现离线重跑。", "expected_row_version": version,
    }, "--part", "detailed")
    assert code == 0 and result["content"] == "先保存评分依据，再实现离线重跑。", result


@pytest.mark.parametrize("arguments", [
    ["list", "--type", "topic", "--tag", "评估"],
    ["get", "--type", "entry", "1", "--part", "overview"],
    ["search", "--type", "goal", "--query", " "],
])
def test_inapplicable_filters_fail_before_discovery(script, arguments):
    with pytest.raises(SystemExit) as exc:
        script.main(arguments)
    assert exc.value.code == 2


def test_multi_query_pages_beyond_server_page_size(script, web, ipc, capsys):
    storage = web[1]["storage"]
    for number in range(201):
        storage.create("entries", {"content": f"分页检索 {number}",
                                   "create_time": "2026-10-03 10:00:00"})
    ipc[0].update(web[0])
    code, result = invoke(script, capsys, "search", "--query", "分页检索",
                          "--query", "可重跑", "--limit", "2", "--offset", "200")
    assert code == 0 and result["total"] == 202, result
    assert not result["has_more"]
    assert result["items"][-1]["id"] == web[1]["raw"]["id"]


def test_topic_name_update_and_application_dates(script, web, ipc, applications, capsys, tmp_path):
    ipc[0].update(web[0])
    topic, _ = applications
    code, current = invoke(script, capsys, "get", "--type", "topic", str(topic["id"]))
    payload_file = tmp_path / "topic.json"
    payload_file.write_text(json.dumps({
        "name": "需求实践", "expected_name": current["topic"]["name"],
        "expected_updated_at": current["topic"]["updated_at"],
    }), encoding="utf-8")
    code, result = invoke(script, capsys, "update", "--type", "topic", str(topic["id"]),
                          "--data-file", str(payload_file))
    assert code == 0 and result["name"] == "需求实践", result
    day = result["updated_at"][:10]
    code, result = invoke(script, capsys, "list", "--type", "topic", "--start", day, "--end", day)
    assert code == 0 and result["total"] == 1
    code, result = invoke(script, capsys, "list", "--type", "topic", "--end", "2000-01-01")
    assert code == 0 and result["total"] == 0


@pytest.mark.parametrize("type_arguments", [[], ["--type", "entry"]])
def test_entry_updates_fail_before_discovery(
    script, monkeypatch, tmp_path, type_arguments,
):
    payload_file = tmp_path / "update.json"
    payload_file.write_text('{"important": true}', encoding="utf-8")

    def unexpected_discovery():
        pytest.fail("An entry update must be rejected before service discovery")

    monkeypatch.setattr(script, "discover_service", unexpected_discovery)
    with pytest.raises(SystemExit) as exc:
        script.main(["update", "1", *type_arguments,
                     "--data-file", str(payload_file)])
    assert exc.value.code == 2


def test_invalid_update_does_not_change_storage(script, web, ipc, applications, capsys, tmp_path):
    ipc[0].update(web[0])
    goal_id = applications[1]["id"]
    before = web[1]["storage"].get("goals", goal_id)
    payload_file = tmp_path / "invalid.json"
    payload_file.write_text('{"record_type": "organized"}', encoding="utf-8")
    code, result = invoke(script, capsys, "update", "--type", "goal", str(goal_id),
                          "--data-file", str(payload_file))
    assert code == 1 and result["http_status"] == 422
    assert web[1]["storage"].get("goals", goal_id) == before


@pytest.mark.parametrize("text", ["[]", "{}", '{"important": NaN}', "{broken"])
def test_invalid_update_json_fails_before_discovery(script, tmp_path, text):
    payload_file = tmp_path / "invalid.json"
    payload_file.write_text(text, encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        script.main(["update", "--type", "goal", "1", "--data-file", str(payload_file)])
    assert exc.value.code == 2


def test_search_paginates_and_reads_full_text_and_sources(script, web, ipc, capsys):
    status, state = web
    ipc_status, calls = ipc
    ipc_status.update(status)
    before = state["storage"].list("entries")
    code, result = invoke(script, capsys, "search", "--query", "评估平台", "--limit", "1")
    assert code == 0, result
    assert result["total"] == 2 and result["has_more"]
    assert result["items"][0]["id"] == state["organized"]["id"]
    code, page = invoke(script, capsys, "search", "--query", "评估平台",
                        "--limit", "1", "--offset", "1")
    assert code == 0 and not page["has_more"]
    assert page["items"][0]["id"] == state["raw"]["id"]
    assert page["items"][0]["content"] == state["raw"]["content"]
    assert page["items"][0]["important_meaning"] == state["raw"]["important_meaning"]
    assert "content_truncated" not in page["items"][0]
    code, detail = invoke(script, capsys, "get", str(state["raw"]["id"]))
    assert code == 0 and detail["entry"]["content"] == state["raw"]["content"]
    code, sources = invoke(script, capsys, "sources", str(state["organized"]["id"]))
    assert code == 0 and sources["hasRecording"]
    assert [m["role"] for m in sources["messages"]] == ["user", "assistant", "user"]
    assert sources["messages"][2]["content"] == "仅离线评估，不接在线评分。"
    assert sources["sources"][0]["id"] == state["raw"]["id"]
    assert calls == ["proactive_web.status"] * 4
    assert state["storage"].list("entries") == before


def test_search_matches_saved_content_and_filters_dates_and_tags(script, web, ipc, capsys):
    status, state = web
    ipc[0].update(status)
    code, result = invoke(script, capsys, "search", "--query", "离线重跑",
                          "--tag", "评估", "--start", "2026-10-02", "--end", "2026-10-02")
    assert code == 0 and result["total"] == 1, result
    assert result["items"][0]["id"] == state["organized"]["id"]


@pytest.mark.parametrize("term", ["逐条评分依据", "重要性专用关键词"])
def test_entry_search_ignores_conversation_and_importance_notes(
    script, web, ipc, capsys, monkeypatch, term,
):
    ipc[0].update(web[0])

    def unexpected_recording_read(*args):
        pytest.fail("Journal search must not read recording conversations")

    monkeypatch.setattr(web[1]["storage"], "read_recording", unexpected_recording_read)
    code, result = invoke(script, capsys, "search", "--query", term)
    assert code == 0 and result["total"] == 0 and result["items"] == [], result
    code, result = invoke(script, capsys, "search", "--query", term, "--query", "离线重跑")
    assert code == 0 and result["total"] == 1, result
    assert result["items"][0]["content"] == web[1]["organized"]["content"]


@pytest.mark.parametrize("kind", ["entry", "topic", "goal"])
def test_batch_search_and_list_use_one_request_and_return_full_page(
    no_page_models, script, web, ipc, capsys, monkeypatch, kind,
):
    storage = web[1]["storage"]
    bodies = {}
    for number in range(3):
        text = f"共享关键词 {number}。" + "全文" * 180 + f"结尾 {number}。"
        if kind == "entry":
            obj = storage.create("entries", {"content": text, "tags": ["批量"]})
        elif kind == "topic":
            obj = storage.create("topics", {"name": f"批量主题{number}"})
            storage.publish_file("topics", obj["id"], "content", text)
        else:
            obj = storage.create("goals", {
                "title": f"批量目标{number}", "content": text,
                "lifecycle": "active", "category": "批量",
            })
            for plan_kind in ("overview", "detailed"):
                obj = storage.publish_file(
                    "goals", obj["id"], plan_kind, text + plan_kind,
                    expected_row_version=obj["row_version"],
                )
        bodies[obj["id"]] = text
    ipc[0].update(web[0])
    http_calls, file_calls = [], []
    read_json, read_markdown = script.read_json, storage._read_markdown

    def capture_http(base_url, path, parameters=None, **kwargs):
        http_calls.append(path)
        return read_json(base_url, path, parameters, **kwargs)

    def capture_file(table, row, column):
        file_calls.append((table, row["id"], column))
        return read_markdown(table, row, column)

    monkeypatch.setattr(script, "read_json", capture_http)
    monkeypatch.setattr(storage, "_read_markdown", capture_file)
    filters = {"entry": ["--tag", "批量"], "topic": [],
               "goal": ["--lifecycle", "active", "--category", "批量"]}[kind]
    code, result = invoke(
        script, capsys, "search", "--type", kind, "--query", "共享关键词",
        "--query", "全文", "--query", "共享关键词", "--limit", "1", "--offset", "1", *filters,
    )
    assert code == 0 and result["total"] == 3 and result["has_more"], result
    assert http_calls == ["/api/journal/search"]
    item = result["items"][0]
    assert item["content"] == bodies[item["id"]]
    if kind == "goal":
        assert item["plans"]["overview"]["content"] == bodies[item["id"]] + "overview"
        assert item["plans"]["detailed"]["content"] == bodies[item["id"]] + "detailed"
        assert item["todos"] == [] and item["relations"] == []
    assert len(file_calls) == {"entry": 0, "topic": 3, "goal": 6}[kind]
    assert len(file_calls) == len(set(file_calls))

    http_calls.clear()
    file_calls.clear()
    code, result = invoke(
        script, capsys, "list", "--type", kind, "--limit", "1", "--offset", "2", *filters,
    )
    assert code == 0 and result["total"] == 3 and not result["has_more"], result
    assert http_calls == ["/api/journal/search"]
    item = result["items"][0]
    assert item["content"] == bodies[item["id"]]
    assert len(file_calls) == {"entry": 0, "topic": 1, "goal": 2}[kind]
    assert all(object_id == item["id"] for _, object_id, _ in file_calls)


def test_goal_search_matches_todos_and_returns_both_plans(
    script, web, ipc, applications, capsys,
):
    goal_id = applications[1]["id"]
    storage = web[1]["storage"]
    todo = storage.create("goal_progress", {
        "progress_type": "todo", "parent_id": goal_id,
        "title": "待办专用词", "content": "完整待办说明。" + "细节" * 180,
    }, expected_versions={("goals", goal_id): storage.get("goals", goal_id)["row_version"]})
    ipc[0].update(web[0])
    code, result = invoke(script, capsys, "search", "--type", "goal", "--query", "待办专用词")
    assert code == 0 and result["total"] == 1, result
    item = result["items"][0]
    assert item["todos"][0]["id"] == todo["id"]
    assert item["todos"][0]["content"] == todo["content"]
    assert item["plans"]["overview"]["content"] == "支持离线重跑和评分溯源。"
    assert item["plans"]["detailed"]["content"] == "保存每次运行的输入和结果。"


@pytest.mark.parametrize("parameters", [
    {"type": "unknown"}, {"type": "topic", "tag": "评估"},
    {"type": "entry", "lifecycle": "active"}, {"query": " "},
    {"start": "2026-02-30"}, {"start": "2026-10-03", "end": "2026-10-01"},
    {"time_field": "title"}, {"type": "goal", "lifecycle": "unknown"},
    {"limit": 201}, {"offset": -1},
])
def test_batch_endpoint_rejects_invalid_queries(script, web, parameters):
    with pytest.raises(script.JournalError) as exc:
        script.read_json(web[0]["url"], "/api/journal/search", parameters)
    assert exc.value.result["http_status"] == 422


def test_entry_search_keeps_literal_case_sensitive_matching(script, web, ipc, capsys):
    entry = web[1]["storage"].create("entries", {"content": "MixedCase 100% _literal 'quoted'"})
    ipc[0].update(web[0])
    for term in ("MixedCase", "100%", "_literal", "'quoted'"):
        code, result = invoke(script, capsys, "search", "--query", term)
        assert code == 0 and result["total"] == 1, result
        assert result["items"][0]["id"] == entry["id"]
    code, result = invoke(script, capsys, "search", "--query", "mixedcase")
    assert code == 0 and result["total"] == 0, result


@pytest.mark.parametrize("malformed", [
    {}, {"items": None}, {"items": [], "total": "0", "limit": 10, "offset": 0, "has_more": False},
])
def test_malformed_search_response_is_not_no_records(script, web, ipc, capsys, monkeypatch, malformed):
    ipc[0].update(web[0])
    read_json = script.read_json

    def corrupt_response(base_url, path, parameters=None, **kwargs):
        read_json(base_url, path, parameters, **kwargs)
        return malformed

    monkeypatch.setattr(script, "read_json", corrupt_response)
    code, result = invoke(script, capsys, "search", "--query", "评估平台")
    assert code == 1 and result["code"] == "invalid_response"
    assert "items" not in result


def test_empty_search_and_missing_record_are_distinct(script, web, ipc, capsys):
    ipc[0].update(web[0])
    code, result = invoke(script, capsys, "search", "--query", "不存在的关键词")
    assert code == 0 and result["items"] == [] and result["total"] == 0, result
    code, result = invoke(script, capsys, "get", "999")
    assert code == 1 and result["code"] == "object_not_found"
    assert result["http_status"] == 404
    code, result = invoke(script, capsys, "sources", str(web[1]["raw"]["id"]))
    assert code == 0 and not result["hasRecording"] and result["messages"] == []
    assert result["sources"][0]["content"] == web[1]["raw"]["content"]


def test_unavailable_business_service_is_an_error(script, ipc, capsys):
    ipc[0].update(status="static_ready", http_ready=True, business_ready=False)
    code, result = invoke(script, capsys, "search")
    assert code == 1 and result["code"] == "journal_unavailable"
    assert "items" not in result


@pytest.mark.parametrize("url", [
    "https://example.com", "http://example.com:1234",
    "http://127.0.0.1:1234/path", "http://user@127.0.0.1:1234",
])
def test_discovery_rejects_nonlocal_or_invalid_urls(script, ipc, capsys, url):
    ipc[0].update(status="ready", http_ready=True, business_ready=True, url=url)
    code, result = invoke(script, capsys, "search")
    assert code == 1 and result["code"] == "invalid_service_address"


def test_connection_failure_and_bad_dates_are_not_empty_results(script, ipc, capsys):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    ipc[0].update(status="ready", http_ready=True, business_ready=True,
                  url=f"http://127.0.0.1:{port}")
    code, result = invoke(script, capsys, "search")
    assert code == 1 and result["code"] == "journal_unreachable"
    with pytest.raises(SystemExit) as exc:
        script.main(["search", "--start", "2026-02-30"])
    assert exc.value.code == 2
    assert len(ipc[1]) == 1


@pytest.mark.parametrize("status_code", [200, 503])
def test_interrupted_http_response_returns_json_error(script, ipc, capsys, status_code):
    class InterruptedResponse(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status_code)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            # Close before completing the advertised chunk.
            self.wfile.write(b"10\r\n{")
            self.wfile.flush()
            self.close_connection = True

        def log_message(self, format, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), InterruptedResponse) as server:
        server.timeout = 5
        ipc[0].update(status="ready", http_ready=True, business_ready=True,
                      url=f"http://127.0.0.1:{server.server_port}")
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        try:
            code = script.main(["search"])
            output = capsys.readouterr()
            result = json.loads(output.out)
            assert code == 1 and result["code"] == "journal_unreachable"
            assert "items" not in result
            assert output.err == ""
        finally:
            thread.join(5)
            assert not thread.is_alive(), "Interrupted HTTP server leaked"