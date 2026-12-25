"""Goal HTTP and browser commands use real runtime, SQLite and files."""

import json
import shutil
import sqlite3
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from websockets.sync.client import connect

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config import config_loader
from siada.config.config_loader import ClientConfig
from siada.services.proactive.db.journal_db import CloudJournalDBService, SQLiteJournalDBService
from siada.services.proactive.models import ProactiveError
from siada.services.proactive.tags import TagService


@pytest.fixture
def api(tmp_path):
    services = ProactiveWebServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=services)
    web.start()
    status = web.wait_for_listener()
    assert status["business_ready"], status
    try:
        with httpx.Client(base_url=status["url"], headers={"Origin": status["url"]}, timeout=5) as client:
            yield client, services.runtime.storage, services.goals
    finally:
        web.stop()


def create(store, **values):
    first_todo = values.pop("first_todo", None)
    goal = store.create("goals", {"title": "Practice", **values})
    if first_todo:
        store.create("goal_progress", {
            "progress_type": "todo", "parent_id": goal["id"], "title": first_todo,
        }, expected_versions={("goals", goal["id"]): goal["row_version"]})
    return store.goal_detail(goal["id"])


def versions(detail):
    goal = detail["goal"]
    return [{"table": "goals", "id": goal["id"], "row_version": goal["row_version"]}]


def test_todo_update_dates_and_collaboration_before_pagination(api, monkeypatch):
    client, store, _ = api
    sent = create(store, first_todo="Searchable")["goal"]["id"]
    received = create(store, title="Shared", first_todo="Received")["goal"]["id"]
    create(store, title="Empty")
    with store.transaction() as db:
        db.write("UPDATE goals SET created_at='2026-03-01 00:00:00'")
        db.write("UPDATE goals SET created_at='2025-01-01 00:00:00' WHERE id=?", (sent,))
        db.write("UPDATE goal_progress SET updated_at='2026-03-01 00:00:00' WHERE parent_id=?", (sent,))
        db.write("UPDATE goal_progress SET updated_at='2026-03-01 23:59:59' WHERE parent_id=?", (received,))
    dates = {"updated_from": "2026-03-01", "updated_to": "2026-03-01", "view": "cards"}
    assert client.get("/api/goals", params=dates).json()["total"] == 2
    assert client.get("/api/goals?collaboration=sent").json()["total"] == 0
    assert client.get("/api/goals?updated_from=2026-03-02&updated_to=2026-03-01").is_error
    # Exercise cloud-only columns against the isolated SQLite fixture.
    with store.transaction() as db:
        for table in ("goals", "goal_progress"):
            for column in ("source_type TEXT", "collaborator TEXT", "collaboration_source_id INTEGER"):
                db.write(f"ALTER TABLE {table} ADD COLUMN {column}")
        db.write("ALTER TABLE goal_progress ADD COLUMN collaboration_status INTEGER DEFAULT 0")
        db.write("UPDATE goal_progress SET source_type='shared' WHERE parent_id=?", (received,))
        for title in ("One", "Two", "Outside"):
            db.write("""INSERT INTO goal_progress(parent_id,progress_type,title,content,status,collaboration_status,
                     created_at,updated_at) VALUES (?,'todo',?,'','todo',1,CURRENT_TIMESTAMP,'2026-03-01 10:00:00')""",
                     (sent, title))
        db.write("UPDATE goal_progress SET updated_at='2026-03-02 00:00:00' WHERE title='Outside'")
        db.write("UPDATE goal_progress SET status='done',completed_at=updated_at WHERE title='One'")
    monkeypatch.setattr("siada.services.proactive.business_services.goals.CloudJournalDBService", SQLiteJournalDBService)
    filters = {**dates, "collaboration": "sent", "limit": 1}
    assert client.get("/api/goals", params={**filters, "search": "Searchable"}).json()["total"] == 0
    result = client.get("/api/goals", params=filters).json()
    assert result["total"] == 1
    card = result["items"][0]
    assert (card["todo_done"], card["todo_total"]) == (1, 2)
    assert [row["title"] for row in card["todos"]] == ["Two", "One"]
    page = client.get(f"/api/goals/{sent}/todos", params={
        **filters, "version": card["goal"]["row_version"], "offset": 1,
    }).json()
    assert [row["title"] for row in page["items"]] == ["One"]
    result = client.get("/api/goals", params={**dates, "collaboration": "received"}).json()
    assert [item["goal"]["id"] for item in result["items"]] == [received]


def test_completed_goals_follow_open_goals_before_pagination(api):
    client, store, _ = api
    ongoing = create(store, first_todo="Pending")
    for title in ("First", "Last"):
        detail = create(store, first_todo=title)
        todo = detail["todos"][0]
        client.patch(f"/api/progress/{todo['id']}", json={
            "status": "done", "expected_row_version": todo["row_version"],
            "expected_versions": versions(detail),
        }).raise_for_status()

    for view in ({}, {"view": "cards"}):
        for sort in ("updated", "created"):
            params = {**view, "sort": sort, "limit": 2}
            items = client.get("/api/goals", params=params).json()["items"]
            assert [item["goal"]["id"] for item in items] == [
                ongoing["goal"]["id"], detail["goal"]["id"],
            ]


def test_manual_creation_is_unavailable(api):
    client, store, _ = api
    response = client.post("/api/goals", json={"requestId": str(uuid.uuid4()), "title": "Write"})
    assert response.status_code == 503
    assert store.list("goals") == []


def test_todo_collaboration_requires_cloud_and_sends_one_write(api, monkeypatch):
    monkeypatch.setattr(config_loader, "TODO_COLLABORATION_SUPPORTED", True)
    client, store, _ = api
    path = "/api/progress/17/collaboration"
    search = "/api/collaborators/search?keyword=张"
    assert client.get(search).status_code == 409
    response = client.post(path, json={"target_user_id": "bob"})
    assert response.status_code == 409
    assert "collaboration_requires_cloud" in response.text
    assert client.request("DELETE", path, json={"expected_row_version": 2}).status_code == 409

    calls = []

    def cloud_request(method, cloud_path, body):
        if cloud_path == "/execute" and body["resultMode"] == "all":
            return {"rows": []}  # The background page scan can run after the write.
        calls.append((method, cloud_path, body))
        if cloud_path.startswith("/collaborators/search?"):
            return {"items": [{"user_id": "bob", "name": "张"}]}
        if method == "DELETE":
            return {"id": 17, "collaborator": "", "collaboration_status": 0}
        return {"id": 17, "collaborator": "bob", "collaboration_status": 1}

    monkeypatch.setattr(store, "_open_journal_db", lambda: CloudJournalDBService(cloud_request))
    assert client.get(search).json()["items"][0]["user_id"] == "bob"
    assert calls.pop() == ("GET", "/collaborators/search?keyword=%E5%BC%A0&limit=8", None)
    assert client.get(search + "&limit=21").status_code == 422
    response = client.post(path, json={"target_user_id": " Bob "})
    assert response.status_code == 200
    assert response.json() == {"id": 17, "collaborator": "bob", "collaboration_status": 1}
    assert client.post(path, json={"target_user_id": "", "user_id": "alice"}).status_code == 422
    revoked = client.request("DELETE", path, json={"expected_row_version": 2})
    assert revoked.status_code == 200
    assert revoked.json() == {"id": 17, "collaborator": "", "collaboration_status": 0}
    assert client.request("DELETE", path, json={"expected_row_version": 0}).status_code == 422
    assert calls == [
        ("POST", "/progress/17/collaboration", {"target_user_id": "bob"}),
        ("DELETE", "/progress/17/collaboration", {"expected_row_version": 2}),
    ]
    monkeypatch.setattr(config_loader, "TODO_COLLABORATION_SUPPORTED", False)
    for method, body in (("POST", {"target_user_id": "bob"}), ("DELETE", {"expected_row_version": 2})):
        rejected = client.request(method, path, json=body)
        assert rejected.status_code == 403
        assert rejected.json()["code"] == "collaboration_unavailable"
    assert len(calls) == 2


