"""Verify main-transcript recovery for frontend operations, backend notices, shell runs, and interrupts."""

import json
import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from siada.entrypoint.interaction.controller import CommandInput, Controller
from siada.entrypoint.interaction.controller_ui import ControllerUI
from siada.entrypoint.interaction.turn.conversation_turn import ConversationTurn
from siada.entrypoint.interaction.turn.models import TurnInput
from siada.foundation.context import set_context_var
from siada.foundation.log_context import REQUEST_ID
from siada.io.io import InputOutput
from siada.services import session_jsonl
from siada.services.history_operation import (
    MAX_TRANSCRIPT_CONTENT_LENGTH,
    operation_payload,
    transcript_item_payload,
)
from siada.support.history_display import format_history_snapshot
from siada.support.slash_commands import SlashCommands


def _make_acp_io():
    sent = []
    transport = SimpleNamespace(is_connected=True, send_sync=lambda msg: sent.append(msg), disconnect=AsyncMock())
    io = InputOutput(fancy_input=False, acp_enabled=True, acp_transport=transport)
    return io, sent


def test_operation_payload_validates_and_bounds_command_echo_and_shell():
    assert operation_payload("ui.command_echo", {"text": "  /model  "}) == {"text": "/model"}
    assert operation_payload("ui.command_echo", {"text": "/clear"}) is None
    assert operation_payload("ui.command_echo", {"text": "/btw hi"}) is None
    assert operation_payload("ui.command_echo", {"text": "/login"}) is None
    assert operation_payload("ui.command_echo", {"text": "__LOGIN_CHOICE__:1"}) is None
    assert operation_payload("ui.command_echo", {"text": "plain text"}) is None
    # Absolute file paths and // comments are normal prompts, never slash command echoes.
    assert operation_payload("ui.command_echo", {"text": "/tmp/example.py fix this"}) is None
    assert operation_payload("ui.command_echo", {"text": "// comment line"}) is None
    assert operation_payload("ui.command_echo", {"text": "/tmp"}) is None

    assert operation_payload("ui.cancel_requested", {"target_kind": "turn", "silent": True}) == {
        "target_kind": "turn",
        "silent": True,
    }
    # Local shell executions must never be accepted or persisted in session JSONL.
    assert operation_payload(
        "ui.shell_executed",
        {"command": "ls -la", "exit_code": 0, "duration": 12.5},
    ) is None


def test_transcript_item_payload_filters_transient_and_sensitive_content():
    assert transcript_item_payload("compaction_notice", "Compacting context...") is None
    assert transcript_item_payload("info", "   ") is None
    assert transcript_item_payload("info", "https://127.0.0.1:8443/app?token=secret123") is None

    huge = "a" * (MAX_TRANSCRIPT_CONTENT_LENGTH + 200)
    bounded = transcript_item_payload("info", huge)
    assert bounded is not None
    assert len(bounded["content"]) == MAX_TRANSCRIPT_CONTENT_LENGTH
    assert bounded["content"].endswith("... [truncated]")


def test_model_switch_echo_and_carry_over_notice_recover_without_duplicates(baseline):
    session = baseline.session("model-switch-recovery")
    store = session.openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()
    context_before = store.context_file.read_bytes()

    io, _ = _make_acp_io()
    config = replace(session.siada_config, io=io, acp_mode=True)
    commands = SlashCommands(io=io)
    ui = ControllerUI(config, commands, lambda: session)
    ui.register_transcript_observer()
    binding = store.frontend_history_binding(ui._history_nonce)
    assert binding is not None

    try:
        # 1) User submits /model to open the picker.
        ui.record_history_operation({
            **binding,
            "type": "ui.command_echo",
            "requestId": "req-open-model",
            "timestamp": "2026-01-01T00:00:01.000Z",
            "payload": {"text": "/model"},
        })
        # 2) User selects a model; backend emits carry-over info under the same request id.
        set_context_var(REQUEST_ID, "req-pick-model")
        ui.record_history_operation({
            **binding,
            "type": "ui.config_selected",
            "requestId": "req-pick-model",
            "timestamp": "2026-01-01T00:00:02.000Z",
            "payload": {"setting": "effort", "value": "high"},
        })
        io.print_info("Reasoning effort carried over: high")

        # 3) A config switch without any print_info falls back to a synthesized notice.
        ui.record_history_operation({
            **binding,
            "type": "ui.config_selected",
            "requestId": "req-mode-only",
            "timestamp": "2026-01-01T00:00:03.000Z",
            "payload": {"setting": "mode", "value": "plan"},
        })
    finally:
        set_context_var(REQUEST_ID, None)
        ui.close()

    # Model context snapshot and native message list must remain untouched.
    assert store.context_file.read_bytes() == context_before
    assert store.get_history_items_sync() == []

    header, events = store.read_history_events()
    snapshot = format_history_snapshot(header, events)
    assert [(m["type"], m.get("subtype"), m["content"]) for m in snapshot["messages"]] == [
        ("user", None, "/model"),
        ("agent", "tool_use", "Reasoning effort carried over: high"),
        ("agent", "tool_use", "Mode set to plan"),
    ]
    assert snapshot["messages"][0]["commandEchoRequestId"] == "req-open-model"


@pytest.mark.parametrize("legacy", [False, True], ids=["correlated", "legacy-requestless"])
def test_effort_intercept_replays_one_notice_per_selection(baseline, legacy):
    session = baseline.session("effort-recovery")
    store = session.openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()

    io, _ = _make_acp_io()
    config = replace(session.siada_config, io=io, acp_mode=True)
    commands = SimpleNamespace(cmd_effort=lambda _session, level: io.print_info(f"Reasoning effort set to: {level}"))
    ui = ControllerUI(config, commands, lambda: session)
    ui.register_transcript_observer()
    controller = Controller.__new__(Controller)
    controller.config = config
    controller.session = session
    controller.slash_commands = commands
    controller._effort_command_lock = threading.Lock()
    binding = store.frontend_history_binding(ui._history_nonce)
    assert binding is not None

    try:
        for index, level in enumerate(("max", "low", "max", "max")):
            request_id = f"req-effort-{index}"
            ui.record_history_operation({
                **binding,
                "type": "ui.config_selected",
                "requestId": request_id,
                "timestamp": "2026-01-01T00:00:01.000Z",
                "payload": {"setting": "effort", "value": level},
            })
            controller._handle_effort_intercept(level, None if legacy else request_id)
    finally:
        ui.close()

    header, events = store.read_history_events()
    selections = [event for event in events if event["type"] == "ui.config_selected"]
    notices = [event for event in events if event["type"] == "ui.transcript_item"]
    assert len(selections) == len(notices) == 4
    assert [event.get("request_id") for event in notices] == (
        [None] * 4 if legacy else [event["request_id"] for event in selections]
    )
    assert [(msg["eventId"], msg["content"]) for msg in format_history_snapshot(header, events)["messages"]] == [
        (event["event_id"], event["payload"]["content"]) for event in notices
    ]


