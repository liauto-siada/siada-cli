"""Project committed session events into terminal history and Goal detail."""

from collections import Counter


def _format_config_selected(payload: dict) -> str | None:
    setting = payload.get("setting")
    value = payload.get("value")
    if not isinstance(setting, str) or not isinstance(value, str) or not value:
        return None
    if setting == "model":
        return f"Switched model to {value}"
    if setting == "mode":
        return f"Mode set to {value}"
    if setting in ("effort", "reasoning_effort"):
        return f"Reasoning effort set to: {value}"
    return None


def _format_history_changed(payload: dict) -> str | None:
    action = payload.get("action")
    checkpoint_id = payload.get("checkpoint_id")
    if action == "restore":
        return f"Restored from checkpoint '{checkpoint_id}'" if checkpoint_id else "Restored from checkpoint"
    if action == "undo":
        return f"Undone checkpoint '{checkpoint_id}'" if checkpoint_id else "Undone checkpoint"
    return None


def _project_display_event(
    event: dict,
    *,
    transcript_request_ids: set[str],
    compaction_starts: dict[str, dict],
    has_compaction_notice_after: bool,
) -> dict | None:
    kind = event["type"]
    payload = event["payload"]
    base = {
        "eventId": event["event_id"],
        "timestamp": event["timestamp"],
    }

    if kind == "ui.command_echo":
        text = payload.get("text")
        if isinstance(text, str) and text:
            if request_id := event.get("request_id"):
                base["commandEchoRequestId"] = request_id
            return {**base, "role": "user", "type": "user", "content": text, "author": "You"}
        return None

    if kind == "ui.transcript_item":
        item_kind = payload.get("kind")
        content = payload.get("content")
        if not isinstance(content, str) or not content.strip():
            return None
        if item_kind in ("info", "warning", "compaction_notice"):
            return {**base, "role": "assistant", "type": "agent", "content": content, "subtype": "tool_use"}
        if item_kind == "error":
            return {**base, "role": "assistant", "type": "agent", "content": content, "subtype": "error"}
        if item_kind == "hook":
            projected = {**base, "role": "assistant", "type": "agent", "content": content, "subtype": "hook"}
            if isinstance(payload.get("hook_event"), str):
                projected["hookEvent"] = payload["hook_event"]
            if isinstance(payload.get("hook_status"), str):
                projected["hookStatus"] = payload["hook_status"]
            return projected
        if item_kind == "slash_command_result":
            projected = {
                **base,
                "role": "assistant",
                "type": "error" if payload.get("error") is True else "agent",
                "content": content,
                "subtype": "slash_command_result",
            }
            if isinstance(payload.get("command"), str):
                projected["command"] = payload["command"]
            if isinstance(payload.get("command_id"), str):
                projected["commandId"] = payload["command_id"]
            return projected
        return None

    if kind == "turn.interrupted":
        if payload.get("silent") is True:
            return None
        message = payload.get("message")
        text = message if isinstance(message, str) and message else "Execution interrupted"
        return {**base, "role": "system", "type": "system", "content": text, "author": "System"}

    if kind == "ui.config_selected":
        request_id = event.get("request_id")
        if isinstance(request_id, str) and request_id in transcript_request_ids:
            return None
        label = _format_config_selected(payload)
        if label is None:
            return None
        return {**base, "role": "assistant", "type": "agent", "content": label, "subtype": "tool_use"}

    if kind == "context.compaction.finished":
        if payload.get("status") != "committed" or has_compaction_notice_after:
            return None
        start = compaction_starts.get(payload.get("compaction_id", ""))
        before = start.get("items_before") if isinstance(start, dict) else None
        after = payload.get("items_after")
        if type(before) is int and type(after) is int:
            removed = before - after
            content = f"Compacted: {before} → {after} messages ({removed} removed)"
            return {**base, "role": "assistant", "type": "agent", "content": content, "subtype": "tool_use"}
        return None

    if kind == "session.history_changed":
        request_id = event.get("request_id")
        if isinstance(request_id, str) and request_id in transcript_request_ids:
            return None
        label = _format_history_changed(payload)
        if label is None:
            return None
        return {**base, "role": "system", "type": "system", "content": label, "author": "System"}

    return None


def _duplicate_command_echo_ids(events: list[dict], visible_user_by_event_id: dict[str, str]) -> set[str]:
    """Identify ui.command_echo events superseded by a matching persisted user message."""
    duplicate_ids: set[str] = set()
    for index, event in enumerate(events):
        if event["type"] != "ui.command_echo":
            continue
        echo_text = event["payload"].get("text")
        if not isinstance(echo_text, str):
            continue
        normalized_echo = echo_text.strip()
        if not normalized_echo:
            continue
        for following in events[index + 1:]:
            next_type = following["type"]
            if next_type == "ui.command_echo":
                break
            if next_type == "message":
                user_text = visible_user_by_event_id.get(following["event_id"])
                if (
                    not following.get("submission_id")
                    and user_text is not None and user_text.strip() == normalized_echo
                ):
                    duplicate_ids.add(event["event_id"])
                break
    return duplicate_ids


