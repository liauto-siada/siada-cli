"""Tests for siada.support.message_classifier.format_native_items_for_display.

Focuses on the /resume + deferred-rendering UI history path: hidden
<system-reminder> blocks (merged into user input by
merge_goal_reminder_into_input) must never resurface as visible chat text
when a session is replayed.

Stripping is a WHOLE-match check (see _is_whole_system_reminder), not a
substring search-and-remove: only a content part / message that is
*entirely* a system-reminder block (starts with the opening tag, ends with
the matching closing tag) gets dropped. A reminder tag merely appearing
somewhere inside otherwise-real user text (e.g. a user quoting/pasting a
previously-rendered reminder back into a new message) must be left
untouched -- that's real conversation history, not a harness nudge, and
naively stripping substrings previously caused a worse bug: a combined
regex let a hyphen-opening tag pair with an underscore-closing tag (or
vice versa), leaving the rest of the outer block dangling in the render.
"""

import copy

import pytest

from siada.support.message_classifier import format_native_items_for_display, is_hidden_runtime_text


def test_curr_time_history_replays_stored_output_with_matching_call():
    output = "It is 2026-12-17 09:00:00 UTC."
    items = [
        {"type": "function_call", "name": "curr_time", "call_id": "clock", "arguments": "{}"},
        {"type": "function_call", "name": "curr_time", "call_id": "pending", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "clock", "output": output},
    ]

    assert format_native_items_for_display(items) == [
        {"role": "assistant", "content": f"curr_time · {output}", "subtype": "tool_use"},
        {"role": "assistant", "content": "curr_time", "subtype": "tool_use"},
    ]


@pytest.mark.parametrize("include_tool_metadata", [False, True])
@pytest.mark.parametrize("fields,expected", [
    ({"summary": [{"type": "summary_text", "text": "Inspect the call chain."}]}, "Inspect the call chain."),
    ({"content": [{"type": "reasoning_text", "text": "Full reasoning."}]}, "Full reasoning."),
    ({"content": "Legacy reasoning."}, "Legacy reasoning."),
    ({"summary": [
        {"type": "summary_text", "text": "First paragraph."},
        {"type": "summary_text", "text": "Second paragraph."},
    ]}, "First paragraph.\n\nSecond paragraph."),
    ({"content": [{"type": "reasoning_text", "text": "Full reasoning."}],
      "summary": [{"type": "summary_text", "text": "Short summary."}]}, "Full reasoning."),
    ({"content": [{"type": "reasoning_text", "text": "  "}],
      "summary": [{"type": "summary_text", "text": "Available summary."}]}, "Available summary."),
    ({"summary": [None, {"type": "summary_text", "text": None},
                  {"type": "summary_text", "text": "Available summary."}]}, "Available summary."),
])
def test_reasoning_history_is_replayed_as_thinking(fields, expected, include_tool_metadata):
    user = {"role": "user", "content": "inspect the code"}
    assistant = {"role": "assistant", "content": "The bug is fixed."}
    reasoning = {"type": "reasoning", "id": "synthetic-reasoning", **fields,
                 "encrypted_content": "synthetic-opaque-state", "provider_data": {"signature": "synthetic-signature"}}
    items = [user, reasoning, assistant]
    original = copy.deepcopy(items)

    assert format_native_items_for_display(items, include_tool_metadata=include_tool_metadata) == [
        user,
        {"role": "assistant", "content": expected, "subtype": "thinking"},
        assistant,
    ]
    assert items == original


@pytest.mark.parametrize("fields", [
    {},
    {"summary": []},
    {"summary": [{"type": "summary_text", "text": " "}]},
    {"content": [{"type": "reasoning_text", "text": "\n"}]},
    {"summary": [{"type": "summary_text", "text": "<system-reminder>Internal reminder</system-reminder>"}]},
    {"content": [{"type": "reasoning_text", "text": "<system-reminder>Internal reminder</system-reminder>"}]},
])
def test_reasoning_without_visible_text_does_not_replay_opaque_state(fields):
    items = [{"type": "reasoning", "id": "synthetic-reasoning", **fields,
              "encrypted_content": "synthetic-opaque-state", "provider_data": {"signature": "synthetic-signature"}}]
    original = copy.deepcopy(items)

    assert format_native_items_for_display(items) == []
    assert items == original