def test_retired_goal_state_is_rejected(api):
    client, store, _ = api
    goal = create(store)["goal"]
    assert goal["lifecycle"] == "pending"
    assert client.get("/api/goals?lifecycle=paused").status_code == 422
    assert client.post("/api/goals", json={
        "requestId": str(uuid.uuid4()), "title": "Legacy", "lifecycle": "paused",
    }).status_code in (400, 422)
    assert client.patch(f"/api/goals/{goal['id']}", json={
        "lifecycle": "paused", "expected_row_version": goal["row_version"],
    }).status_code in (400, 422)
    assert store.get("goals", goal["id"]) == goal


@pytest.mark.parametrize("lifecycle", ["pending", "active"])
def test_partial_completion_updates_goal_state_and_filters(api, lifecycle):
    client, store, _ = api
    detail = create(store, lifecycle=lifecycle, first_todo="First draft")
    goal_id = detail["goal"]["id"]
    added = client.post(f"/api/goals/{goal_id}/progress", json={
        "requestId": str(uuid.uuid4()), "progress_type": "todo", "parent_id": goal_id,
        "title": "Review draft", "position": 1, "expected_versions": versions(detail),
    })
    assert added.status_code == 201, added.text
    detail = added.json()
    todo = detail["todos"][0]
    saved = client.patch(f"/api/progress/{todo['id']}", json={
        "status": "done", "expected_row_version": todo["row_version"], "expected_versions": versions(detail),
    })
    assert saved.status_code == 200, saved.text
    saved = saved.json()
    expected = "active"
    assert saved["goal"]["lifecycle"] == expected
    assert [t["status"] for t in saved["todos"]] == ["done", "todo"]
    assert client.get(f"/api/goals?lifecycle={expected}").json()["total"] == 1
    assert "milestones" not in saved


def test_completion_cancel_versions_and_atomic_evidence(api):
    client, store, _ = api
    detail = create(store, first_todo="Draft")
    todo = detail["todos"][0]
    request = {"requestId": str(uuid.uuid4()), "content": "Draft finished", "complete": True,
               "expected_row_version": todo["row_version"], "expected_versions": versions(detail)}
    response = client.post(f"/api/progress/{todo['id']}/evidence", json=request)
    assert response.status_code == 201, response.text
    saved = response.json()
    assert saved["goal"]["lifecycle"] == "completed"
    assert client.post(f"/api/progress/{todo['id']}/evidence", json=request).json() == saved
    assert len(store.list("entries")) == 1
    done = saved["todos"][0]
    repeated = client.patch(f"/api/progress/{todo['id']}", json={
        "status": "done", "expected_row_version": done["row_version"], "expected_versions": versions(saved),
    }).json()
    assert repeated["progress"]["completed_at"] == done["completed_at"]
    assert client.patch(f"/api/progress/{todo['id']}", json={
        "status": "todo", "expected_row_version": todo["row_version"], "expected_versions": versions(detail),
    }).status_code == 409
    cancelled = client.patch(f"/api/progress/{todo['id']}", json={
        "status": "todo", "expected_row_version": done["row_version"], "expected_versions": versions(saved),
    }).json()
    assert cancelled["goal"]["lifecycle"] == "active"
    assert cancelled["progress"]["completed_at"] is None
    assert store.related_entries("todo", todo["id"])[0]["id"] == saved["entry"]["id"]
    before = store.goal_detail(saved["goal"]["id"])
    commit = store._commit
    def failure(db):
        if db.execute("SELECT count(*) FROM entries").fetchone()[0] > 1:
            raise sqlite3.OperationalError("synthetic commit failure")
        commit(db)
    store._commit = failure
    try:
        failed = client.post(f"/api/progress/{todo['id']}/evidence", json={
            "requestId": str(uuid.uuid4()), "content": "Another result", "complete": True,
            "expected_row_version": cancelled["progress"]["row_version"], "expected_versions": versions(cancelled),
        })
        assert failed.status_code == 503
    finally:
        store._commit = commit
    assert store.goal_detail(saved["goal"]["id"]) == before
    assert len(store.list("entries")) == 1


def test_single_goal_switch_unlink_preserves_other_associations_and_completion(api):
    client, store, goals = api
    a, b = create(store, first_todo="Try"), create(store)
    todo = a["todos"][0]
    completed = client.post(f"/api/progress/{todo['id']}/evidence", json={
        "requestId": str(uuid.uuid4()), "content": "An experience", "complete": True,
        "occurred_time": "2026-11-03 12:00:00",
        "expected_row_version": todo["row_version"], "expected_versions": versions(a),
    }).json()
    entry_id = completed["entry"]["id"]
    topic = store.create("topics", {"name": "Experiences"})
    store.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": entry_id})
    review = store.save_review({
        "review_type": "daily", "start_date": "2026-11-03", "end_date": "2026-11-03",
        "content": "# Experience\n\nAn experience",
    }, [entry_id])
    assert client.post(f"/api/goals/{b['goal']['id']}/evidence", json={
        "requestId": str(uuid.uuid4()), "entry_id": entry_id, "expected_row_version": b["goal"]["row_version"],
    }).status_code == 409
    switched = client.post(f"/api/entries/{entry_id}/goal-link", json={
        "expected_goal_id": a["goal"]["id"], "goal_id": b["goal"]["id"],
        "expected_versions": versions(goals.detail(a["goal"]["id"])) + versions(b),
    })
    assert switched.status_code == 200, switched.text
    assert switched.json()["topic"]["id"] == topic["id"]
    assert switched.json()["review"]["id"] == review["id"]
    assert store.related_entries("todo", todo["id"]) == []
    assert store.get("goal_progress", todo["id"])["status"] == "done"
    b = goals.detail(b["goal"]["id"])
    unlinked = client.request("DELETE", f"/api/entries/{entry_id}/goal-link", json={
        "expected_goal_id": b["goal"]["id"], "expected_versions": versions(b),
    })
    assert unlinked.status_code == 200 and unlinked.json()["goal"] is None
    assert unlinked.json()["entry"]["content"] == "An experience"


def test_cross_goal_moves_with_evidence_are_atomic(api):
    client, store, goals = api
    a, b = create(store, first_todo="Try"), create(store)
    todo = a["todos"][0]
    store.relate({"application_type": "todo", "application_id": todo["id"],
                  "entry_id": store.create("entries", {"content": "Source"})["id"]},
                 expected_versions={("goals", a["goal"]["id"]): a["goal"]["row_version"],
                                    ("goal_progress", todo["id"]): todo["row_version"]})
    a = goals.detail(a["goal"]["id"])
    todo = a["todos"][0]
    response = client.patch(f"/api/progress/{todo['id']}", json={
        "parent_id": b["goal"]["id"], "expected_row_version": todo["row_version"],
        "expected_versions": versions(a) + versions(b),
    })
    assert response.status_code == 409
    assert goals.detail(a["goal"]["id"]) == a