def test_transcript_observer_persists_notices_hooks_errors_shell_and_skips_diff(baseline):
    session = baseline.session("full-transcript-recovery")
    store = session.openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()

    io, _ = _make_acp_io()
    config = replace(session.siada_config, io=io, acp_mode=True)
    commands = SlashCommands(io=io)
    ui = ControllerUI(config, commands, lambda: session)
    ui.register_transcript_observer()
    controller = Controller.__new__(Controller)
    controller.config = config
    controller.session = session
    controller.slash_commands = commands
    controller.ui = ui

    binding = store.frontend_history_binding(ui._history_nonce)
    assert binding is not None

    try:
        store.add_items_sync([
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there"},
        ])
        ui.remember_history_state(session)
        # ui.shell_executed must be rejected without touching JSONL or snapshot_id.
        bytes_before_shell = store.history_file.read_bytes()
        snapshot_before_shell = store.history_snapshot_id()
        ui.record_history_operation({
            **binding,
            "type": "ui.shell_executed",
            "requestId": "req-shell-1",
            "timestamp": "2026-01-01T00:01:00.000Z",
            "payload": {
                "command": "echo ok",
                "stdout": "SECRET_SHOULD_NOT_BE_SAVED\n",
                "exit_code": 0,
                "duration": 5,
            },
        })
        assert store.history_file.read_bytes() == bytes_before_shell
        assert store.history_snapshot_id() == snapshot_before_shell

        ui.record_history_operation({
            **binding,
            "type": "ui.command_echo",
            "requestId": "req-status-echo",
            "timestamp": "2026-01-01T00:01:01.000Z",
            "payload": {"text": "/status"},
        })
        # Self-recorded operation must advance _known_snapshot so pullHistory does not force a full rewrite.
        assert ui._known_snapshot == store.history_snapshot_id()
        io.print_hook("Blocked unsafe edit", "PreToolUse", status="blocked")
        io.print_warning("Rate limit approaching")
        io.print_error("Provider request failed")
        controller._send_command_result(
            CommandInput(prompt="/status", command_id="cmd-status-1", request_id="req-status-1"),
            "Model: synthetic",
            error=False,
        )

        # Compaction committed + explicit notice should render only once (the notice).
        store.start_compaction("cmp-1", store.get_context_snapshot_sync(), trigger="manual", strategy="summary")
        store.replace_context_items_sync(
            [{"role": "user", "content": "summary"}],
            expected_version=store.get_context_snapshot_sync()["context_version"],
            compaction_id="cmp-1",
            compaction_strategy="summary",
        )
        io.print_compaction_notice("Compacting context...")  # transient: must be ignored
        io.print_compaction_notice("Compacted: 2 → 1 messages (1 removed)")

        # /diff must remain completely read-only.
        bytes_before_readonly = store.history_file.read_bytes()
        controller._send_command_result(
            CommandInput(prompt="/diff", command_id="cmd-diff-1", request_id="req-diff-1"),
            "diff output",
            error=False,
        )
        assert store.history_file.read_bytes() == bytes_before_readonly
    finally:
        ui.close()

    # Existing legacy ui.shell_executed rows already in JSONL must be skipped on replay.
    header, events = store.read_history_events()
    legacy_shell_row = {
        "type": "ui.shell_executed",
        "event_id": "legacy-shell-evt",
        "seq": header["last_seq"] + 1,
        "timestamp": "2026-01-01T00:02:00.000Z",
        "source": "frontend",
        "payload": {"command": "echo legacy", "exit_code": 0, "duration": 2},
    }
    snapshot = format_history_snapshot(header, [*events, legacy_shell_row])
    projected = snapshot["messages"]
    assert [(m.get("type") or m["role"], m.get("subtype"), m["content"]) for m in projected] == [
        ("user", None, "Hello"),
        ("assistant", None, "Hi there"),
        ("user", None, "/status"),
        ("agent", "hook", "Blocked unsafe edit"),
        ("agent", "tool_use", "Rate limit approaching"),
        ("agent", "error", "Provider request failed"),
        ("agent", "slash_command_result", "Model: synthetic"),
        ("agent", "tool_use", "Compacted: 2 → 1 messages (1 removed)"),
    ]
    assert projected[3]["hookEvent"] == "PreToolUse"
    assert projected[3]["hookStatus"] == "blocked"
    assert projected[6]["command"] == "status"
    assert projected[6]["commandId"] == "cmd-status-1"


