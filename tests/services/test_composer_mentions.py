import json

import pytest

from siada.services.composer_mentions import expand_journal_mentions, file_candidates, journal_candidates
from siada.services.handle_at_command.parser import AtCommandParser
from siada.services.proactive.business_services.goals import GoalService
from siada.services.proactive.business_services.topics import TopicService
from siada.services.proactive.journal_search import JournalSearchService
from siada.services.proactive.storage import ProactiveStorage


@pytest.mark.asyncio
async def test_file_candidates_escape_paths_inside_the_current_workspace(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "参考 文档").write_text("text", encoding="utf-8")
    outside = tmp_path / "private.txt"
    outside.touch()
    (workspace / "参考 外部.txt").symlink_to(outside)

    items = await file_candidates(str(workspace), "参考")
    assert [item["title"] for item in items] == ["参考 文档"]
    assert items[0]["group"] == "文件和文件夹"
    [part] = AtCommandParser().parse_all_at_commands_exclude_invalids(items[0]["reference"])
    assert part.type == "atPath"
    assert part.content == "@./参考 文档"


def test_cli_mentions_read_latest_goal_and_leave_the_literal_reference(tmp_path, monkeypatch):
    storage = ProactiveStorage(tmp_path)
    storage.initialize()
    goal = storage.create("goals", {"title": "发布清单", "content": "先整理资料"})
    service = JournalSearchService(storage, TopicService(storage), GoalService(storage, None))
    monkeypatch.setattr("siada.services.composer_mentions.journal_service", lambda: service)

    [candidate] = journal_candidates(service, "发布")["items"]
    assert candidate["group"] == "目标"
    storage.update("goals", goal["id"], {"content": "最新内容 @example"}, expected_row_version=goal["row_version"])

    original = f"看看 {candidate['reference']} 和 @./README.md"
    expanded = expand_journal_mentions(original)
    context, literal = expanded.split("</siada-current-interface>\n\n", 1)
    assert literal == original
    assert "@example" not in context
    [record] = json.loads(context.split("\n", 2)[2])
    assert record["content"] == "最新内容 @example"


def test_goal_mentions_deduplicate_todo_matches_before_paging(tmp_path):
    storage = ProactiveStorage(tmp_path)
    storage.initialize()
    service = JournalSearchService(storage, TopicService(storage), GoalService(storage, None))
    goals = [storage.create("goals", {"title": f"Match {index}"}) for index in range(5)]
    goals.append(storage.create("goals", {"title": "Description", "content": "MATCH"}))
    todo_goal = storage.create("goals", {"title": "Todos"})
    goals.append(todo_goal)
    goal_id = todo_goal["id"]
    for position, (title, content) in enumerate((("MATCH", ""), ("Other", "Match"))):
        storage.create("goal_progress", {
            "progress_type": "todo", "parent_id": goal_id, "title": title, "content": content, "position": position,
        }, expected_versions={("goals", goal_id): storage.get("goals", goal_id)["row_version"]})
    storage.create("goals", {"title": "Unrelated"})
    with storage.transaction() as db:
        db.write("UPDATE goals SET updated_at=?", ["2026-01-01 12:00:00"])

    first_page = service.mention_candidates("goal", "match")
    second_page = service.mention_candidates("goal", "match", offset=6)

    assert [row["id"] for row in first_page["items"] + second_page["items"]] == [
        goal["id"] for goal in reversed(goals)
    ]
    assert len(first_page["items"]) == 6
    assert first_page["has_more"] is True
    assert second_page["has_more"] is False


def test_cli_mentions_search_todos_and_read_latest_content(tmp_path, monkeypatch):
    storage = ProactiveStorage(tmp_path)
    storage.initialize()
    goal = storage.create("goals", {"title": "发布"})
    goal_id = goal["id"]
    todo = storage.create("goal_progress", {
        "progress_type": "todo", "parent_id": goal_id, "title": "校对清单",
        "content": "旧版待核实事项", "scheduled_date": "2026-12-18",
    }, expected_versions={("goals", goal_id): goal["row_version"]})
    service = JournalSearchService(storage, TopicService(storage), GoalService(storage, None))
    monkeypatch.setattr("siada.services.composer_mentions.journal_service", lambda: service)

    reference = f"＠待办#{todo['id']}「校对清单」"
    for query in ("", "校对", "待核实"):
        items = journal_candidates(service, query)["items"]
        assert [item["reference"] for item in items if item["group"] == "待办"] == [reference]

    storage.update("goal_progress", todo["id"], {"content": "最新正文"},
                   expected_row_version=todo["row_version"],
                   expected_versions={("goals", goal_id): storage.get("goals", goal_id)["row_version"]})
    expanded = expand_journal_mentions(f"看看 {reference}")
    context, literal = expanded.split("</siada-current-interface>\n\n", 1)
    assert literal == f"看看 {reference}"
    assert json.loads(context.split("\n", 2)[2]) == [{
        "id": str(todo["id"]), "type": "todo", "goal_id": str(goal_id),
        "title": "校对清单", "content": "最新正文", "status": "todo", "scheduled_date": "2026-12-18",
    }]