@pytest.mark.asyncio
async def test_resume_replays_reasoning_from_full_ui_history_after_compaction(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from siada.foundation import eval_observer
    from siada.services.file_session import FileSession
    from siada.services.session_management import SessionManager
    from siada.support.slash_commands import SlashCommands
    from siada.utils import DirectoryUtils

    sessions_dir = tmp_path / "sessions"
    monkeypatch.setattr(DirectoryUtils, "get_global_sessions_dir", lambda _: str(sessions_dir))
    monkeypatch.setattr(eval_observer, "_get_factory", lambda: None)
    store = FileSession("synthetic-resume", sessions_dir)
    user = {"role": "user", "content": "inspect the code"}
    assistant = {"role": "assistant", "content": "The bug is fixed."}
    reasoning = {"type": "reasoning", "id": "synthetic-reasoning", "content": [
        {"type": "reasoning_text", "text": "Inspect the call chain."},
    ], "encrypted_content": "synthetic-opaque-state"}
    items = [user, reasoning, assistant]
    await store.add_items(items)
    await store.migrate_legacy_context(allow_history_only=True)
    snapshot = store.get_context_snapshot_sync()
    compacted = [{"role": "system", "content": "Compacted model context"}]
    store.replace_context_items_sync(compacted, expected_version=snapshot["context_version"])
    data = SessionManager(str(tmp_path)).load_session(store.session_id)
    sent = []
    transport = SimpleNamespace(is_connected=True, send_sync=sent.append)
    io = SimpleNamespace(acp_adapter=SimpleNamespace(transport=transport))

    SlashCommands._send_history_to_ui(SimpleNamespace(io=io), data.items)

    assert len(sent) == 1
    assert sent[0].method == "ui/loadHistory"
    assert sent[0].params == {"messages": [
        user,
        {"role": "assistant", "content": "Inspect the call chain.", "subtype": "thinking"},
        assistant,
    ]}
    assert data.items == items
    assert store.get_history_items_sync() == items
    assert store.get_context_snapshot_sync()["items"] == compacted


@pytest.mark.parametrize("role", ["system", "developer"])
@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("content_list", [False, True])
@pytest.mark.parametrize("include_tool_metadata", [False, True])
def test_model_context_roles_are_hidden(role, typed, content_list, include_tool_metadata):
    content = [{"type": "input_text", "text": "Internal model context"}] if content_list else "Internal model context"
    hidden = {"role": role, "content": content}
    if typed:
        hidden["type"] = "message"
    user = {"role": "user", "content": "continue the task"}
    assistant = {"role": "assistant", "content": "I will continue."}
    items = [user, hidden, assistant]
    original = copy.deepcopy(items)

    assert format_native_items_for_display(items, include_tool_metadata=include_tool_metadata) == [user, assistant]
    assert items == original


@pytest.mark.parametrize("include_tool_metadata", [False, True])
def test_session_resume_notice_is_hidden_without_consuming_runtime_state(include_tool_metadata):
    from siada.services.background_task_state import stage_resume
    from siada.services.session_runtime_state import empty_state

    state, notice = stage_resume(None, empty_state("synthetic-resume"))
    items = [{"role": "system", "content": notice}]
    original_items = copy.deepcopy(items)
    original_state = copy.deepcopy(state)

    assert notice.startswith("[Session resume notice]")
    assert not is_hidden_runtime_text(notice)
    assert format_native_items_for_display(items, include_tool_metadata=include_tool_metadata) == []
    assert items == original_items
    assert state == original_state
    assert state["pending_notifications"] == [notice]


@pytest.mark.parametrize("role", ["user", "assistant"])
@pytest.mark.parametrize("content_list", [False, True])
def test_conversation_text_quoting_resume_notice_is_preserved(role, content_list):
    text = "[Session resume notice] resume_id=synthetic-resume\n# Session Resumed\nPlease explain this notice."
    content = [{"type": "text", "text": text}] if content_list else text

    assert format_native_items_for_display([{"role": role, "content": content}]) == [
        {"role": role, "content": text},
    ]


@pytest.mark.parametrize("tag", ["system-reminder", "system_reminder"])
@pytest.mark.parametrize("content_list", [False, True])
def test_user_input_wrapped_verifier_feedback_is_hidden(tag, content_list):
    feedback = f"<user_input><{tag}>Completion verifier result: not passed.</{tag}></user_input>"
    content = [{"type": "input_text", "text": feedback}] if content_list else feedback

    assert is_hidden_runtime_text(feedback)
    assert format_native_items_for_display([{"role": "user", "content": content}]) == []


def test_wrapped_feedback_part_does_not_hide_sibling_human_input():
    items = [{"role": "user", "content": [
        {"type": "input_text", "text": "<user_input>continue the task</user_input>"},
        {"type": "input_text", "text": "<user_input><system-reminder>retry</system-reminder></user_input>"},
    ]}]

    assert format_native_items_for_display(items) == [{"role": "user", "content": "continue the task"}]


def test_wrapped_human_quote_of_reminder_is_preserved():
    text = "Please explain <system-reminder>retry</system-reminder>"
    wrapped = f"<user_input>{text}</user_input>"

    assert not is_hidden_runtime_text(wrapped)
    assert format_native_items_for_display([{"role": "user", "content": wrapped}]) == [
        {"role": "user", "content": text}
    ]


def test_wrapped_reminder_with_source_attribute_is_hidden():
    text = '<user_input><system-reminder source="siada.runtime.retry">retry</system-reminder></user_input>'
    assert is_hidden_runtime_text(text)


def test_wrapped_mismatched_reminder_tags_are_not_hidden():
    text = '<user_input><system-reminder>retry</system_reminder></user_input>'
    assert not is_hidden_runtime_text(text)


def test_strips_system_reminder_from_list_content_user_message():
    """A goal-reminder-augmented user turn (list content with a separate
    input_text reminder part) should render with only the real text —
    the whole-reminder part itself must be dropped."""
    items = [
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "please fix the bug"},
                {
                    "type": "input_text",
                    "text": (
                        "<system-reminder>\n"
                        "Continue working toward the active session goal.\n"
                        "<untrusted_objective>ship it</untrusted_objective>\n"
                        "</system-reminder>"
                    ),
                },
            ],
        }
    ]

    result = format_native_items_for_display(items)

    assert result == [{"role": "user", "content": "please fix the bug"}]
    assert "system-reminder" not in result[0]["content"]