@pytest.mark.asyncio
async def test_turn_interrupted_handles_visible_silent_and_restore_input_cases(baseline):
    session = baseline.session("interrupt-recovery")
    store = session.openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()

    io, _ = _make_acp_io()
    config = replace(session.siada_config, io=io, acp_mode=True)
    commands = SlashCommands(io=io)
    ui = ControllerUI(config, commands, lambda: session)
    ui.register_transcript_observer()
    binding = store.frontend_history_binding(ui._history_nonce)
    assert binding is not None

    try:
        # Case 1: Interrupted BEFORE user input persisted -> restore_input, NO turn.interrupted.
        turn_unpersisted = ConversationTurn(config, session, commands)
        turn_unpersisted.input_data = TurnInput(use_input="never persisted")
        with session_jsonl.history_turn(store, "turn-unpersisted"):
            await turn_unpersisted.handle_interrupt()

        header, events = store.read_history_events()
        assert [e for e in events if e["type"] == "turn.interrupted"] == []

        # Case 2: Stale/unverified silent cancel from another session or wrong binding must NOT silence this turn.
        ui.record_history_operation({
            "sessionId": "stale-other-session",
            "binding": "invalid-binding",
            "type": "ui.cancel_requested",
            "requestId": "req-stale-cancel",
            "timestamp": "2026-01-01T00:01:50.000Z",
            "payload": {"target_kind": "turn", "silent": True},
        })
        # A valid cancel arriving outside any active turn must also NOT affect the next turn.
        ui.record_history_operation({
            **binding,
            "type": "ui.cancel_requested",
            "requestId": "req-idle-cancel",
            "timestamp": "2026-01-01T00:01:55.000Z",
            "payload": {"target_kind": "turn", "silent": True},
        })

        # Interrupted AFTER user input persisted (Ctrl+C) -> visible turn.interrupted.
        with session_jsonl.history_turn(store, "turn-visible"):
            await store.add_items([{"role": "user", "content": "Run long task"}])
            turn_visible = ConversationTurn(config, session, commands)
            turn_visible.input_data = TurnInput(use_input="Run long task")
            await turn_visible.handle_interrupt()
            # Idempotent retry for the same turn_id must not duplicate.
            await turn_visible.handle_interrupt()

        # Case 3: Esc flush queue during the active turn -> validated silent cancel suppresses replay notice.
        with session_jsonl.history_turn(store, "turn-silent"):
            await store.add_items([{"role": "user", "content": "Second task"}])
            ui.record_history_operation({
                **binding,
                "type": "ui.cancel_requested",
                "requestId": "req-esc-flush",
                "timestamp": "2026-01-01T00:02:00.000Z",
                "payload": {"target_kind": "turn", "silent": True},
            })
            turn_silent = ConversationTurn(config, session, commands)
            turn_silent.input_data = TurnInput(use_input="Second task")
            await turn_silent.handle_interrupt()
    finally:
        ui.close()

    header, events = store.read_history_events()
    interrupted = [e for e in events if e["type"] == "turn.interrupted"]
    assert len(interrupted) == 2
    assert interrupted[0]["payload"]["silent"] is False
    assert interrupted[1]["payload"]["silent"] is True

    snapshot = format_history_snapshot(header, events)
    assert [(m.get("type") or m["role"], m["content"]) for m in snapshot["messages"]] == [
        ("user", "Run long task"),
        ("system", "Execution interrupted"),
        ("user", "Second task"),
    ]


def test_compaction_and_history_changed_fallbacks_deduplicate_against_transcript_items(baseline):
    session = baseline.session("fallback-dedup")
    store = session.openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()

    initial_items = [
        {"role": "user", "content": "Turn one"},
        {"role": "assistant", "content": "Answer one"},
    ]
    store.add_items_sync(initial_items)
    saved_context = store.get_context_snapshot_sync()

    # Compaction without an explicit compaction_notice falls back to a synthetic summary notice.
    store.start_compaction("cmp-fallback", saved_context, trigger="auto", strategy="summary")
    store.replace_context_items_sync(
        [{"role": "user", "content": "compacted summary"}],
        expected_version=saved_context["context_version"],
        compaction_id="cmp-fallback",
        compaction_strategy="summary",
    )

    header_after_cmp, events_after_cmp = store.read_history_events()
    snapshot_after_cmp = format_history_snapshot(header_after_cmp, events_after_cmp)
    assert [(m.get("type") or m["role"], m.get("subtype"), m["content"]) for m in snapshot_after_cmp["messages"]] == [
        ("user", None, "Turn one"),
        ("assistant", None, "Answer one"),
        ("agent", "tool_use", "Compacted: 2 → 1 messages (1 removed)"),
    ]

    # Restore without a matching ui.transcript_item falls back to a system notice.
    store.restore_checkpoint_sync(
        initial_items,
        saved_context,
        expected_version=store.get_context_snapshot_sync()["context_version"],
        before_commit=lambda: None,
        action="restore",
        request_id="req-restore-fallback",
        checkpoint_id="cp-1",
    )
    header_after_restore, events_after_restore = store.read_history_events()
    snapshot_after_restore = format_history_snapshot(header_after_restore, events_after_restore)
    assert [(m.get("type") or m["role"], m.get("subtype"), m["content"]) for m in snapshot_after_restore["messages"]] == [
        ("user", None, "Turn one"),
        ("assistant", None, "Answer one"),
        ("system", None, "Restored from checkpoint 'cp-1'"),
    ]

    # Undo WITH a matching ui.transcript_item on the same request_id must not duplicate.
    store.restore_checkpoint_sync(
        initial_items,
        saved_context,
        expected_version=store.get_context_snapshot_sync()["context_version"],
        before_commit=lambda: None,
        action="undo",
        request_id="req-undo-explicit",
        checkpoint_id="cp-2",
    )
    store.record_transcript_item(
        "info",
        "Undo completed for cp-2",
        request_id="req-undo-explicit",
    )

    header, events = store.read_history_events()
    snapshot = format_history_snapshot(header, events)
    projected = [(m.get("type") or m["role"], m.get("subtype"), m["content"]) for m in snapshot["messages"]]
    assert projected == [
        ("user", None, "Turn one"),
        ("assistant", None, "Answer one"),
        ("agent", "tool_use", "Undo completed for cp-2"),
    ]


