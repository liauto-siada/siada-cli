"""
Tests for the /goal completion-notification truncation logic in
``siada.services.goal.turn_hooks``.

OS-level notification APIs (e.g. macOS's osascript "display notification")
have length limits, and ``goal.objective`` is free-form user text that can
be arbitrarily long -- it must be capped before being embedded in the
notification message.
"""
import tempfile
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from siada.entrypoint.interaction.turn_policy import TurnPolicy
from siada.entrypoint.interaction.turn.models import TurnOutput, TurnType
from siada.services import session_jsonl
from siada.services.file_session import FileSession
from siada.services.goal import goal_storage
from siada.services.goal.models import Goal, GoalVerdict, GOAL_MAX_TURNS
from siada.services.goal.turn_hooks import (
    _NOTIFICATION_OBJECTIVE_MAX_LEN,
    _truncate_for_notification,
)


class TestTruncateForNotification:
    def test_short_text_unchanged(self):
        assert _truncate_for_notification("ship it") == "ship it"

    def test_empty_text_unchanged(self):
        assert _truncate_for_notification("") == ""
        assert _truncate_for_notification(None) is None

    def test_text_exactly_at_limit_unchanged(self):
        text = "a" * _NOTIFICATION_OBJECTIVE_MAX_LEN
        assert _truncate_for_notification(text) == text

    def test_long_text_is_truncated_with_ellipsis(self):
        text = "a" * 200
        result = _truncate_for_notification(text)
        assert len(result) == _NOTIFICATION_OBJECTIVE_MAX_LEN
        assert result.endswith("…")

    def test_custom_max_len(self):
        text = "abcdefghij"
        result = _truncate_for_notification(text, max_len=5)
        assert result == "abcd…"


def _make_controller():
    ctrl = TurnPolicy(
        SimpleNamespace(acp_mode=False, io=SimpleNamespace(acp_adapter=None)),
        SimpleNamespace(), lambda method, params: None,
    )
    ctrl._acp_notifications = []
    ctrl.config.enable_notification = True

    def fake_send(method, params):
        ctrl._acp_notifications.append((method, params))

    ctrl._send_acp_notification = fake_send
    verify = ctrl._maybe_run_goal_verifier
    ctrl._maybe_run_goal_verifier = lambda *args: asyncio.run(verify(*args))
    return ctrl


def _make_turn(turn_type=TurnType.CONVERSATION):
    return SimpleNamespace(get_turn_type=lambda: turn_type)


def _make_session(workspace="/ws"):
    file_session = SimpleNamespace()
    return SimpleNamespace(
        session_id="goal-session",
        openai_session=file_session,
        siada_config=SimpleNamespace(workspace=workspace),
    )


def _context_cache_with(workspace, goal):
    context = SimpleNamespace(goal=goal)
    return {("agent", workspace, "goal-session"): context}, context


@pytest.fixture
def base_result():
    return TurnOutput(output="assistant reply", metadata={"k": "v"}, next_action=None)


class TestNotificationMessageTruncatesLongObjective:
    def test_achieved_notification_truncates_long_objective(self, base_result):
        ctrl = _make_controller()
        turn = _make_turn()
        long_objective = "ship the entire feature end to end " * 10  # very long
        with tempfile.TemporaryDirectory() as d:
            session_dir = Path(d)
            session = _make_session()
            goal = Goal.create(long_objective)
            fake_cache, _ = _context_cache_with("/ws", goal)

            with patch("siada.services.siada_runner.SiadaRunner._context_cache", fake_cache), patch(
                "siada.services.goal.verifier.run_goal_verification",
                new=AsyncMock(return_value=GoalVerdict(passed=True, reason="all good")),
            ), patch("siada.notifications.show_completion_notification") as mock_notify:
                ctrl._maybe_run_goal_verifier(turn, session, session_dir, base_result)

            mock_notify.assert_called_once()
            sent_message = mock_notify.call_args.kwargs.get("message", "")
            # The prefix "Goal reached: " plus the truncated objective must
            # stay well under the raw (very long) objective's length.
            assert len(sent_message) < len(long_objective)
            assert sent_message.startswith("Goal reached: ")

    def test_blocked_notification_truncates_long_objective(self, base_result):
        ctrl = _make_controller()
        turn = _make_turn()
        long_objective = "figure out this very ambiguous and long-winded goal " * 5
        with tempfile.TemporaryDirectory() as d:
            session_dir = Path(d)
            session = _make_session()
            goal = Goal.create(long_objective)
            goal.consecutive_failures = GOAL_MAX_TURNS - 1
            fake_cache, _ = _context_cache_with("/ws", goal)

            with patch("siada.services.siada_runner.SiadaRunner._context_cache", fake_cache), patch(
                "siada.services.goal.verifier.run_goal_verification",
                new=AsyncMock(
                    return_value=GoalVerdict(
                        passed=False,
                        reason="still unclear",
                        nextAction="inspect the remaining requirements",
                    )
                ),
            ), patch("siada.notifications.show_completion_notification") as mock_notify:
                ctrl._maybe_run_goal_verifier(turn, session, session_dir, base_result)

            assert goal.status == "blocked"
            mock_notify.assert_called_once()
            sent_message = mock_notify.call_args.kwargs.get("message", "")
            assert len(sent_message) < len(long_objective)
            assert sent_message.startswith("Goal paused: ")