def test_partial_reminder_embedded_in_real_text_is_left_untouched():
    """A reminder-looking tag that only appears *inside* otherwise-real
    text (not as a dedicated whole content part) must NOT be stripped —
    this is real conversation text (e.g. the user pasted it), not a
    harness nudge, since reminders are always injected as their own
    dedicated part/message, never spliced into existing text."""
    items = [
        {
            "type": "message",
            "role": "user",
            "content": (
                "hello there"
                "<system-reminder>Continue working toward the active session goal.</system-reminder>"
            ),
        }
    ]

    result = format_native_items_for_display(items)

    # Left completely unmodified — not a whole-message reminder.
    assert result == [
        {
            "role": "user",
            "content": (
                "hello there"
                "<system-reminder>Continue working toward the active session goal.</system-reminder>"
            ),
        }
    ]


def test_message_with_only_system_reminder_is_dropped():
    """If a turn's entire text content is the hidden reminder (no real
    text), it must not produce an empty/whitespace chat bubble."""
    items = [
        {
            "type": "message",
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": "<system-reminder>just a nudge</system-reminder>",
                },
            ],
        }
    ]

    assert format_native_items_for_display(items) == []


def test_message_with_only_underscore_system_reminder_is_dropped():
    """Legacy-format regression test: TodoReminderFilter used to inject its
    standalone reminder message with the underscore spelling
    "<system_reminder>" before being unified onto the same "<system-reminder>"
    (hyphen) tag as the goal reminder. Sessions persisted before that change
    still have the underscore spelling on disk, so it must keep being
    dropped on replay when it's the message's entire content."""
    items = [
        {
            "type": "message",
            "role": "user",
            "content": (
                "<system_reminder>\n"
                "The todo_write tool hasn't been used recently. If you're working on "
                "tasks that would benefit from tracking progress, consider using the "
                "todo_write tool to track progress.\n"
                "</system_reminder>"
            ),
        }
    ]

    assert format_native_items_for_display(items) == []