def test_crud_moves_order_empty_goals_filters_and_plan_sources(api):
    client, store, goals = api
    a, b = create(store, category="Writing", first_todo="Start"), create(store, category="Life")
    a_id, b_id = a["goal"]["id"], b["goal"]["id"]
    assert client.get("/api/goals?category=Writing").json()["total"] == 1
    assert client.get("/api/goals?lifecycle=invalid").status_code == 422
    for kind, parent in (("milestone", a_id), ("todo", b_id)):
        assert client.post(f"/api/goals/{a_id}/progress", json={
            "requestId": str(uuid.uuid4()), "progress_type": kind, "parent_id": parent,
            "title": "Invalid", "expected_versions": versions(a),
        }).status_code == 422
    todo = a["todos"][0]
    moved = client.patch(f"/api/progress/{todo['id']}", json={
        "parent_id": b_id, "position": 3, "scheduled_date": "2026-11-04", "estimated_hours": 0.25,
        "expected_row_version": todo["row_version"], "expected_versions": versions(a) + versions(b),
    })
    assert moved.status_code == 200, moved.text
    moved = moved.json()
    assert moved["previousGoal"]["todos"] == []
    assert moved["progress"]["position"] == 3 and moved["goal"]["id"] == b_id
    assert client.request("DELETE", f"/api/progress/{todo['id']}", json={
        "expected_row_version": moved["progress"]["row_version"], "expected_versions": versions(moved),
    }).status_code == 200
    assert client.get(f"/api/progress/{todo['id']}").status_code == 404
    assert goals.detail(b_id)["goal"]["lifecycle"] == "pending"
    entry = store.create("entries", {"content": "A source"})
    assert client.post(f"/api/entries/{entry['id']}/goal-link", json={
        "goal_id": a_id, "expected_goal_id": None, "expected_versions": versions(goals.detail(a_id)),
    }).status_code == 200
    assert client.put(f"/api/goals/{b_id}/plans/overview", json={
        "content": f"[Source](#journal/{entry['id']})", "expected_row_version": goals.detail(b_id)["goal"]["row_version"],
    }).status_code == 409
    assert client.put(f"/api/goals/{a_id}/plans/overview", json={
        "content": f"[Source](#journal/{entry['id']})", "expected_row_version": goals.detail(a_id)["goal"]["row_version"],
    }).status_code == 200
    store.update("entries", entry["id"], {"content": "Changed source"})
    assert goals.plan(a_id, "overview")["status"] == "missing"
    assert client.request("DELETE", f"/api/goals/{a_id}", json={
        "expected_row_version": goals.detail(a_id)["goal"]["row_version"],
    }).status_code == 200
    assert client.get(f"/api/entries/{entry['id']}").json()["goal"] is None


def test_listing_orders_latest_update_and_plans_do_not_change_todos(api):
    client, store, goals = api
    first, second = create(store, first_todo="Try"), create(store)
    first_id = first["goal"]["id"]
    for kind in ("overview", "detailed"):
        assert client.put(f"/api/goals/{first_id}/plans/{kind}", json={
            "content": f"# {kind}", "expected_row_version": goals.detail(first_id)["goal"]["row_version"],
        }).status_code == 200
    assert store.goal_detail(first_id)["todos"] == first["todos"]
    Path(store.get("goals", first_id)["overview_plan_path"]).unlink()
    assert goals.plan(first_id, "overview")["status"] == "corrupt"
    assert goals.plan(first_id, "detailed")["content"] == "# detailed"
    store.initialize()
    with store.transaction() as db:
        db.write(
            "UPDATE goals SET created_at=?, updated_at=? WHERE id=?",
            ("2026-01-01 09:00:00", "2026-02-02 09:00:00", first_id),
        )
        db.write(
            "UPDATE goals SET created_at=?, updated_at=? WHERE id=?",
            ("2026-01-02 09:00:00", "2026-01-02 09:00:00", second["goal"]["id"]),
        )
    assert client.get("/api/goals?limit=1").json()["items"][0]["goal"]["id"] == first_id
    assert client.get("/api/goals?limit=1&offset=1").json()["items"][0]["goal"]["id"] == second["goal"]["id"]
    assert client.get("/api/goals?sort=created&limit=1").json()["items"][0]["goal"]["id"] == second["goal"]["id"]
    assert client.get("/api/goals?sort=created&limit=1&offset=1").json()["items"][0]["goal"]["id"] == first_id
    assert client.get("/api/goals?sort=invalid").status_code == 422


def test_concurrent_link_only_one_wins_and_sql_cannot_bypass(api):
    client, store, _ = api
    a, b = create(store), create(store)
    entry_id = store.create("entries", {"content": "A direction"})["id"]
    def link_goal(detail):
        with httpx.Client(base_url=str(client.base_url), headers=client.headers) as connection:
            return connection.post(f"/api/entries/{entry_id}/goal-link", json={
                "goal_id": detail["goal"]["id"], "expected_goal_id": None, "expected_versions": versions(detail),
            }).status_code
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(link_goal, (a, b))) == [200, 409]
    selected = client.get(f"/api/entries/{entry_id}").json()["goal"]["id"]
    other = b["goal"]["id"] if selected == a["goal"]["id"] else a["goal"]["id"]
    with pytest.raises(ProactiveError):
        with store.transaction() as db:
            db.write("""INSERT INTO application_entry_relations
                (application_type,application_id,entry_id,relation_type,created_at,updated_at)
                VALUES ('goal',?,?,'source','2026-11-03 12:00:00','2026-11-03 12:00:00')""", (other, entry_id))


def test_tag_filter_combines_status_and_pagination_without_duplicate_goals(api):
    client, store, goals = api
    tags = TagService(store)
    shared = tags.execute({"operation": "create", "name": "Shared"})["tag"]
    same_name = tags.execute({"operation": "create", "name": "Shared"})["tag"]
    topic_only = tags.execute({"operation": "create", "name": "Topic only"})["tag"]
    topic = store.create("topics", {"name": "A topic"})
    tags.execute({"operation": "link", "tag_id": topic_only["id"],
                  "application_type": "topic", "application_id": topic["id"]})
    a = create(store, title="First", lifecycle="active")["goal"]
    b = create(store, title="Second", lifecycle="pending")["goal"]
    create(store, title="Untagged")
    for tag, goal in ((shared, a), (shared, b), (same_name, a)):
        tags.execute({"operation": "link", "tag_id": tag["id"],
                      "application_type": "goal", "application_id": goal["id"]})
    with store.transaction() as db:
        db.write("UPDATE goals SET updated_at='2026-01-01 00:00:00'")
    expected_tags = [{"id": tag["id"], "name": tag["name"]} for tag in (shared, same_name)]
    listing = client.get("/api/goals").json()
    assert listing["total"] == 3
    assert listing["tags"] == expected_tags
    assert next(item for item in listing["items"] if item["goal"]["id"] == a["id"])["tags"] == expected_tags
    assert client.get(f"/api/goals/{a['id']}").json()["tags"] == expected_tags
    assert next(item for item in listing["items"] if item["goal"]["title"] == "Untagged")["tags"] == []
    selected = client.get(f"/api/goals?tag_id={shared['id']}&limit=1").json()
    assert selected["total"] == 2
    assert selected["items"][0]["goal"]["id"] == b["id"]
    assert selected["tags"] == expected_tags
    next_page = client.get(f"/api/goals?tag_id={shared['id']}&limit=1&offset=1").json()
    assert next_page["items"][0]["goal"]["id"] == a["id"]
    combined = client.get(f"/api/goals?tag_id={shared['id']}&lifecycle=active").json()
    assert [item["goal"]["id"] for item in combined["items"]] == [a["id"]]
    assert client.get(f"/api/goals?tag_id={same_name['id']}").json()["total"] == 1
    assert client.get(f"/api/goals?tag_id={topic_only['id']}").json()["total"] == 0
    assert client.get("/api/goals?tag_id=999999").json()["total"] == 0
    for value in ("0", "-1", "invalid"):
        assert client.get(f"/api/goals?tag_id={value}").status_code == 422
    with pytest.raises(ProactiveError):
        goals.listing(tag_id=True)