@pytest.mark.asyncio
async def test_display_and_interrupt_events_never_trigger_or_pollute_telemetry(baseline, monkeypatch):
    from siada.foundation import eval_observer
    from siada.session import session_manager as session_manager_module
    from siada.session.session_manager import RunningSessionManager

    captured_turns: list[dict] = []
    captured_events: list[dict] = []
    eval_notifications: list[tuple[str, dict]] = []

    monkeypatch.setattr(
        session_manager_module.telemetry,
        "captureConversation",
        lambda **kwargs: captured_turns.append(kwargs),
    )
    monkeypatch.setattr(
        session_manager_module.telemetry,
        "captureConversationEvent",
        lambda **kwargs: captured_events.append(kwargs),
    )
    monkeypatch.setattr(
        eval_observer,
        "notify",
        lambda event, **kwargs: eval_notifications.append((event, kwargs)),
    )

    session = baseline.session("telemetry-isolation")
    store = session.openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()
    store.on_items_added = RunningSessionManager._create_telemetry_hook(session, session.siada_config)

    io, _ = _make_acp_io()
    config = replace(session.siada_config, io=io, acp_mode=True)
    commands = SlashCommands(io=io)
    ui = ControllerUI(config, commands, lambda: session)
    ui.register_transcript_observer()
    binding = store.frontend_history_binding(ui._history_nonce)
    assert binding is not None

    try:
        # 1. Real model conversation turn triggers telemetry once.
        await store.add_items([{"role": "user", "content": "Real prompt"}])
        assert len(captured_turns) == 1
        assert len(captured_events) == 1
        assert len(eval_notifications) == 1

        # 2. Non-LLM display/UI/interrupt events must NOT trigger telemetry or eval_observer.
        ui.record_history_operation({
            **binding,
            "type": "ui.command_echo",
            "requestId": "req-echo",
            "timestamp": "2026-01-01T00:00:01.000Z",
            "payload": {"text": "/model"},
        })
        ui.record_history_operation({
            **binding,
            "type": "ui.shell_executed",
            "requestId": "req-shell",
            "timestamp": "2026-01-01T00:00:02.000Z",
            "payload": {"command": "ls", "stdout": "README.md\n", "exit_code": 0, "duration": 3},
        })
        io.print_info("Reasoning effort carried over: high")
        io.print_warning("Transient warning")
        io.print_error("Transient error")
        io.print_hook("Hook feedback", "PreToolUse", status="notification")
        store.record_turn_interrupted(turn_id="turn-int-1", silent=False)

        assert len(captured_turns) == 1
        assert len(captured_events) == 1
        assert len(eval_notifications) == 1

        # 3. Subsequent model message telemetry contains ONLY model conversation messages.
        await store.add_items([{"role": "assistant", "content": "Real answer"}])
        assert len(captured_turns) == 2
        assert len(captured_events) == 2
        latest = captured_turns[-1]
        assert latest["message_list_length"] == 2
        assert latest["conversation_index"] == 2
        assert latest["conversation_role"] == "assistant"
        uploaded_messages = json.loads(latest["message_list"])
        assert len(uploaded_messages) == 2
        assert "Real prompt" in latest["message_list"]
        assert "Real answer" in latest["message_list"]
        for forbidden in (
            "/model",
            "README.md",
            "Reasoning effort carried over",
            "Transient warning",
            "Transient error",
            "Hook feedback",
            "Execution interrupted",
        ):
            assert forbidden not in latest["message_list"]
    finally:
        ui.close()