def test_normal_user_message_without_reminder_unaffected():
    items = [
        {"type": "message", "role": "user", "content": "hi there"},
    ]

    assert format_native_items_for_display(items) == [
        {"role": "user", "content": "hi there"}
    ]


def test_goal_command_with_pasted_reminder_keeps_real_part_drops_whole_reminder_part():
    """Real-world repro: a user quotes/pastes a previously leaked reminder
    bubble back into a new /goal command. The turn ends up with two
    content parts:
    - the real "/goal ..." text, which happens to *contain* a pasted
      underscore-tag reminder in the middle — not a whole reminder, so it
      must be preserved verbatim (it's real conversation text);
    - the freshly-injected hyphen-tag goal reminder, appended as its own
      dedicated content part by merge_goal_reminder_into_input, whose
      <untrusted_objective> happens to itself quote the same pasted
      underscore block — this whole part IS the reminder, so it must be
      dropped entirely.
    """
    pasted_part_text = (
        "/goal > <system_reminder>\n"
        "  The todo_write tool hasn't been used recently.\n"
        "  </system_reminder> 这个还是会渲染，是不是遗漏了某些消息格式？修复一下"
    )
    items = [
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": pasted_part_text},
                {
                    "type": "input_text",
                    "text": (
                        "<system-reminder>\n"
                        "Continue working toward the active session goal.\n"
                        "<untrusted_objective>\n"
                        "> <system_reminder>\n"
                        "  The todo_write tool hasn't been used recently.\n"
                        "  </system_reminder> 这个还是会渲染，是不是遗漏了某些消息格式？修复一下\n"
                        "</untrusted_objective>\n"
                        "Avoid repeating work that is already done.\n"
                        "</system-reminder>"
                    ),
                },
            ],
        }
    ]

    result = format_native_items_for_display(items)

    # The pasted-reminder part is real text and must survive verbatim;
    # the dedicated goal-reminder part must be gone entirely.
    assert result == [{"role": "user", "content": pasted_part_text}]
    content = result[0]["content"]
    assert "Avoid repeating work" not in content
    assert "untrusted_objective" not in content


def test_goal_kickoff_turn_resume_renders_exactly_what_the_human_typed():
    """Regression test for the /goal <user_input>-wrap fix: after
    Controller._build_pending_input_for_ai_analysis started wrapping the
    "/goal <objective>" text in <user_input>...</user_input>, resuming /
    re-rendering that session must still restore exactly the literal text
    the human typed — tags stripped, /goal prefix kept, and the appended
    goal-reminder part dropped entirely."""
    objective = "使用worktree 为当前项目增加一个功能"
    items = [
        {
            "type": "message",
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": f"<user_input>/goal {objective}</user_input>",
                },
                {
                    "type": "input_text",
                    "text": (
                        "<system-reminder>\n"
                        "Continue working toward the active session goal.\n"
                        "<untrusted_objective>\n"
                        f"{objective}\n"
                        "</untrusted_objective>\n"
                        "Avoid repeating work that is already done.\n"
                        "</system-reminder>"
                    ),
                },
            ],
        }
    ]

    result = format_native_items_for_display(items)

    assert result == [{"role": "user", "content": f"/goal {objective}"}]


def test_strips_user_input_tag_from_user_message():
    """Every user turn is wrapped in <user_input>...</user_input> at the
    entry point (TUI/Feishu, see marker.wrap_user_input); the display
    layer must recover exactly what the human typed, tag-free."""
    items = [
        {
            "type": "message",
            "role": "user",
            "content": "<user_input>please fix the bug</user_input>",
        }
    ]

    assert format_native_items_for_display(items) == [
        {"role": "user", "content": "please fix the bug"}
    ]