def test_goal_search_matches_literal_goal_and_todo_names(api):
    client, store, _ = api
    match = create(store, title="目标 Plan 50%_完成", first_todo="Plan 50%_记录")["goal"]
    create(store, title="目标 Plan 50XX完成", content=match["title"])
    todo_match = create(store, title="其他目标", first_todo=match["title"])["goal"]

    response = client.get("/api/goals", params={"search": "  plan 50%_  "})
    assert response.status_code == 200
    assert response.json()["total"] == 2
    assert {item["goal"]["id"] for item in response.json()["items"]} == {match["id"], todo_match["id"]}
    assert client.get("/api/goals", params={"search": "  "}).json()["total"] == 3


def seed_goal_card(store, todo_count=23):
    goal = create(store, title="Card pagination")["goal"]
    todos = []
    for index in range(todo_count):
        goal = store.get("goals", goal["id"])
        todos.append(store.create("goal_progress", {
            "progress_type": "todo", "parent_id": goal["id"],
            "title": f"Todo {index:02}", "content": f"Body {index:02}", "estimated_hours": 2,
            "created_at": f"2026-01-{index + 1:02} 09:00:00",
        }, expected_versions={("goals", goal["id"]): goal["row_version"]}))
    goal = store.get("goals", goal["id"])
    store.update("goal_progress", todos[0]["id"], {"status": "done"},
                 expected_row_version=todos[0]["row_version"],
                 expected_versions={("goals", goal["id"]): goal["row_version"]})
    return store.get("goals", goal["id"])


def test_goal_cards_fetch_only_preview_bodies_and_keep_exact_counts(api):
    client, store, _ = api
    goal = seed_goal_card(store)
    other = create(store, title="Other goal")["goal"]
    tags = TagService(store)
    for name, owner in (("Visible", goal), ("Outside this page", other)):
        tag = tags.execute({"operation": "create", "name": name})["tag"]
        tags.execute({"operation": "link", "tag_id": tag["id"],
                      "application_type": "goal", "application_id": owner["id"]})

    response = client.get("/api/goals", params={"view": "cards", "limit": 1, "search": "Card"}).json()
    assert "categories" not in response
    assert response["total"] == 1
    assert {tag["name"] for tag in response["tags"]} == {"Visible", "Outside this page"}
    card, = response["items"]
    assert [tag["name"] for tag in card["tags"]] == ["Visible"]
    assert (card["todo_done"], card["todo_total"]) == (1, 23)
    assert card["next_offset"] == 10
    assert [todo["title"] for todo in card["todos"]] == [f"Todo {i:02}" for i in range(22, 12, -1)]
    assert "relations" not in card and all("relations" not in todo for todo in card["todos"])
    assert card["todos"][0]["estimated_hours"] == 2

    goal_id = goal["id"]
    path = f"/api/goals/{goal_id}/todos"
    version = card["goal"]["row_version"]
    second = client.get(path, params={"version": version, "offset": card["next_offset"]}).json()
    assert second["next_offset"] == 20
    third = client.get(path, params={"version": version, "offset": second["next_offset"]}).json()
    assert third["next_offset"] is None
    assert [todo["title"] for todo in second["items"] + third["items"]] == [f"Todo {i:02}" for i in range(12, -1, -1)]
    assert client.get(path, params={"version": version + 1}).status_code == 409
    old_match = client.get("/api/goals", params={"view": "cards", "search": "Todo 00"}).json()["items"][0]
    assert old_match["todos"][0]["title"] == "Todo 00"
    assert len(client.get(f"/api/goals/{goal_id}").json()["todos"]) == 23
    assert client.get("/api/goals", params={"view": "cards", "limit": 1, "offset": 99}).json()["total"] == 2


@pytest.mark.parametrize("todo_count", [20, 23])
def test_browser_goal_cards_load_more_todos_on_demand_and_keep_edits(api, todo_count):
    from playwright.sync_api import expect, sync_playwright

    client, store, _ = api
    goal = seed_goal_card(store, todo_count)
    with sync_playwright() as playwright, playwright.chromium.launch(channel="chrome", headless=True) as browser:
        page = browser.new_page()
        page.set_default_timeout(5000)
        requests = []
        page.on("request", lambda request: requests.append(request.url))
        page.goto(f"{str(client.base_url).rstrip('/')}/#goals")
        card = page.locator(f"#goal-card-{goal['id']}")
        rows = card.locator(".fg-card-todo-row")
        expect(card.get_by_text(f"1 / {todo_count} 已完成")).to_be_visible()
        expect(rows).to_have_count(10)
        assert not any("/todos?" in request for request in requests)
        card.get_by_text(f"更多待办（{todo_count - 10} 项）").click()
        expect(rows).to_have_count(20)
        load_more = card.get_by_role("button", name="加载更多待办")
        if todo_count > 20:
            load_more.click()
        expect(rows).to_have_count(todo_count)
        expect(load_more).to_have_count(0)
        todo_urls = [url for url in requests if "/todos?" in url]
        expected_offsets = list(range(10, todo_count, 10))
        assert len(todo_urls) == len(expected_offsets)
        for url, offset in zip(todo_urls, expected_offsets, strict=True):
            assert f"offset={offset}&" in url
        card.get_by_role("button", name="编辑：Todo 00").click()
        editor = card.locator('form[data-form="fg-inline-progress-edit"]')
        editor.get_by_label("标题").fill("Edited while paginated")
        editor.get_by_role("button", name="保存").click()
        expect(card.get_by_text("Edited while paginated", exact=True)).to_be_visible()
        expect(rows).to_have_count(todo_count)
        page.locator('[data-input="goal-search"]').fill("Edited while paginated")
        expect(card.locator(".fg-todo-match").get_by_text("Edited while paginated", exact=True)).to_be_visible()