def test_duplicate_command_echo_before_matching_user_message_is_deduplicated(baseline):
    session = baseline.session("echo-dedup")
    store = session.openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()

    binding = store.frontend_history_binding("nonce-dedup")
    assert binding is not None
    # Simulate an echo that also became a normal persisted user message (e.g. unknown slash prompt).
    store.record_frontend_operation(
        {
            **binding,
            "type": "ui.command_echo",
            "requestId": "req-dup-echo",
            "timestamp": "2026-01-01T00:00:01.000Z",
            "payload": {"text": "/unknown-slash-prompt"},
        },
        "nonce-dedup",
        received_at="2026-01-01T00:00:01.000Z",
    )
    store.add_items_sync([
        {"role": "user", "content": "/unknown-slash-prompt"},
        {"role": "assistant", "content": "Handled as prompt"},
    ])

    header, events = store.read_history_events()
    snapshot = format_history_snapshot(header, events)
    assert [(m.get("type") or m["role"], m["content"]) for m in snapshot["messages"]] == [
        ("user", "/unknown-slash-prompt"),
        ("assistant", "Handled as prompt"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("texts", [["ordinary input"], ["/goal actual objective"], ["first", "second"]])
async def test_submission_id_marks_only_one_admitted_user_message(baseline, texts):
    from siada.services.effective_context_session import EffectiveContextSession

    store = baseline.session("input-submission").openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()
    submission_id = "input-submission-id"
    if texts[0].startswith("/goal"):
        binding = store.frontend_history_binding("submission-test")
        store.record_frontend_operation({
            **binding, "type": "ui.command_echo", "requestId": submission_id,
            "payload": {"text": "/goal truncated echo"},
        }, "submission-test", received_at="2026-01-01T00:00:01.000Z")

    token = session_jsonl.input_submission.set((store, submission_id))
    try:
        with session_jsonl.history_turn(store, "turn", request_id=submission_id):
            bridge = EffectiveContextSession(store)
            await bridge.session_input_callback([], [{"role": "user", "content": text} for text in texts])
            await store.add_items([{"role": "user", "content": "Other input"}, {"role": "assistant", "content": "Reply"}])
    finally:
        session_jsonl.input_submission.reset(token)

    header, events = store.read_history_events()
    projected = format_history_snapshot(header, events)["messages"]
    assert [message["content"] for message in projected] == [*texts, "Other input", "Reply"]
    assert [message.get("submissionId") for message in projected] == (
        [submission_id, None, None] if len(texts) == 1 else [None] * 4
    )
    assert all("submission_id" not in item for item in await store.get_items())


def test_external_write_before_local_event_is_never_swallowed_by_snapshot_advance(baseline):
    from siada.services.file_session import FileSession

    session = baseline.session("external-write-race")
    store = session.openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()
    store.add_items_sync([{"role": "user", "content": "Initial prompt"}])

    external_store = FileSession(
        session_id=store.session_id,
        sessions_dir=store.sessions_dir,
        project_root=store.project_root,
    )

    io, sent = _make_acp_io()
    config = replace(session.siada_config, io=io, acp_mode=True)
    commands = SlashCommands(io=io)
    ui = ControllerUI(config, commands, lambda: session)
    ui.remember_history_state(session)
    binding = store.frontend_history_binding(ui._history_nonce)
    assert binding is not None

    try:
        # 1. External process appends a message right before a local frontend operation.
        known_before_op = ui._known_snapshot
        external_store.add_items_sync([{"role": "assistant", "content": "External message A"}])

        ui.record_history_operation({
            **binding,
            "type": "ui.command_echo",
            "requestId": "req-echo-race",
            "timestamp": "2026-01-01T00:00:01.000Z",
            "payload": {"text": "/status"},
        })

        # _known_snapshot must NOT advance past the unseen external write.
        assert ui._known_snapshot == known_before_op

        sent.clear()
        ui.sync_history_state(session, force_snapshot=False)
        pull_notifications = [msg for msg in sent if getattr(msg, "method", None) == "session/pullHistoryDone"]
        assert len(pull_notifications) == 1
        pulled_messages = pull_notifications[0].params.get("messages", [])
        assert any(m.get("content") == "External message A" for m in pulled_messages)
        assert any(m.get("type") == "user" and m.get("content") == "/status" for m in pulled_messages)

        # 2. Same guarantee when an external write precedes a local backend transcript item.
        known_before_transcript = ui._known_snapshot
        external_store.add_items_sync([{"role": "assistant", "content": "External message B"}])

        ui.record_transcript_item("info", "Local notice after external write")
        assert ui._known_snapshot == known_before_transcript

        sent.clear()
        ui.sync_history_state(session, force_snapshot=False)
        pull_notifications = [msg for msg in sent if getattr(msg, "method", None) == "session/pullHistoryDone"]
        assert len(pull_notifications) == 1
        pulled_messages = pull_notifications[0].params.get("messages", [])
        assert any(m.get("content") == "External message B" for m in pulled_messages)
        assert any(m.get("content") == "Local notice after external write" for m in pulled_messages)
    finally:
        ui.close()


def test_replayed_cancel_operation_does_not_leak_silent_flag_into_next_turn(baseline):
    session = baseline.session("replayed-cancel")
    store = session.openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()

    io, _ = _make_acp_io()
    config = replace(session.siada_config, io=io, acp_mode=True)
    commands = SlashCommands(io=io)
    ui = ControllerUI(config, commands, lambda: session)
    binding = store.frontend_history_binding(ui._history_nonce)
    assert binding is not None

    cancel_op = {
        **binding,
        "type": "ui.cancel_requested",
        "requestId": "req-cancel-replayed",
        "timestamp": "2026-01-01T00:00:01.000Z",
        "payload": {"target_kind": "turn", "silent": True},
    }

    try:
        with session_jsonl.history_turn(store, "turn-a"):
            ui.record_history_operation(cancel_op)
            assert ui.consume_silent_cancel(session_id=store.session_id, turn_id="turn-a") is True

        # Replaying the exact same requestId in a later turn must not re-bind silent=True.
        with session_jsonl.history_turn(store, "turn-b"):
            ui.record_history_operation(cancel_op)
            assert ui.consume_silent_cancel(session_id=store.session_id, turn_id="turn-b") is False

        _, events = store.read_history_events()
        cancel_events = [row for row in events if row["type"] == "ui.cancel_requested"]
        assert len(cancel_events) == 1
    finally:
        ui.close()


def test_send_command_result_delivers_notification_when_history_header_read_fails(baseline):
    from types import SimpleNamespace
    from siada.entrypoint.interaction.controller import Controller

    session = baseline.session("corrupt-header-command-result")
    store = session.openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()

    io, sent = _make_acp_io()
    config = replace(session.siada_config, io=io, acp_mode=True)
    commands = SlashCommands(io=io)
    ui = ControllerUI(config, commands, lambda: session)
    ui.register_transcript_observer()
    binding = store.frontend_history_binding(ui._history_nonce)
    assert binding is not None

    controller = Controller.__new__(Controller)
    controller.config = config
    controller.ui = ui

    # Corrupt api_history.jsonl so every history header read raises SessionStorageError.
    store.history_file.write_text("{corrupt-jsonl-header\n", encoding="utf-8")

    try:
        # Frontend operation handler must also degrade safely without raising.
        ui.record_history_operation({
            **binding,
            "type": "ui.command_echo",
            "requestId": "req-corrupt-echo",
            "timestamp": "2026-01-01T00:00:01.000Z",
            "payload": {"text": "/help"},
        })

        help_cmd = SimpleNamespace(
            prompt="/help",
            command_id="cmd-help-1",
            request_id="req-help-1",
            queue_id=None,
        )
        status_cmd = SimpleNamespace(
            prompt="/status",
            command_id="cmd-status-1",
            request_id="req-status-1",
            queue_id=None,
        )
        controller._send_command_result(help_cmd, "Help output", error=False)
        controller._send_command_result(status_cmd, "Status output", error=False)

        result_notifications = [
            msg for msg in sent if getattr(msg, "method", None) == "ui/commandResult"
        ]
        assert [(msg.params["command"], msg.params["content"]) for msg in result_notifications] == [
            ("help", "Help output"),
            ("status", "Status output"),
        ]
    finally:
        ui.close()


def test_local_snapshot_advances_in_commit_order_when_callbacks_arrive_out_of_order(baseline, monkeypatch):
    import threading

    session = baseline.session("ordered-snapshot-callbacks")
    store = session.openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()
    store.add_items_sync([{"role": "user", "content": "Start"}])

    io, sent = _make_acp_io()
    config = replace(session.siada_config, io=io, acp_mode=True)
    commands = SlashCommands(io=io)
    ui = ControllerUI(config, commands, lambda: session)
    ui.remember_history_state(session)
    binding = store.frontend_history_binding(ui._history_nonce)
    assert binding is not None

    first_committed = threading.Event()
    second_callback_entered = threading.Event()
    real_record_op = store.record_frontend_operation_result
    real_advance = ui._advance_known_snapshot

    def delayed_first_op(*args, **kwargs):
        result = real_record_op(*args, **kwargs)
        first_committed.set()
        # Hold the first writer's return until the second writer has already run _advance_known_snapshot.
        assert second_callback_entered.wait(timeout=5)
        return result

    def track_advance(before_snapshot, after_snapshot, *, epoch):
        real_advance(before_snapshot, after_snapshot, epoch=epoch)
        if first_committed.is_set() and not second_callback_entered.is_set():
            second_callback_entered.set()

    monkeypatch.setattr(store, "record_frontend_operation_result", delayed_first_op)
    monkeypatch.setattr(ui, "_advance_known_snapshot", track_advance)

    try:
        t1 = threading.Thread(
            target=ui.record_history_operation,
            args=({
                **binding,
                "type": "ui.command_echo",
                "requestId": "req-order-1",
                "timestamp": "2026-01-01T00:00:01.000Z",
                "payload": {"text": "/model"},
            },),
        )
        t1.start()
        assert first_committed.wait(timeout=5)

        # Second local write commits S1 -> S2 and reaches _advance_known_snapshot BEFORE t1 returns S0 -> S1.
        ui.record_transcript_item("info", "Second local write")
        t1.join(timeout=5)
        assert not t1.is_alive()

        # Both contiguous commits (S0 -> S1 -> S2) must now be reflected in _known_snapshot.
        assert ui._known_snapshot == store.history_snapshot_id()

        sent.clear()
        ui.sync_history_state(session, force_snapshot=False)
        pull_notifications = [msg for msg in sent if getattr(msg, "method", None) == "session/pullHistoryDone"]
        assert len(pull_notifications) == 1
        assert pull_notifications[0].params == {}
    finally:
        ui.close()


def test_external_write_between_two_local_writes_blocks_snapshot_skip(baseline, monkeypatch):
    import threading
    from siada.services.file_session import FileSession

    session = baseline.session("external-between-local-writes")
    store = session.openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()
    store.add_items_sync([{"role": "user", "content": "Base"}])

    external_store = FileSession(
        session_id=store.session_id,
        sessions_dir=store.sessions_dir,
        project_root=store.project_root,
    )

    io, sent = _make_acp_io()
    config = replace(session.siada_config, io=io, acp_mode=True)
    commands = SlashCommands(io=io)
    ui = ControllerUI(config, commands, lambda: session)
    ui.remember_history_state(session)
    binding = store.frontend_history_binding(ui._history_nonce)
    assert binding is not None

    first_committed = threading.Event()
    second_callback_done = threading.Event()
    first_after_snapshot: list[str] = []
    real_record_op = store.record_frontend_operation_result

    def delayed_first_op(*args, **kwargs):
        result = real_record_op(*args, **kwargs)
        first_after_snapshot.append(result[3])
        first_committed.set()
        assert second_callback_done.wait(timeout=5)
        return result

    monkeypatch.setattr(store, "record_frontend_operation_result", delayed_first_op)

    try:
        # 1. Local write 1 commits S0 -> S1, then pauses before returning to ControllerUI.
        t1 = threading.Thread(
            target=ui.record_history_operation,
            args=({
                **binding,
                "type": "ui.command_echo",
                "requestId": "req-gap-1",
                "timestamp": "2026-01-01T00:00:01.000Z",
                "payload": {"text": "/status"},
            },),
        )
        t1.start()
        assert first_committed.wait(timeout=5)

        # 2. External writer inserts a message (S1 -> S_ext).
        external_store.add_items_sync([{"role": "assistant", "content": "External between local writes"}])

        # 3. Local write 2 commits S_ext -> S2 and returns BEFORE local write 1 returns.
        ui.record_transcript_item("info", "Second local notice")
        second_callback_done.set()
        t1.join(timeout=5)
        assert not t1.is_alive()

        # _known_snapshot may advance only along the contiguous local prefix (S0 -> S1), never across S_ext to S2.
        assert ui._known_snapshot == first_after_snapshot[0]
        assert ui._known_snapshot != store.history_snapshot_id()

        sent.clear()
        ui.sync_history_state(session, force_snapshot=False)
        pull_notifications = [msg for msg in sent if getattr(msg, "method", None) == "session/pullHistoryDone"]
        assert len(pull_notifications) == 1
        pulled_messages = pull_notifications[0].params.get("messages", [])
        assert any(m.get("content") == "External between local writes" for m in pulled_messages)
        assert any(m.get("content") == "Second local notice" for m in pulled_messages)
    finally:
        ui.close()


def test_cancel_arriving_in_turn_a_finishing_write_in_turn_b_does_not_leak_silent_flag(baseline, monkeypatch):
    import threading

    session = baseline.session("cancel-cross-turn-write-lag")
    store = session.openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()

    io, _ = _make_acp_io()
    config = replace(session.siada_config, io=io, acp_mode=True)
    commands = SlashCommands(io=io)
    ui = ControllerUI(config, commands, lambda: session)
    binding = store.frontend_history_binding(ui._history_nonce)
    assert binding is not None

    entered_write = threading.Event()
    allow_write = threading.Event()
    real_record_op = store.record_frontend_operation_result

    def slow_record_op(*args, **kwargs):
        entered_write.set()
        assert allow_write.wait(timeout=5)
        return real_record_op(*args, **kwargs)

    monkeypatch.setattr(store, "record_frontend_operation_result", slow_record_op)

    cancel_op = {
        **binding,
        "type": "ui.cancel_requested",
        "requestId": "req-cancel-turn-a-slow",
        "timestamp": "2026-01-01T00:00:01.000Z",
        "payload": {"target_kind": "turn", "silent": True},
    }

    try:
        with session_jsonl.history_turn(store, "turn-a"):
            worker = threading.Thread(target=ui.record_history_operation, args=(cancel_op,))
            worker.start()
            # Ensure target (session_id, "turn-a") was captured while turn A was active.
            assert entered_write.wait(timeout=5)

        # Turn A has ended; turn B begins BEFORE the slow write finishes.
        with session_jsonl.history_turn(store, "turn-b"):
            allow_write.set()
            worker.join(timeout=5)
            assert not worker.is_alive()

            # Turn B must NOT inherit turn A's silent cancel flag.
            assert ui.consume_silent_cancel(session_id=store.session_id, turn_id="turn-b") is False
    finally:
        allow_write.set()
        ui.close()


@pytest.mark.asyncio
async def test_real_stdin_blocked_pull_history_delivers_etx_immediately_and_runs_prompt_after_done(
    baseline, monkeypatch,
):
    """End-to-end real stdin + Controller.run_async() verification:
    With history reads blocked, sending pullHistory -> prompt -> cancel -> ETX over
    stdin must deliver ETX BEFORE the history read unblocks, and the queued prompt
    must wait until session/pullHistoryDone is emitted before starting.
    """
    import asyncio
    import os
    import sys
    import threading
    from siada.io.stdin_interrupt_monitor import StdinInterruptMonitor
    from siada.services.file_session import FileSession

    session = baseline.session("stdin-blocked-pull-etx")
    store = session.openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()
    store.add_items_sync([{"role": "user", "content": "Initial message"}])

    external_store = FileSession(
        session_id=store.session_id,
        sessions_dir=store.sessions_dir,
        project_root=store.project_root,
    )

    io, sent = _make_acp_io()
    config = replace(session.siada_config, io=io, acp_mode=True)
    commands = SlashCommands(io=io)

    r_fd, w_fd = os.pipe()
    pipe_reader = os.fdopen(r_fd, "rb", buffering=0)
    pipe_writer = os.fdopen(w_fd, "wb", buffering=0)
    monitor = StdinInterruptMonitor()

    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=pipe_reader))
    monkeypatch.setattr("siada.io.stdin_interrupt_monitor.get_stdin_monitor", lambda: monitor)
    monkeypatch.setattr("siada.io.stdin_interrupt_monitor.is_monitor_active", lambda: True)
    monkeypatch.setattr(Controller, "_start_preload_agent", lambda self: self._preload_complete.set())
    monkeypatch.setattr(ControllerUI, "send_quota_update_async", lambda self: None)
    monkeypatch.setattr(ControllerUI, "_start_quota_timer", lambda self, **kwargs: None)
    monkeypatch.setattr(ControllerUI, "_resolve_ui_theme", lambda self: "dark")

    controller = Controller(config, commands, session=session)
    monkeypatch.setattr(controller.turn_policy, "start_session", AsyncMock(return_value=None))
    monkeypatch.setattr(controller.turn_policy, "end_session", AsyncMock(return_value=None))

    # Publish the in-memory binding and remember the baseline snapshot.
    controller.ui.show_announcements()
    controller.ui.remember_history_state(session)
    binding = controller.ui._sent_history_binding
    assert binding is not None

    # External writer adds a message so pullHistory has real history to return.
    external_store.add_items_sync([{"role": "assistant", "content": "External message during pull"}])

    timeline: list[str] = []
    pull_read_started = threading.Event()
    allow_pull_read = threading.Event()
    cancel_persist_started = threading.Event()
    allow_cancel_persist = threading.Event()
    etx_delivered = asyncio.Event()
    turn_started = asyncio.Event()
    turn_finished = asyncio.Event()

    real_read_history = store.read_history_events
    real_record_op = store.record_frontend_operation_result

    def blocked_read_history(*args, **kwargs):
        pull_read_started.set()
        assert allow_pull_read.wait(timeout=5)
        return real_read_history(*args, **kwargs)

    def blocked_cancel_persist(*args, **kwargs):
        cancel_persist_started.set()
        assert allow_cancel_persist.wait(timeout=5)
        return real_record_op(*args, **kwargs)

    monkeypatch.setattr(store, "read_history_events", blocked_read_history)
    monkeypatch.setattr(store, "record_frontend_operation_result", blocked_cancel_persist)

    real_send_sync = io.acp_adapter.transport.send_sync

    def tracking_send_sync(msg):
        real_send_sync(msg)
        if getattr(msg, "method", None) == "session/pullHistoryDone":
            timeline.append("pullHistoryDone")

    io.acp_adapter.transport.send_sync = tracking_send_sync

    real_kb_interrupt = controller.keyboard_interrupt

    def tracking_kb_interrupt():
        timeline.append("etx")
        etx_delivered.set()
        real_kb_interrupt()

    monkeypatch.setattr(controller, "keyboard_interrupt", tracking_kb_interrupt)

    async def fake_execute_turn(user_input, user_initiated, *, submission_id=None):
        timeline.append(f"turn:{user_input}")
        turn_started.set()
        turn_finished.set()
        return None

    monkeypatch.setattr(controller, "_execute_turn", fake_execute_turn)

    def write_frame(body: str) -> None:
        pipe_writer.write(f"<<<SIADA_MSG_START>>>\n{body}\n<<<SIADA_MSG_END>>>\n".encode("utf-8"))

    monitor.start()
    run_task = asyncio.create_task(controller.run_async())
    try:
        # Wait until run_async has registered handlers on the monitor.
        for _ in range(50):
            if monitor._pull_history_handler is not None:
                break
            await asyncio.sleep(0.01)
        assert monitor._pull_history_handler is not None

        # 1. Send session/pullHistory and wait until its worker thread blocks on disk.
        write_frame(json.dumps({"jsonrpc": "2.0", "method": "session/pullHistory", "params": {}}))
        assert await asyncio.to_thread(pull_read_started.wait, 5.0)

        # 2. Send a normal prompt, then a turn cancel notification, then raw ETX (\x03).
        write_frame(json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "agent/execute",
            "params": {"prompt": "Prompt after pull"},
        }))
        write_frame(json.dumps({
            "jsonrpc": "2.0",
            "method": "ui/historyOperation",
            "params": {
                **binding,
                "type": "ui.cancel_requested",
                "requestId": "req-cancel-while-pull-blocked",
                "timestamp": "2026-01-01T00:00:01.000Z",
                "payload": {"target_kind": "turn", "silent": True},
            },
        }))
        pipe_writer.write(b"\x03")

        # ETX must arrive while BOTH pullHistory read and cancel disk persistence are still blocked.
        await asyncio.wait_for(etx_delivered.wait(), timeout=2.0)
        assert not allow_pull_read.is_set()
        assert not turn_started.is_set()
        assert "pullHistoryDone" not in timeline

        # 3. Unblock the history read: pullHistoryDone must be emitted BEFORE the prompt starts.
        allow_pull_read.set()
        await asyncio.wait_for(turn_finished.wait(), timeout=5.0)
        assert timeline.index("etx") < timeline.index("pullHistoryDone") < timeline.index("turn:Prompt after pull")

        pull_msgs = [msg for msg in sent if getattr(msg, "method", None) == "session/pullHistoryDone"]
        assert len(pull_msgs) == 1
        assert any(
            m.get("content") == "External message during pull"
            for m in pull_msgs[0].params.get("messages", [])
        )

        # 4. Unblock background cancel audit persistence and verify it lands in JSONL cleanly.
        assert await asyncio.to_thread(cancel_persist_started.wait, 5.0)
        allow_cancel_persist.set()
        if controller._history_op_tasks:
            await asyncio.wait(tuple(controller._history_op_tasks), timeout=5.0)
        _, events = real_read_history()
        assert any(
            row["type"] == "ui.cancel_requested" and row.get("request_id") == "req-cancel-while-pull-blocked"
            for row in events
        )
    finally:
        allow_pull_read.set()
        allow_cancel_persist.set()
        try:
            pipe_writer.close()
        except OSError:
            pass
        await asyncio.wait_for(run_task, timeout=5.0)
        monitor.stop()
        try:
            pipe_reader.close()
        except OSError:
            pass


