"""The navigation index uses real tag relations and saved update times."""

import httpx
import pytest

from siada.services.proactive.storage import ProactiveStorage
from siada.services.proactive.tags import TagService
from siada.services.proactive.business_services.topics import TopicService


def test_navigation_recency_shared_topics_and_goal_isolation(tmp_path, monkeypatch):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    tags = TagService(store)
    service = TopicService(store)
    assert service.navigation() == {"items": []}
    first, second, empty = [
        tags.execute({"operation": "create", "name": name})["tag"]
        for name in ("First", "Second", "Empty")
    ]
    topics = [store.create("topics", {"name": name}) for name in ("Earlier", "Later", "Unassigned")]
    goal = store.create("goals", {"title": "Goal"})
    for tag, kind, object_id in (
        (first, "topic", topics[0]["id"]),
        (first, "topic", topics[1]["id"]),
        (second, "topic", topics[1]["id"]),
        (empty, "goal", goal["id"]),
    ):
        tags.execute({"operation": "link", "tag_id": tag["id"],
                      "application_type": kind, "application_id": object_id})
    with store.transaction() as db:
        db.write("UPDATE tags SET updated_at='2026-01-01 00:00:00'")
        db.write("UPDATE topics SET updated_at='2026-02-01 00:00:00'")
        db.write("UPDATE topics SET updated_at='2026-02-02 00:00:00' WHERE id=?", (topics[1]["id"],))
        db.write("UPDATE goals SET updated_at='2026-12-01 00:00:00'")
        db.write("UPDATE application_tag_relations SET create_time='2026-01-02 00:00:00'")
    items = service.navigation()["items"]
    assert [tag["id"] for tag in items] == [second["id"], first["id"], empty["id"]]
    assert [topic["id"] for topic in items[1]["topics"]] == [topics[1]["id"], topics[0]["id"]]
    assert items[0]["topics"] == [items[1]["topics"][0]]
    assert items[2]["topics"] == []
    assert items[2]["updated_at"] == "2026-01-01 00:00:00"
    assert all(set(topic) == {"id", "name", "updated_at"} for tag in items for topic in tag["topics"])
    with store.transaction() as db:
        db.write("""UPDATE application_tag_relations SET create_time='2026-03-01 00:00:00'
                      WHERE tag_id=? AND application_type='topic'""", (first["id"],))
    assert service.navigation()["items"][0]["id"] == first["id"]
    assert service.navigation()["items"][0]["updated_at"] == "2026-03-01 00:00:00"
    # A manual content save updates its topic and both levels of the index.
    monkeypatch.setattr("siada.services.proactive.storage.now", lambda: "2026-04-01 00:00:00")
    store.publish_file("topics", topics[0]["id"], "content", "# Updated")
    assert service.navigation()["items"][0]["id"] == first["id"]
    assert service.navigation()["items"][0]["topics"][0]["id"] == topics[0]["id"]
    with store.transaction() as db:
        db.write("UPDATE tags SET updated_at='2026-12-02 00:00:00' WHERE id=?", (empty["id"],))
    assert service.navigation()["items"][0]["id"] == empty["id"]
    tags.execute({"operation": "unlink", "tag_id": first["id"],
                  "application_type": "topic", "application_id": topics[0]["id"]})
    store.delete("topics", topics[1]["id"])
    assert all(tag["topics"] == [] for tag in service.navigation()["items"])


@pytest.mark.asyncio
async def test_navigation_http_does_not_match_topic_id_route(tmp_path):
    from siada.agent_hub.proactive.web.app import create_app
    from siada.agent_hub.proactive.web.resources import locate_public_directory
    from siada.agent_hub.proactive.web.services import ProactiveWebServices

    service = ProactiveWebServices(tmp_path)
    await service.initialize()
    service.start()
    try:
        tags = TagService(service.runtime.storage)
        tag = await service.runtime.call(tags.execute, {"operation": "create", "name": "Index"})
        topic = await service.runtime.call(service.runtime.storage.create, "topics", {"name": "Topic"})
        await service.runtime.call(tags.execute, {
            "operation": "link", "tag_id": tag["tag"]["id"],
            "application_type": "topic", "application_id": topic["id"],
        })
        app = create_app(locate_public_directory(), 80, lambda: {}, service.configure_routes)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            response = await client.get("/api/topics/navigation")
            assert response.status_code == 200
            assert response.json() == service.topics.navigation()
            assert response.json()["items"][0]["topics"][0]["id"] == topic["id"]
            assert (await client.get(f"/api/topics/{topic['id']}/content")).status_code == 200
    finally:
        await service.close()