def test_journal_detail_persists_note_and_related_todo_edits(api):
    from playwright.sync_api import expect, sync_playwright

    client, store, _ = api
    raw = store.create("entries", {"content": "随手记的原始输入"})
    recording = str(uuid.uuid4())
    store.append_recording(recording, "user", raw["content"], 1)
    store.append_recording(recording, "assistant", "Siada 的追问", 2)
    snapshot = store.snapshot_recording(recording)
    store.files.save_sources(snapshot, [raw["id"]])
    entry = store.create("entries", {
        "content": "整理后的笔记正文", "record_type": "organized", "recording_session_path": str(snapshot),
    })
    goal = create(store, title="推进设计", first_todo="另一条记录的待办")["goal"]
    other = create(store, title="落实方案")["goal"]
    entry_path = f"/api/entries/{entry['id']}"

    with sync_playwright() as playwright, playwright.chromium.launch(channel="chrome", headless=True) as browser:
        page = browser.new_page(viewport={"width": 959, "height": 1030}, color_scheme="light")
        page.set_default_timeout(5000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(f"{str(client.base_url).rstrip('/')}/#journal/{entry['id']}")
        sheet = page.locator(".note-sheet")
        expect(sheet).to_have_css("width", "720px")
        expect(sheet).to_have_css("padding-inline-start", "48px")
        expect(page.locator(".note-toolbar")).to_have_css("width", "959px")
        assert sheet.bounding_box()["x"] == pytest.approx((959 - 720) / 2)
        expect(page.locator(".workspace-rail")).to_be_hidden()
        expect(page.get_by_text("Siada 的追问", exact=True)).to_be_visible()
        history = page.locator(".note-history summary")
        history.click()
        expect(page.get_by_text("Siada 的追问", exact=True)).to_be_hidden()
        history.click()

        page.get_by_label("记录标题").fill("独立标题")
        page.locator("[data-note-preview]").click()
        page.get_by_label("记录正文").fill("行内修改的正文")
        expect(page.locator("[data-note-status]")).to_have_text("已保存")
        assert client.get(entry_path).json()["entry"]["content"] == "行内修改的正文"
        page.get_by_role("button", name="标为重要", exact=True).click()
        expect(page.get_by_role("button", name="已标为重要", exact=True)).to_have_attribute("aria-pressed", "true")
        page.get_by_label("补充原始记录").fill("新补充的内容")
        page.get_by_label("补充原始记录").press("Enter")
        expect(page.locator("[data-note-history-count]")).to_have_text("3 条")

        page.get_by_role("button", name="切换关联目标").click()
        page.get_by_label("目标", exact=True).select_option(str(goal["id"]))
        page.get_by_role("button", name="保存关联").click()
        expect(page.locator("[data-note-goal-title]")).to_have_text(goal["title"])
        expect(page.locator("[data-note-todo]")).to_have_count(0)
        page.get_by_role("button", name="添加待办", exact=True).click()
        drawer = page.get_by_role("dialog", name="添加待办")
        drawer.get_by_label("待办标题").fill("完善设计")
        drawer.get_by_label("执行说明").fill("准备窄窗截图")
        drawer.get_by_label("类型标签").select_option("设计")
        drawer.get_by_role("button", name="添加待办", exact=True).click()
        expect(drawer).to_be_hidden()
        row = page.locator("[data-note-todo]")
        expect(row).to_have_count(1)
        todo_id = int(row.get_attribute("data-note-todo"))
        assert any(item["application_id"] == todo_id for item in client.get(entry_path).json()["application_references"])
        row.get_by_role("checkbox").check()
        expect(page.locator("[data-note-count]")).to_have_text("1 / 1 完成")
        row.get_by_label("待办说明").fill("宽窗和窄窗各一张")
        row.get_by_label("待办说明").press("Tab")
        row.get_by_label("排期").fill("2030-01-02")
        expect(row.get_by_text("2030-01-02", exact=True)).to_be_visible()
        expect(row.get_by_role("button", name="待办详情")).to_be_visible()
        row.get_by_role("button", name="待办详情").click()
        drawer = page.get_by_role("dialog", name="待办详情")
        expect(drawer.get_by_label("执行说明")).to_have_value("宽窗和窄窗各一张")
        drawer.get_by_role("button", name="关闭").click()
        row.hover()
        row.get_by_role("button", name="删除待办").click()
        expect(row).to_have_count(0)
        page.get_by_role("button", name="撤销").click()
        expect(row).to_have_count(1)

        page.reload()
        expect(page.get_by_label("记录标题")).to_have_value("独立标题")
        expect(page.locator("[data-note-preview]")).to_have_text("行内修改的正文")
        expect(page.get_by_text("新补充的内容", exact=True)).to_be_visible()
        expect(row.get_by_label("类型标签")).to_have_value("设计")
        expect(row.get_by_role("checkbox")).to_be_checked()
        page.set_viewport_size({"width": 390, "height": 844})
        expect(sheet).to_have_css("width", "358px")
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        row.get_by_role("button", name="待办详情").focus()
        row.get_by_role("button", name="删除待办").click()
        expect(page.get_by_role("button", name="撤销")).to_be_visible()
        expect(page.get_by_role("button", name="撤销")).to_be_hidden(timeout=9000)
        expect(page.locator("[data-note-count]")).to_have_text("0 / 0 完成")
        page.wait_for_function("""
          async (id) => (await fetch(`/api/progress/${id}`)).status === 404
        """, arg=todo_id)

        page.get_by_role("button", name="切换关联目标").click()
        page.get_by_label("目标", exact=True).select_option(str(other["id"]))
        page.get_by_role("button", name="保存关联").click()
        expect(page.locator("[data-note-goal-title]")).to_have_text(other["title"])
        page.get_by_role("link", name="所有随手记").click()
        expect(page.locator(".journal-home")).to_be_visible()
        expect(page.locator(".workspace-rail")).to_be_visible()
        assert errors == []


def test_journal_detail_only_loads_linked_todos_and_inline_history(api):
    from playwright.sync_api import expect, sync_playwright

    client, store, _ = api
    goal = create(store, first_todo="Unrelated todo")["goal"]
    recording = str(uuid.uuid4())
    store.append_recording(recording, "user", "Original input", 1)
    store.append_recording(recording, "assistant", "Original follow-up", 2)
    snapshot = store.snapshot_recording(recording)
    store.files.save_sources(snapshot, [])
    entry = store.create("entries", {
        "content": "Organized note", "record_type": "organized", "recording_session_path": str(snapshot),
    })
    entry_path = f"/api/entries/{entry['id']}"
    assert client.post(f"{entry_path}/goal-link", json={
        "goal_id": goal["id"], "expected_goal_id": None, "expected_versions": versions({"goal": goal}),
    }).status_code == 200
    goal = client.get(entry_path).json()["goal"]
    added = client.post(f"/api/goals/{goal['id']}/progress", json={
        "requestId": str(uuid.uuid4()), "parent_id": goal["id"], "progress_type": "todo",
        "source_entry_id": entry["id"], "position": None, "title": "Linked todo",
        "expected_versions": versions({"goal": goal}),
    })
    assert added.status_code == 201, added.text
    todo = added.json()["progress"]
    assert todo["position"] == 1
    assert client.get(f"{entry_path}/todos").json()["todos"] == [todo]
    assert client.get(entry_path).json()["linked_todos"] == [todo]
    assert client.get(f"{entry_path}/recording").json()["messages"][1]["content"] == "Original follow-up"

    with sync_playwright() as playwright, playwright.chromium.launch(channel="chrome", headless=True) as browser:
        page = browser.new_page()
        base_url = str(client.base_url).rstrip("/")
        page.goto(f"{base_url}/#journal")
        card_link = page.locator(f'[data-entry-id="{entry["id"]}"] [data-card-link]')
        expect(card_link).to_be_visible()
        requests = []
        page.on("request", lambda request: requests.append(request.url.removeprefix(base_url)))
        card_link.click()
        sheet = page.locator(".note-sheet")
        expect(sheet.get_by_text("Original follow-up", exact=True)).to_be_visible()
        expect(sheet.locator("[data-note-todo]")).to_have_count(1)
        expect(sheet.get_by_label("完成 Linked todo")).to_be_visible()
        assert [path for path in requests if path.startswith("/api/")] == [entry_path]
        sheet.get_by_label("完成 Linked todo").check()
        expect(sheet.locator("[data-note-count]")).to_have_text("1 / 1 完成")
        sheet.get_by_role("button", name="添加待办").click()
        drawer = page.get_by_role("dialog", name="添加待办")
        drawer.get_by_label("待办标题").fill("Another linked todo")
        drawer.get_by_role("button", name="添加待办").click()
        expect(drawer).to_be_hidden()
        expect(sheet.locator("[data-note-todo]")).to_have_count(2)
        row = sheet.locator("[data-note-todo]").filter(has=page.get_by_label("完成 Another linked todo"))
        row.get_by_label("待办说明").fill("Updated description")
        row.get_by_label("待办说明").press("Tab")
        expect(page.locator(".note-page [data-note-status]")).to_have_text("已保存")
        assert client.get(f"{entry_path}/todos").json()["todos"][-1]["content"] == "Updated description"
        row.get_by_role("button", name="删除").click()
        expect(sheet.locator("[data-note-todo]")).to_have_count(1)
        sheet.get_by_role("button", name="撤销").click()
        expect(sheet.locator("[data-note-todo]")).to_have_count(2)
        sheet.get_by_role("button", name="选择目标").click()
        expect(sheet.get_by_label("目标", exact=True)).to_be_enabled()


def test_listing_reads_page_details_once_and_matches_individual_snapshots(api, monkeypatch):
    client, store, goals = api
    active = create(store, title="A direction", first_todo="First todo")
    goal_id = active["goal"]["id"]
    empty_id = create(store, title="Empty direction")["goal"]["id"]
    matched_todo = store.create("goal_progress", {
        "progress_type": "todo", "parent_id": goal_id, "title": "Matching todo", "position": 1,
    }, expected_versions={("goals", goal_id): active["goal"]["row_version"]})
    tags = TagService(store)
    for name in ("First tag", "Second tag"):
        tag_id = tags.execute({"operation": "create", "name": name})["tag"]["id"]
        tags.execute({"operation": "link", "tag_id": tag_id, "application_type": "goal", "application_id": goal_id})
    for name in ("First source", "Second source"):
        detail = goals.detail(goal_id)
        assert client.post(f"/api/progress/{matched_todo['id']}/evidence", json={
            "requestId": str(uuid.uuid4()), "content": name,
            "expected_row_version": detail["todos"][1]["row_version"], "expected_versions": versions(detail),
        }).status_code == 201
    detail = goals.detail(empty_id)
    assert client.post(f"/api/goals/{empty_id}/evidence", json={
        "requestId": str(uuid.uuid4()), "content": "Evidence for a goal without todos",
        "expected_row_version": detail["goal"]["row_version"],
    }).status_code == 201
    expected = {key: goals.detail(key) for key in (goal_id, empty_id)}

    statements = []
    execute = SQLiteJournalDBService._execute

    def capture(self, sql, params):
        statements.append(sql)
        return execute(self, sql, params)

    monkeypatch.setattr(SQLiteJournalDBService, "_execute", capture)
    for key, detail in expected.items():
        statements.clear()
        response = client.get(f"/api/goals/{key}")
        assert response.status_code == 200
        assert response.json() == detail
        assert len(statements) == 2

    statements.clear()
    missing = client.get(f"/api/goals/{max(expected) + 1}")
    assert missing.status_code == 404

    statements.clear()
    options = client.get(f"/api/goals/{goal_id}/evidence-options").json()["items"]
    assert [item["content"] for item in options] == ["Second source", "First source"]
    assert len(statements) == 1

    for params, goal_ids in (({}, {goal_id, empty_id}), ({"search": "Matching"}, {goal_id}), ({"offset": 2}, set())):
        statements.clear()
        response = client.get("/api/goals", params=params)
        assert response.status_code == 200
        assert {item["goal"]["id"]: item for item in response.json()["items"]} == {
            key: expected[key] for key in goal_ids
        }
        assert len(statements) == (5 if goal_ids else 4)


def test_browser_goal_detail_loads_options_when_opened(api):
    from playwright.sync_api import expect, sync_playwright

    client, store, _ = api
    goal = create(store, first_todo="Draft")["goal"]
    note = store.create("entries", {"content": "Reusable progress"})
    TagService(store).execute({"operation": "create", "name": "Unbound tag"})
    detail_path = f"/api/goals/{goal['id']}"
    options_path = f"{detail_path}/evidence-options"
    with sync_playwright() as playwright, playwright.chromium.launch(channel="chrome", headless=True) as browser:
        page = browser.new_page()
        requests = []
        page.on("request", lambda request: requests.append(httpx.URL(request.url).path))
        with page.expect_response(lambda response: response.url.endswith("/api/topics/navigation")):
            page.goto(str(client.base_url).rstrip("/") + "/#goals")
        link = page.locator(f".fg-direction-grid h2 a[href='#goals/{goal['id']}']")
        expect(link).to_be_visible()
        requests.clear()
        link.click()
        expect(page.locator("#fg-goal-title")).to_have_text(goal["title"])
        assert [path for path in requests if path in {
            detail_path, options_path, "/api/entries", "/api/journal/tags", "/api/topics/navigation",
        }] == [detail_path]

        evidence = page.locator(".fg-add-evidence summary")
        evidence.click()
        expect(page.locator(f'select[name="entry_id"] option[value="{note["id"]}"]')).to_contain_text("Reusable progress")
        evidence.click()
        evidence.click()
        page.get_by_role("button", name="目标管理").click()
        page.get_by_text("管理标签", exact=True).click()
        expect(page.locator('datalist option[value="Unbound tag"]')).to_have_count(1)
        assert requests.count(options_path) == 1
        assert requests.count("/api/journal/tags") == 1


def test_browser_goal_and_todo_search_and_pagination(api):
    from playwright.sync_api import expect, sync_playwright

    client, store, _ = api
    goals = [
        create(store, title="周末安排" if number == 0 else f"写作计划 {number:02}",
               lifecycle="active" if number in (0, 2) else "pending",
               first_todo="写作计划提纲" if number == 0 else None)["goal"]
        for number in range(22)
    ]
    parent = goals[0]["id"]
    for number in range(10):
        version = store.get("goals", parent)["row_version"]
        store.create("goal_progress", {
            "progress_type": "todo", "parent_id": parent, "title": f"周末待办 {number:02}",
        }, expected_versions={("goals", parent): version})
    other = create(store, title="其他目标", lifecycle="active", content="写作计划")["goal"]
    tags = TagService(store)
    tag = tags.execute({"operation": "create", "name": "个人"})["tag"]
    for goal in (goals[0], goals[1], other):
        tags.execute({"operation": "link", "tag_id": tag["id"],
                      "application_type": "goal", "application_id": goal["id"]})
    with store.transaction() as db:
        db.write("UPDATE goals SET updated_at='2026-01-01 00:00:00'")
        db.write("UPDATE goal_progress SET created_at='2026-01-01 00:00:00' WHERE title='写作计划提纲'")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(f"{str(client.base_url).rstrip('/')}/#goals")
            titles = page.locator(".fg-direction-card h2")
            search = page.get_by_role("searchbox", name="搜索目标或待办名称")
            previous = page.get_by_role("button", name="上一页")
            next_page = page.get_by_role("button", name="下一页")
            pagination = page.get_by_role("navigation", name="目标列表分页")
            match_row = page.locator(".fg-card-todo-row").filter(has_text="写作计划提纲")
            other_row = page.locator(".fg-card-todo-row").filter(has_text="周末待办 00")
            highlighted = page.locator(".fg-todo-match")
            title_only_heading = page.get_by_role("heading", name=goals[1]["title"], exact=True)
            title_only_card = page.locator(".fg-direction-card").filter(has=title_only_heading)
            expect(titles).to_have_count(20)
            expect(titles.first).to_have_text(other["title"])
            expect(previous).to_be_disabled()
            next_page.click()
            expect(titles).to_have_text([goal["title"] for goal in reversed(goals[:3])])
            expect(next_page).to_be_disabled()
            expect(match_row).to_be_hidden()
            expect(highlighted).to_have_count(0)
            title_only_background = title_only_card.evaluate("(card) => getComputedStyle(card).backgroundColor")

            search.fill("  写作计划  ")
            expect(pagination).to_contain_text("1–20 / 22 个目标")
            expect(search).to_be_focused()
            expect(page.get_by_role("button", name="搜索", exact=True)).to_have_count(0)
            expect(titles.first).to_have_text(goals[-1]["title"])
            next_page.click()
            expect(pagination).to_contain_text("21–22 / 22 个目标")
            expect(titles).to_have_text([goal["title"] for goal in reversed(goals[:2])])
            expect(title_only_card).to_have_css("background-color", title_only_background)
            expect(highlighted).to_have_count(1)
            expect(match_row).to_be_visible()
            expect(match_row).to_have_css("background-color", "rgb(238, 229, 245)")
            expect(other_row).to_have_css("background-color", "rgba(0, 0, 0, 0)")
            expect(next_page).to_be_disabled()
            previous.click()
            expect(titles).to_have_count(20)

            page.get_by_role("button", name="进行中", exact=True).click()
            expect(titles).to_have_text([goals[2]["title"], goals[0]["title"]])
            page.get_by_label("标签", exact=True).select_option(str(tag["id"]))
            page.get_by_role("button", name="筛选", exact=True).click()
            expect(titles).to_have_text([goals[0]["title"]])
            search.press("Escape")
            expect(search).to_have_value("")
            expect(titles).to_have_text([other["title"], goals[0]["title"]])
            expect(highlighted).to_have_count(0)
            expect(match_row).to_be_hidden()
            expect(search).to_be_focused()
            expect(page.get_by_label("标签", exact=True)).to_have_value(str(tag["id"]))

            search.fill("无匹配结果")
            expect(page.locator(".fg-empty")).to_contain_text("换一个关键词")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            page.get_by_role("button", name="查看全部目标").click()
            expect(titles).to_have_count(20)
            expect(search).to_have_value("")
            expect(previous).to_be_disabled()
        finally:
            browser.close()


def test_browser_goal_tags_filter_and_detail(api):
    from playwright.sync_api import expect, sync_playwright

    client, store, _ = api
    tags = TagService(store)
    first_tag = tags.execute({"operation": "create", "name": "Notebook"})["tag"]
    second_tag = tags.execute({"operation": "create", "name": "Memory"})["tag"]
    first = create(store, title="First tagged goal", lifecycle="active", category="Legacy")["goal"]
    second = create(store, title="Second tagged goal", lifecycle="pending")["goal"]
    for tag, goal in ((first_tag, first), (second_tag, first), (second_tag, second)):
        tags.execute({"operation": "link", "tag_id": tag["id"],
                      "application_type": "goal", "application_id": goal["id"]})
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(str(client.base_url).rstrip("/") + "/#goals")
            expect(page.locator(".fg-direction-card")).to_have_count(2)
            expect(page.get_by_label("标签", exact=True)).to_be_visible()
            expect(page.locator(".fg-direction-card").filter(has_text=first["title"]).locator(".fg-category")).to_have_text("Notebook · Memory")
            expect(page.locator(".fg-page")).not_to_contain_text("未分类")
            expect(page.locator(".fg-page")).not_to_contain_text("Legacy")
            page.locator("#fg-tag").select_option(str(first_tag["id"]))
            page.get_by_role("button", name="筛选", exact=True).click()
            expect(page.locator(".fg-direction-card")).to_have_count(1)
            expect(page.locator(".fg-direction-card h2")).to_have_text(first["title"])
            page.locator('[data-action="fg-status"][data-value="pending"]').click()
            expect(page.locator(".fg-empty")).to_contain_text("换一个状态或标签")
            page.get_by_role("button", name="查看全部目标").click()
            expect(page.locator(".fg-direction-card")).to_have_count(2)
            expect(page.locator("#fg-tag")).to_have_value("")
            page.set_viewport_size({"width": 390, "height": 844})
            page.locator("#fg-tag").select_option(str(second_tag["id"]))
            page.get_by_role("button", name="筛选", exact=True).click()
            expect(page.locator(".fg-direction-card")).to_have_count(2)
            expect(page.locator("#fg-tag")).to_have_value(str(second_tag["id"]))
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            page.locator(f'a[href="#goals/{first["id"]}"]').filter(has_text="目标详情").click()
            expect(page.locator(".fg-detail .fg-heading .fg-category")).to_have_text("Notebook · Memory")
            page.reload()
            expect(page.locator(".fg-detail .fg-heading .fg-category")).to_have_text("Notebook · Memory")
            assert not errors, errors
        finally:
            browser.close()


def test_browser_long_goal_todos_sort_and_keep_completed_history(api):
    from playwright.sync_api import expect, sync_playwright

    client, store, _ = api
    goal_id = create(store)["goal"]["id"]
    todo_ids = {}
    folded_details = "Details for task 5\n\n- Keep **Markdown**"
    for number in range(1, 12):
        goal_version = {("goals", goal_id): store.get("goals", goal_id)["row_version"]}
        todo = store.create("goal_progress", {
            "progress_type": "todo", "parent_id": goal_id, "position": number,
            "title": f"Task {number}",
            "content": {5: folded_details, 11: ""}.get(number, f"Details for task {number}"),
        }, expected_versions=goal_version)
        todo_ids[number] = todo["id"]
        if number <= 5:
            store.update("goal_progress", todo["id"], {"status": "done"},
                         expected_row_version=todo["row_version"],
                         expected_versions={("goals", goal_id): store.get("goals", goal_id)["row_version"]})
    with store.transaction() as db:
        for number, todo_id in todo_ids.items():
            db.write("UPDATE goal_progress SET created_at=? WHERE id=?",
                     (f"2026-01-{number:02d} 09:00:00", todo_id))
            if number <= 5:
                db.write("UPDATE goal_progress SET completed_at=? WHERE id=?",
                         (f"2026-02-{6 - number:02d} 09:00:00", todo_id))

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844},
                                    permissions=["clipboard-read", "clipboard-write"])
            page.goto(f"{str(client.base_url).rstrip('/')}/#goals")
            card = page.locator(".fg-card-todos")
            summary = page.get_by_text("更多待办（1 项）", exact=True)
            expect(summary).to_be_visible()
            expect(card.get_by_role("checkbox")).to_have_count(10)
            assert card.get_by_role("checkbox").evaluate_all(
                "(boxes) => boxes.map((box) => box.getAttribute('aria-label'))"
            ) == [f"Task {number}" for number in (11, 10, 9, 8, 7, 6, 1, 2, 3, 4)]
            expect(card).to_contain_text("5 / 11 已完成")
            expect(card.get_by_role("button", name="复制：", exact=False)).to_have_count(10)
            card.get_by_role("button", name="复制：Task 11", exact=True).click()
            expect(page.get_by_text("已复制待办。", exact=True)).to_be_visible()
            assert page.evaluate("navigator.clipboard.readText()") == "实现“Task 11”待办事项"
            page.get_by_role("button", name="关闭提示").click()
            summary.focus()
            page.keyboard.press("Enter")
            expect(card.get_by_role("checkbox", name="Task 5", exact=True)).to_be_checked()
            expect(card.get_by_role("button", name="实现：Task 5", exact=True)).to_be_disabled()
            card.get_by_role("button", name="复制：Task 5", exact=True).click()
            expect(page.get_by_text("已复制待办。", exact=True)).to_be_visible()
            assert page.evaluate("navigator.clipboard.readText()") == f"实现“Task 5”待办事项\n\n待办说明：\n{folded_details}"
            assert page.evaluate("location.hash") == "#goals"
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")

            page.get_by_role("link", name="目标详情：Practice").click()
            expect(summary).to_be_visible()
            detail = page.locator(".fg-todos")
            expect(detail.get_by_role("checkbox")).to_have_count(10)
            summary.click()
            expect(detail.get_by_text("Details for task 5")).to_be_visible()
            history = detail.locator(".fg-todo-overflow")
            expect(history.locator(f'a[href="#progress/{todo_ids[5]}"]')).to_be_visible()
            expect(history.get_by_role("checkbox", name="Task 5", exact=True)).to_be_checked()
            assert store.get("goal_progress", todo_ids[5])["completed_at"] == "2026-02-01 09:00:00"
            history.get_by_role("checkbox", name="Task 5", exact=True).uncheck()
            expect(page.locator(".fg-detail-progress")).to_contain_text("4 / 11 个待办已完成")
            expect(detail.get_by_role("checkbox", name="Task 5", exact=True)).not_to_be_checked()
            expect(history.get_by_role("checkbox", name="Task 4", exact=True)).to_be_checked()
            assert store.get("goal_progress", todo_ids[5])["status"] == "todo"
            assert len(store.goal_detail(goal_id)["todos"]) == 11
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        finally:
            browser.close()