def test_strips_both_task_and_user_input_wrappers():
    """The <task>...</task> wrapper (added by the agent, discards the
    tail) and the inner <user_input>...</user_input> tag (added at the
    entry point, keeps the body) can both be present on the same turn —
    both must be removed, leaving only the literal human text."""
    items = [
        {
            "type": "message",
            "role": "user",
            "content": (
                "<task><user_input>please fix the bug</user_input></task>"
                "\nSome goal context appended after </task>"
            ),
        }
    ]

    assert format_native_items_for_display(items) == [
        {"role": "user", "content": "please fix the bug"}
    ]


def test_standalone_reminder_message_dropped_even_when_goal_command_is_a_separate_item():
    """First reported bug shape: TodoReminderFilter's standalone reminder
    (legacy underscore tag) is persisted as its own separate message item
    -- not spliced into the "/goal ..." command's own content. Each item
    is judged independently: the /goal command text is real and must be
    kept as-is, the standalone reminder-only item must be dropped."""
    items = [
        {"type": "message", "role": "user", "content": "/goal ship the feature"},
        {
            "type": "message",
            "role": "user",
            "content": (
                "<system_reminder>  The todo_write tool hasn't been used "
                "recently. Here are the existing contents of your todo list:  "
                "1. [completed] do the thing  </system_reminder>"
            ),
        },
    ]

    result = format_native_items_for_display(items)

    assert result == [{"role": "user", "content": "/goal ship the feature"}]


def test_reminder_with_source_attribute_is_dropped():
    """The repeated-tool reminder names its source in the opening tag."""
    items = [
        {"role": "user", "content": "run the tests"},
        {
            "role": "user",
            "content": (
                '<system-reminder source="siada.runtime.repeated-tool">\n'
                "Three completed calls to run_cmd used equivalent arguments.\n"
                "</system-reminder>"
            ),
        },
    ]

    assert format_native_items_for_display(items) == [
        {"role": "user", "content": "run the tests"}
    ]


def test_attribute_tag_still_requires_the_matching_closing_spelling():
    from siada.support.message_classifier import is_hidden_runtime_text

    assert is_hidden_runtime_text('<system-reminder source="x">body</system-reminder>')
    assert not is_hidden_runtime_text('<system-reminder source="x">body</system_reminder>')
    assert not is_hidden_runtime_text('please see <system-reminder source="x">body</system-reminder>')
    assert not is_hidden_runtime_text("<system-reminderx>body</system-reminder>")


def test_wrapped_git_snapshot_is_hidden_without_special_case():
    from siada.services.git_snapshot import GitSnapshot, render_git_snapshot_text
    from siada.support.message_classifier import is_hidden_runtime_content, is_hidden_runtime_text

    snapshot = render_git_snapshot_text(GitSnapshot(
        branch="main", head="abc1234", upstream="", ahead=0, behind=0,
        entries=(), total_changes=0, staged=0, unstaged=0, untracked=0,
        captured_at="2026-01-02T03:04:05Z",
    ))
    assert is_hidden_runtime_text(snapshot)
    assert is_hidden_runtime_content([{"type": "input_text", "text": snapshot}])
    items = [{"role": "user", "content": [
        {"type": "input_text", "text": "fix it"},
        {"type": "input_text", "text": snapshot},
    ]}]
    assert format_native_items_for_display(items) == [{"role": "user", "content": "fix it"}]
    assert not is_hidden_runtime_text("please explain " + snapshot)


def test_hidden_runtime_content_requires_every_part_to_be_hidden():
    from siada.support.message_classifier import is_hidden_runtime_content

    reminder = "<system-reminder>\nnudge\n</system-reminder>"
    assert is_hidden_runtime_content(reminder)
    assert is_hidden_runtime_content([{"type": "input_text", "text": reminder}])
    assert not is_hidden_runtime_content([
        {"type": "input_text", "text": "real text"},
        {"type": "input_text", "text": reminder},
    ])
    assert not is_hidden_runtime_content([])
    assert not is_hidden_runtime_content("real text")
