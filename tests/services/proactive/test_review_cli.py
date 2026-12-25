import json

import pytest

from siada.services import session_jsonl
from siada.services.proactive import review_cli
from siada.services.proactive.reviews import DailyReviewGenerate, ReviewService
from tests.services.proactive.test_review_summaries import store, summarize
from tests.services.proactive.test_reviews import edit_body, ready, write_review_snapshot

DAY = "2026-10-20"
SID = "1792400000000-1234abcd"


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(review_cli, "get_conf_section", lambda _: {"enabled": True})


def history(home, rows, sid=SID):
    folder = home / "data" / "tmp" / "project" / "sessions" / sid
    folder.mkdir(parents=True)
    events = [session_jsonl.message_event(
        {"role": role, "content": text}, seq=i + 1, index=i, source="backend", observed_at=time
    ) for i, (time, role, text) in enumerate(rows)]
    (folder / session_jsonl.HISTORY_JSONL).write_text("\n".join(map(json.dumps, events)))


def test_cli_only_and_mixed(store, tmp_path):
    history(tmp_path, [
        ("2026-10-19T15:59:59Z", "user", "<user_input>昨天</user_input>"),
        ("2026-10-19T16:00:00Z", "user", "<user_input>修复搜索\npassword=hidden</user_input>"),
        ("2026-10-20T01:00:00Z", "assistant", "正在读取"),
        ("2026-10-20T01:00:01Z", "tool", "代码"),
        ("2026-10-20T01:00:02Z", "assistant", [{"type": "output_text", "text": "已验证"}]),
        ("2026-10-20T16:00:00Z", "assistant", "明天"),
    ])
    service = ReviewService(store)
    preview = service.generation_sources("daily", DAY)
    assert preview["has_cli"] and not preview["items"] and "修复" not in str(preview)
    snapshot = service.prepare_daily(DailyReviewGenerate(date=DAY))
    assert snapshot["cli_activity"]["sessions"] == ["00:00:00 请求 修复搜索  回复 已验证"]
    daily = write_review_snapshot(store, snapshot, {"content": "搜索已验证"})
    assert not daily["sources"] and daily["statistics"]["entries"] == 0
    service.edit(daily["id"], edit_body(daily, "搜索验证成功"))
    weekly = summarize(store, "weekly", DAY, [DAY], "搜索")
    assert weekly["source_review_ids"] == [daily["id"]]
    monthly = summarize(store, "monthly", DAY, ["2026-10-19"], "汇总")
    assert monthly["source_review_ids"] == [weekly["id"]]
    entry = ready(store)
    snapshot = service.prepare_daily(DailyReviewGenerate(date=DAY))
    assert snapshot["cli_activity"] and snapshot["entries"][0]["id"] == entry["id"]
    assert write_review_snapshot(store, snapshot, {"content": "补记"})["id"] == daily["id"]


def test_event_matching_budget_and_opt_out(tmp_path, monkeypatch):
    history(tmp_path, [("2026-10-20T10:00:00Z", "user", "<user_input>整理</user_input>")])
    root = tmp_path / "workspace" / "memory"
    (root / "events").mkdir(parents=True)
    (root / "session").mkdir()
    (root / "session" / "one.md").write_text(f"- **Session ID**: {SID}")
    (root / "events" / f"{DAY}-sample.md").write_text("整理完成\n## Source Session Path\nsession/one.md")
    assert review_cli.cli_evidence(tmp_path, DAY) == {"events": ["整理完成"], "sessions": []}
    for n in range(30):
        history(tmp_path, [("2026-10-20T10:00:00Z", "user", f"<user_input>{n}{'测' * 300}</user_input>")],
                f"1792400000000-{n:08x}")
    data = review_cli.cli_evidence(tmp_path, DAY)
    assert len(data["sessions"]) == 30
    assert sum(map(review_cli.estimate, data["sessions"])) <= review_cli.SESSION_BUDGET
    monkeypatch.setattr(review_cli, "get_conf_section", lambda _: {"enabled": False})
    assert not review_cli.cli_evidence(tmp_path, DAY)