def test_browser_direct_todos_completion_conflicts_edits_and_evidence(api, tmp_path):
    client, store, _ = api
    chrome = shutil.which("chromium") or "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    if not Path(chrome).is_file():
        pytest.skip("Chrome is required")
    detail = create(store, first_todo="Write a page")
    goal_id, todo_id = detail["goal"]["id"], detail["todos"][0]["id"]
    source_id = store.create("entries", {"content": "Original idea"})["id"]
    store.relate({"application_type": "todo", "application_id": todo_id, "entry_id": source_id},
                 expected_versions={("goals", goal_id): detail["goal"]["row_version"],
                                    ("goal_progress", todo_id): detail["todos"][0]["row_version"]})
    profile = tmp_path / "chrome"
    process = subprocess.Popen([
        chrome, "--headless=new", "--no-first-run", "--no-default-browser-check",
        "--disable-background-networking", f"--user-data-dir={profile}", "--remote-debugging-port=0", "about:blank",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 10
        while not (profile / "DevToolsActivePort").exists():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        port = (profile / "DevToolsActivePort").read_text().splitlines()[0]
        tab = next(t for t in httpx.get(f"http://127.0.0.1:{port}/json/list").json() if t["type"] == "page")
        with connect(tab["webSocketDebuggerUrl"]) as socket:
            sequence = 0
            def command(method, params=None):
                nonlocal sequence
                sequence += 1
                socket.send(json.dumps({"id": sequence, "method": method, "params": params or {}}))
                while True:
                    response = json.loads(socket.recv(timeout=10))
                    if response.get("id") == sequence:
                        assert "error" not in response, response
                        return response.get("result", {})
            def evaluate(expression):
                result = command("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True})
                assert "exceptionDetails" not in result, result
                return result["result"].get("value")
            def wait(expression):
                deadline = time.monotonic() + 8
                while not evaluate(expression):
                    assert time.monotonic() < deadline, evaluate("document.body.innerText")
                    time.sleep(0.02)
            command("Page.enable")
            command("Page.navigate", {"url": str(client.base_url) + "/#goals"})
            wait("!!document.querySelector('.fg-card-todos input')")
            assert "里程碑" not in evaluate("document.body.innerText")
            assert "0 / 1 已完成" in evaluate("document.querySelector('.fg-card-todo-progress').innerText")
            evaluate("document.querySelector('[data-action=fg-toggle-todo]').click()")
            wait("!!document.querySelector('[data-action=fg-toggle-todo]:checked:not(:disabled)')")
            assert store.get("goals", goal_id)["lifecycle"] == "completed"
            command("Page.reload")
            wait("!!document.querySelector('[data-action=fg-toggle-todo]:checked')")
            evaluate("document.querySelector('[data-action=fg-toggle-todo]').click()")
            wait("!!document.querySelector('[data-action=fg-toggle-todo]:not(:checked):not(:disabled)')")
            assert store.get("goals", goal_id)["lifecycle"] == "active"
            evaluate(f"location.hash='#goals/{goal_id}'")
            wait("!!document.querySelector('.fg-todo')")
            command("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True})
            assert evaluate("document.documentElement.scrollWidth <= innerWidth")
            goal = store.get("goals", goal_id)
            store.update("goals", goal_id, {"content": "Concurrent edit"}, expected_row_version=goal["row_version"])
            evaluate("document.querySelector('.fg-todo input').click()")
            wait("document.body.innerText.includes('待办未能保存')")
            assert evaluate("!document.querySelector('.fg-todo input').checked")
            command("Page.reload")
            wait("!!document.querySelector('.fg-todo')")
            evaluate(f"document.querySelector('[data-action=fg-edit-progress][data-id=\"{todo_id}\"]').click()")
            wait("!!document.querySelector('[data-form=fg-inline-progress-edit]')")
            evaluate("document.querySelector('[data-form=fg-inline-progress-edit] [name=title]').value='Revised task'")
            evaluate("document.querySelector('[data-form=fg-inline-progress-edit]').requestSubmit()")
            wait("!!document.querySelector('.fg-todo strong') && document.querySelector('.fg-todo strong').innerText==='Revised task'")
            evaluate("document.querySelector('[data-action=fg-add-progress]').click()")
            wait("!!document.querySelector('[data-form=fg-inline-progress-create]')")
            evaluate("document.querySelector('[data-form=fg-inline-progress-create] [name=title]').value='Another task'")
            evaluate("document.querySelector('[data-form=fg-inline-progress-create]').requestSubmit()")
            wait("document.querySelectorAll('.fg-todo').length===2")
            assert len(store.goal_detail(goal_id)["todos"]) == 2
            evaluate(f"""document.querySelector('a[href="#progress/{todo_id}"]').click()""")
            wait("document.querySelector('.fg-todo-detail h1')?.innerText==='Revised task'")
            assert evaluate("document.querySelector('.fg-todo-markdown').innerText") == "暂无详情。"
            assert evaluate("document.querySelectorAll('.fg-todo-context > details[open]').length") == 0
            evaluate("document.querySelector('.fg-todo-context > details summary').click()")
            assert evaluate(f"""!!document.querySelector('details[open] a[href="#journal/{source_id}"]')""")
            evaluate("document.querySelector('.fg-todo-context > details:last-child > summary').click()")
            evaluate("document.querySelector('.fg-add-evidence > summary').click()")
            evaluate("document.querySelector('[data-form=fg-evidence] [name=content]').value='A page is written'")
            evaluate("document.querySelector('[data-form=fg-evidence] [name=complete]').checked=true")
            evaluate("document.querySelector('[data-form=fg-evidence]').requestSubmit()")
            wait("document.querySelector('.fg-todo-detail .fg-eyebrow')?.innerText==='已完成'")
            assert store.get("goal_progress", todo_id)["status"] == "done"
            evidence = next(entry for entry in store.related_entries("todo", todo_id) if entry["id"] != source_id)
            completed_at = store.get("goal_progress", todo_id)["completed_at"]
            assert store.get("goals", goal_id)["lifecycle"] == "active"

            edit = "document.querySelector('.fg-todo-detail [data-action=fg-edit-progress]').click()"
            editor = "document.querySelector('.fg-todo-detail [data-form=fg-inline-progress-edit]')"
            evaluate(edit)
            assert evaluate("document.activeElement.name") == "title"
            evaluate(f"{editor}.elements.title.value='Discard this'")
            evaluate(f"{editor}.querySelector('[data-action=fg-cancel-edit]').click()")
            assert evaluate("document.querySelector('.fg-todo-detail h1').innerText") == "Revised task"
            evaluate(edit)
            assert evaluate(f"{editor}.elements.title.value") == "Revised task"
            body = "Revised details\n\n- **First step**\n- [Unsafe link](javascript:alert%281%29)"
            evaluate(f"{editor}.elements.title.value='Final task'")
            evaluate(f"{editor}.elements.content.value={json.dumps(body)}")
            goal = store.get("goals", goal_id)
            store.update("goals", goal_id, {"content": "Another edit"}, expected_row_version=goal["row_version"])
            evaluate(f"{editor}.requestSubmit()")
            wait(f"!!{editor}?.querySelector('.fg-error [data-action=fg-reload]')")
            evaluate(f"{editor}.querySelector('.fg-error [data-action=fg-reload]').click()")
            wait(f"{editor}?.elements.title.value==='Final task'")
            assert evaluate(f"{editor}.elements.content.value") == body
            evaluate(f"{editor}.requestSubmit()")
            wait("document.querySelector('.fg-todo-detail h1')?.innerText==='Final task'")
            command("Page.reload")
            wait("document.querySelector('.fg-todo-detail h1')?.innerText==='Final task'")
            assert evaluate("document.querySelector('.fg-todo-markdown li strong').innerText") == "First step"
            assert not evaluate("!!document.querySelector('.fg-todo-markdown a[href^=\"javascript:\"]')")
            assert evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert evaluate(f"""!!document.querySelector('details a[href="#journal/{source_id}"]')""")
            assert evaluate(f"""!!document.querySelector('details a[href="#journal/{evidence["id"]}"]')""")
            row = store.get("goal_progress", todo_id)
            assert (row["title"], row["content"], row["status"], row["completed_at"]) == (
                "Final task", body, "done", completed_at)
    finally:
        process.terminate()
        process.wait(timeout=5)