@pytest.mark.asyncio
async def test_jsonl_goal_checks_follow_their_committed_turns(tmp_path, monkeypatch):
    store = FileSession("goal-session", tmp_path)
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()
    goal = Goal.create("check the result")
    assert goal_storage.save_goal(store.session_folder, goal)
    cache, context = _context_cache_with("/ws", goal)
    monkeypatch.setattr("siada.services.siada_runner.SiadaRunner._context_cache", cache)
    verifier = AsyncMock(side_effect=[
        GoalVerdict(passed=False, reason="pending", nextAction="finish"),
        GoalVerdict(passed=True, reason="done"),
    ])
    monkeypatch.setattr("siada.services.goal.verifier.run_goal_verification", verifier)
    session = _make_session()
    session.openai_session = store
    session.state = SimpleNamespace(openai_session=store)
    published = []
    write_history = session_jsonl.write_history
    attempted_ids = []

    def fail_first_verdict(path, session_id, rows, **kwargs):
        write_history(path, session_id, rows, **kwargs)
        latest = rows[-1]
        if latest["type"] == "goal.verification.finished":
            attempted_ids.append(latest["event_id"])
            if len(attempted_ids) == 1:
                raise OSError("after writing Goal and history")

    monkeypatch.setattr(session_jsonl, "write_history", fail_first_verdict)

    def notify(method, params):
        if "result" in params:
            _, rows = session_jsonl.read_history(store.history_file, store.session_id)
            assert rows[-1]["event_id"] == params["result"]["id"]
            assert goal_storage.load_goal(store.session_folder).verification_results[-1] == params["result"]
            published.append(rows[-1])

    policy = TurnPolicy(SimpleNamespace(acp_mode=True), SimpleNamespace(), notify)

    async def execute(turn_input):
        await store.add_items([
            {"role": "user", "content": str(turn_input.use_input)},
            {"role": "assistant", "content": "reply"},
        ])
        return TurnOutput(output="reply", metadata={}, next_action=None)

    turn = _make_turn()
    turn.execute = execute
    await policy.execute(turn, "initial input", session)
    await policy.execute(turn, "continuation", session, user_initiated=False)

    _, rows = session_jsonl.read_history(store.history_file, store.session_id)
    assert [row["type"] for row in rows] == ["message", "message", "goal.verification.finished"] * 2
    assert rows[0]["turn_id"] != rows[3]["turn_id"]
    for index, (user, assistant, verdict) in enumerate((rows[:3], rows[3:]), start=1):
        assert user["turn_id"] == assistant["turn_id"] == verdict["turn_id"]
        assert verdict["payload"]["after_event_id"] == assistant["event_id"]
        assert verdict["payload"]["check_index"] == index
        assert verdict["payload"]["goal_id"] == goal.id
    assert attempted_ids == [rows[2]["event_id"], rows[2]["event_id"], rows[5]["event_id"]]
    assert verifier.await_count == 2
    assert [event["payload"]["outcome"] for event in published] == ["not_achieved", "achieved"]
    assert context.goal.status == "complete"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["clear", "replace", "restore"])
async def test_jsonl_goal_check_discards_a_late_result(tmp_path, monkeypatch, change, base_result):
    store = FileSession("goal-session", tmp_path)
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()
    goal = Goal.create("old objective")
    assert goal_storage.save_goal(store.session_folder, goal)
    cache, context = _context_cache_with("/ws", goal)
    monkeypatch.setattr("siada.services.siada_runner.SiadaRunner._context_cache", cache)
    session = _make_session()
    session.openai_session = store
    replacement = Goal.create("new objective")

    async def verify(*args):
        if change == "clear":
            goal_storage.clear_goal(store.session_folder)
        elif change == "replace":
            assert goal_storage.save_goal(store.session_folder, replacement)
        else:
            checkpoint = store.get_checkpoint_snapshot_sync()
            snapshot = checkpoint["context_snapshot"]
            store.restore_checkpoint_sync(
                checkpoint["history_items"], snapshot,
                expected_version=snapshot["context_version"], before_commit=lambda: None,
                history_records=checkpoint["history_records"],
            )
        return GoalVerdict(passed=True, reason="late result")

    monkeypatch.setattr("siada.services.goal.verifier.run_goal_verification", verify)
    from siada.services.goal.turn_hooks import maybe_run_goal_verifier

    notifications = []
    assert await maybe_run_goal_verifier(
        lambda method, params: notifications.append(params),
        _make_turn(), session, store.session_folder, base_result, enable_notification=False,
    ) is base_result
    assert all("result" not in notification for notification in notifications)
    _, rows = session_jsonl.read_history(store.history_file, store.session_id)
    assert [row["type"] for row in rows] == (["session.history_changed"] if change == "restore" else [])
    expected = {"clear": None, "replace": replacement, "restore": goal}[change]
    assert goal_storage.load_goal(store.session_folder) == expected
    assert context.goal is goal and goal.turns == 0