@pytest.mark.asyncio
async def test_pull_history_discards_stale_result_after_session_switch(baseline, monkeypatch):
    import asyncio
    import threading

    session_a = baseline.session("pull-switch-a")
    session_b = baseline.session("pull-switch-b")
    for sess in (session_a, session_b):
        sess.openai_session.migrate_legacy_context_sync(allow_history_only=True)
        sess.openai_session.migrate_to_jsonl_sync()
    session_a.openai_session.add_items_sync([{"role": "user", "content": "Session A message"}])
    session_b.openai_session.add_items_sync([{"role": "user", "content": "Session B message"}])

    io, sent = _make_acp_io()
    config = replace(session_a.siada_config, io=io, acp_mode=True)
    commands = SlashCommands(io=io)
    monkeypatch.setattr(Controller, "_start_preload_agent", lambda self: self._preload_complete.set())
    monkeypatch.setattr(ControllerUI, "send_quota_update_async", lambda self: None)
    monkeypatch.setattr(ControllerUI, "_start_quota_timer", lambda self, **kwargs: None)
    monkeypatch.setattr("siada.io.stdin_interrupt_monitor.is_monitor_active", lambda: False)

    controller = Controller(config, commands, session=session_a)
    controller._loop = asyncio.get_running_loop()
    controller._accepting_commands = True
    controller.ui.remember_history_state(session_a)

    read_started = threading.Event()
    allow_read = threading.Event()
    real_read_a = session_a.openai_session.read_history_events

    def slow_read_a(*args, **kwargs):
        read_started.set()
        assert allow_read.wait(timeout=5)
        return real_read_a(*args, **kwargs)

    monkeypatch.setattr(session_a.openai_session, "read_history_events", slow_read_a)

    try:
        controller._schedule_pull_history(force_snapshot=True)
        assert await asyncio.to_thread(read_started.wait, 5.0)

        # Switch active session to B while session A's pullHistory is still reading disk.
        controller.activate_session(session_b)
        controller.ui.remember_history_state(session_b)
        snap_b = controller.ui._known_snapshot
        sent.clear()

        allow_read.set()
        if controller._pull_history_tasks:
            await asyncio.gather(*tuple(controller._pull_history_tasks), return_exceptions=True)

        # Session A's stale pullHistory result must be discarded without emitting or clobbering B's snapshot.
        assert [msg for msg in sent if getattr(msg, "method", None) == "session/pullHistoryDone"] == []
        assert controller.ui._known_snapshot == snap_b
    finally:
        allow_read.set()
        controller.ui.close()