def _legacy_effort_echo_ids(events: list[dict]) -> set[str]:
    duplicate_ids = set()
    for selection, notice in zip(events, events[1:]):
        if (
            selection["type"] == "ui.config_selected"
            and selection["payload"].get("setting") in ("effort", "reasoning_effort")
            and notice["type"] == "ui.transcript_item"
            and notice.get("source") == "backend"
            and not notice.get("request_id")
            and notice["payload"].get("kind") == "info"
            and (label := _format_config_selected(selection["payload"])) is not None
            and notice["payload"].get("content") == label
        ):
            duplicate_ids.add(selection["event_id"])
    return duplicate_ids


def format_history_snapshot(header: dict, events: list[dict]) -> dict:
    from siada.support.message_classifier import format_native_items_for_display

    native = sorted(
        (event for event in events if event["type"] == "message"),
        key=lambda event: event["item_index"],
    )
    displayable = [event for event in native if event["payload"].get("_injected") is not True]
    visible = format_native_items_for_display(
        [event["payload"] for event in displayable], include_item_index=True,
    )
    anchors = {event["event_id"]: event for event in native}
    last_visible = {}
    visible_seqs: list[int] = []
    visible_user_by_event_id: dict[str, str] = {}
    submissions: Counter[str] = Counter()
    for index, message in enumerate(visible):
        event = displayable[message.pop("item_index")]
        message.update(eventId=event["event_id"], timestamp=event["timestamp"])
        visible_seqs.append(event["seq"])
        if message.get("role") == "user" and isinstance(message.get("content"), str):
            visible_user_by_event_id[event["event_id"]] = message["content"]
            if isinstance(submission_id := event.get("submission_id"), str) and submission_id:
                message["submissionId"] = submission_id
                submissions[submission_id] += 1
        if turn_id := event.get("turn_id"):
            last_visible[turn_id] = index

    session_id = header["session_id"]
    cards = {}
    results = []
    transcript_request_ids: set[str] = set()
    compaction_starts: dict[str, dict] = {}
    for event in events:
        event_type = event["type"]
        if event_type == "ui.transcript_item":
            request_id = event.get("request_id")
            if isinstance(request_id, str) and request_id:
                transcript_request_ids.add(request_id)
        elif event_type == "context.compaction.started":
            compaction_id = event["payload"].get("compaction_id")
            if isinstance(compaction_id, str) and compaction_id:
                compaction_starts[compaction_id] = event["payload"]
        elif event_type == "goal.verification.finished":
            payload = event["payload"]
            result = {
                "id": event["event_id"], "timestamp": event["timestamp"],
                "sessionId": session_id, "goalId": payload.get("goal_id"),
                "objective": payload.get("objective"), "outcome": payload.get("outcome"),
                "achieved": payload.get("outcome") == "achieved", "continuing": payload.get("continuing"),
                "turns": payload.get("check_index"), "elapsedSeconds": payload.get("elapsed_seconds"),
                "tokensUsed": payload.get("tokens_used"), "reason": payload.get("reason"),
                "nextAction": payload.get("next_action"),
                "afterEventId": payload.get("after_event_id"),
            }
            results.append(result)
            turn_id = event.get("turn_id")
            anchor = anchors.get(result["afterEventId"])
            if anchor is not None and turn_id in last_visible and anchor.get("turn_id") == turn_id:
                cards.setdefault(last_visible[turn_id], []).append({
                    "role": "system", "content": "", "subtype": "goal_result", "goalResult": result,
                })

    # Detect committed compactions that already have an explicit compaction_notice
    # before the next conversation message or compaction so we do not render duplicates.
    compaction_has_notice: set[str] = set()
    for index, event in enumerate(events):
        if event["type"] != "context.compaction.finished" or event["payload"].get("status") != "committed":
            continue
        for following in events[index + 1:]:
            next_type = following["type"]
            if next_type == "ui.transcript_item" and following["payload"].get("kind") == "compaction_notice":
                compaction_has_notice.add(event["event_id"])
                break
            if next_type in ("message", "context.compaction.started", "context.compaction.finished"):
                break

    duplicate_echo_ids = _duplicate_command_echo_ids(events, visible_user_by_event_id) | _legacy_effort_echo_ids(events)

    extras: list[tuple[int, dict]] = []
    for event in events:
        if event["type"] in ("message", "goal.verification.finished"):
            continue
        if event["type"] == "ui.command_echo" and submissions[event.get("request_id")] == 1:
            continue
        if event["event_id"] in duplicate_echo_ids:
            continue
        projected = _project_display_event(
            event,
            transcript_request_ids=transcript_request_ids,
            compaction_starts=compaction_starts,
            has_compaction_notice_after=event["event_id"] in compaction_has_notice,
        )
        if projected is not None:
            extras.append((event["seq"], projected))

    slots: list[tuple[int, list[dict]]] = [
        (visible_seqs[index], [message, *cards.get(index, ())])
        for index, message in enumerate(visible)
    ]

    messages: list[dict] = []
    slot_idx = 0
    extra_idx = 0
    while slot_idx < len(slots) and extra_idx < len(extras):
        if slots[slot_idx][0] <= extras[extra_idx][0]:
            messages.extend(slots[slot_idx][1])
            slot_idx += 1
        else:
            messages.append(extras[extra_idx][1])
            extra_idx += 1
    while slot_idx < len(slots):
        messages.extend(slots[slot_idx][1])
        slot_idx += 1
    while extra_idx < len(extras):
        messages.append(extras[extra_idx][1])
        extra_idx += 1

    return {
        "sessionId": session_id, "snapshotId": header["snapshot_id"],
        "messages": messages, "goalResults": results,
    }