def test_event_retains_followup_and_earlier_intent(tmp_path):
    rows = []
    for i in range(8):
        rows.extend([(f"{DAY}T01:0{i}:00Z", "user", f"<user_input>需求{i}</user_input>"),
                     (f"{DAY}T01:0{i}:01Z", "assistant", "实现" * 400 + f"验证{i}")])
    history(tmp_path, rows)
    history(tmp_path, [(f"{DAY}T02:00:00Z", "user", "<user_input>我已提交这个改动</user_input>")],
            "1792400000001-1234abcd")
    root = tmp_path / "workspace" / "memory"
    (root / "events").mkdir(parents=True)
    (root / "session").mkdir()
    (root / "session" / "one.md").write_text(f"**Session ID**: {SID}")
    (root / "events" / f"{DAY}-one.md").write_text(
        "当时未提交\n" + "背景" * 500 + "结束\n## Source Session Path\nsession/one.md")
    activity = review_cli.cli_evidence(tmp_path, DAY)
    assert activity["events"][0].endswith("结束")
    first, last = activity["sessions"]
    assert first.index("需求0") < first.index("验证7")
    assert "10:00:00 请求 我已提交" in last


def test_budget_lends_unused_capacity_and_preserves_both_ends():
    long = "开始" + "中" * 100_000 + "最终验证"
    result = review_cli.fit_items([long, "短会话", long], 56_000, 16_000)
    assert len(result) == 2 and result[1] == "短会话"
    assert result[0].startswith("开始") and result[0].endswith("最终验证")
    assert 50_000 < sum(map(review_cli.estimate, result)) <= 56_000

    turns = "原始需求\n" + "过程" * 2000 + "\n用户更正为方案二\n" + "细节" * 2000 + "\n已完成"
    excerpt, short = review_cli.fit_items([turns, "另一个会话"], 512, 16_000)
    assert "用户更正为方案二" in excerpt and short == "另一个会话"
    assert excerpt.startswith("原始需求") and excerpt.endswith("已完成")


def test_cli_only_request_recounts_after_model_specific_reduction():
    from siada.services.proactive.review_budget import daily_request

    task = {"storage": {}, "trigger_content": {"content": []},
            "cli_activity": {"events": ["摘要" * 1000], "sessions": ["工作" * 36000 + "结果"]}}
    _, message = daily_request(task, {}, lambda *_: 100, count_material=lambda text: len(text) * 2)
    activity = json.loads(message.split("## Task data\n")[1])["task"]["cli_activity"]
    assert activity["events"] and activity["sessions"][0].endswith("结果")
    assert len(json.dumps([None, activity], ensure_ascii=False)) * 2 <= 96_000


def test_daily_request_budget_protects_primary_evidence():
    from siada.services.proactive.review_budget import daily_request, prepare_daily_context
    from siada.services.proactive.models import ProactiveError

    task = {"storage": {"recent_background": {"entries": [{"content": "历史" * 7000}]}},
            "reference": {"memory": {"user": ["偏好" * 3000]}},
            "start_date": DAY, "trigger_content": {"content": [{"id": 1, "content": "当天记录"}]},
            "completed_actions": [{"title": "完成事实"}],
            "cli_activity": {"events": ["阶段结果" * 1000], "sessions": ["过程" * 60000 + "最终结果"]}}
    current = {"id": 2, "content": "旧日报" * 4000, "start_date": DAY, "end_date": DAY, "review_type": "daily"}
    prepared = prepare_daily_context(task, current)
    assert len(current["content"]) == 12000
    assert not prepared["storage"]["recent_background"]["entries"]
    assert review_cli.estimate(prepared["reference"]["memory"]["user"][0]) <= 4000
    assert "end-of-day conclusions" in prepared["instructions"]
    assert "Predicted" in prepared["instructions"] and "not committed" in prepared["instructions"]

    def count(system, message):
        return review_cli.estimate(system + message) + 3000

    system, message = daily_request(prepared, prepared["reference"], count, 24_000)
    assert count(system, message) <= 24_000
    assert all(s in message for s in ("当天记录", "完成事实", "最终结果", "阶段结果"))
    assert len(task["cli_activity"]["sessions"][0]) > 100_000
    with pytest.raises(ProactiveError, match="日报"):
        daily_request(prepared, prepared["reference"], count, 100)