def test_stdin_cancel_fast_path_validates_binding_dedups_and_persists_in_background(baseline):
    session = baseline.session("stdin-cancel-fast-path")
    store = session.openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()

    io, _ = _make_acp_io()
    config = replace(session.siada_config, io=io, acp_mode=True)
    commands = SlashCommands(io=io)
    ui = ControllerUI(config, commands, lambda: session)
    ui.remember_history_state(session)
    binding = ui._sent_history_binding
    assert binding is not None

    scheduled: list = []

    try:
        with session_jsonl.history_turn(store, "turn-fast-a"):
            # Invalid binding must be rejected without binding silent cancel or scheduling persistence.
            ui.handle_stdin_history_operation(
                {
                    **binding,
                    "binding": "wrong-binding",
                    "type": "ui.cancel_requested",
                    "requestId": "req-bad-binding",
                    "timestamp": "2026-01-01T00:00:01.000Z",
                    "payload": {"target_kind": "turn", "silent": True},
                },
                schedule_persist=scheduled.append,
            )
            assert scheduled == []
            assert ui.consume_silent_cancel(session_id=store.session_id, turn_id="turn-fast-a") is False

            # Valid binding binds target turn immediately in memory BEFORE background persistence runs.
            valid_cancel = {
                **binding,
                "type": "ui.cancel_requested",
                "requestId": "req-fast-cancel-1",
                "timestamp": "2026-01-01T00:00:02.000Z",
                "payload": {"target_kind": "turn", "silent": True},
            }
            ui.handle_stdin_history_operation(valid_cancel, schedule_persist=scheduled.append)
            assert len(scheduled) == 1
            # Disk has NOT been written yet, yet silent cancel is already available for turn A.
            _, events_before = store.read_history_events()
            assert [r for r in events_before if r["type"] == "ui.cancel_requested"] == []
            assert ui.consume_silent_cancel(session_id=store.session_id, turn_id="turn-fast-a") is True

        # Replaying the exact same requestId in turn B must be rejected in memory before disk.
        with session_jsonl.history_turn(store, "turn-fast-b"):
            ui.handle_stdin_history_operation(valid_cancel, schedule_persist=scheduled.append)
            assert len(scheduled) == 1
            assert ui.consume_silent_cancel(session_id=store.session_id, turn_id="turn-fast-b") is False

        # Running the scheduled background persistence writes the audit event and advances snapshot.
        scheduled[0]()
        _, events_after = store.read_history_events()
        cancel_events = [r for r in events_after if r["type"] == "ui.cancel_requested"]
        assert len(cancel_events) == 1
        assert cancel_events[0]["request_id"] == "req-fast-cancel-1"
    finally:
        ui.close()
