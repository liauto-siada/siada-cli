"""Per-session JSON persistence for Goal state.

Stores exactly one Goal per session at <session_dir>/goal.json, sibling to
api_history.json / api_messages.json / metadata.json (see FileSession).

The live file shares the session lock and transaction recovery.

goal.json only ever holds the CURRENT goal — a goal can be overwritten by a
new /goal <objective> at any time, regardless of its status (active,
blocked, or complete), and every overwrite/clear resets the slate for a
fresh goal. Completed goals remain until the next user conversation or an
explicit clear/replacement. SlashCommands.cmd_goal and
turn_hooks.maybe_reset_goal_on_new_turn archive the outgoing goal to
<session_dir>/goal_history.jsonl (append-only, one JSON object per line)
via append_goal_history() BEFORE overwriting/clearing goal.json, so the
full lifecycle of every goal that ever existed in this session is still
recoverable even though only the latest one is "live".
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import List, Optional
from uuid import NAMESPACE_URL, uuid4, uuid5

from siada.foundation.logging import logger
from siada.services import session_jsonl
from siada.services.goal.models import Goal, _now_iso
from siada.services.session_storage import recover_transaction, session_storage_lock, write_json

GOAL_FILE_NAME = "goal.json"
GOAL_HISTORY_FILE_NAME = "goal_history.jsonl"


def _goal_file_path(session_dir: Path) -> Path:
    return Path(session_dir) / GOAL_FILE_NAME


def _goal_history_file_path(session_dir: Path) -> Path:
    return Path(session_dir) / GOAL_HISTORY_FILE_NAME



def save_goal(session_dir: Path, goal: Goal) -> bool:
    """Atomically write ``goal`` to ``<session_dir>/goal.json``.

    Returns True on success, False on failure (best-effort — callers should
    not crash the turn loop if a goal write fails).
    """
    goal_file = _goal_file_path(session_dir)
    try:
        goal_file.parent.mkdir(parents=True, exist_ok=True)
        with session_storage_lock(goal_file.parent):
            recover_transaction(goal_file.parent)
            write_json(goal_file, goal.model_dump(mode="json"))
        return True
    except Exception as e:
        logger.error(f"[goal_storage] Failed to save goal to {goal_file}: {e}")
        return False


def load_goal(session_dir: Path) -> Optional[Goal]:
    """Read the persisted Goal from ``<session_dir>/goal.json``.

    Returns None if the file does not exist, is unreadable, or fails
    validation (e.g. corrupted / from an incompatible schema version).
    """
    goal_file = _goal_file_path(session_dir)
    if not goal_file.parent.is_dir():
        return None
    try:
        with session_storage_lock(goal_file.parent):
            recover_transaction(goal_file.parent)
            if not goal_file.exists():
                return None
            return Goal.model_validate_json(goal_file.read_bytes())
    except Exception as e:
        logger.warning(f"[goal_storage] Failed to load goal from {goal_file}: {e}")
        return None


def clear_goal(session_dir: Path) -> None:
    """Remove the persisted goal file, if present. Best-effort."""
    goal_file = _goal_file_path(session_dir)
    try:
        if goal_file.parent.is_dir():
            with session_storage_lock(goal_file.parent):
                recover_transaction(goal_file.parent)
                goal_file.unlink(missing_ok=True)
    except Exception as e:
        logger.warning(f"[goal_storage] Failed to clear goal file {goal_file}: {e}")


def append_goal_history(session_dir: Path, goal: Goal) -> None:
    """Append ``goal``'s final state to ``<session_dir>/goal_history.jsonl``.

    Call this BEFORE overwriting or clearing ``goal.json`` (see cmd_goal
    and turn_hooks.maybe_reset_goal_on_new_turn)
    so the goal being replaced isn't lost — goal.json only ever holds the
    current goal. This append-only log keeps every objective and its final
    state recoverable.

    Best-effort: a history-write failure must not block the goal
    replace/clear it's recording.
    """
    history_file = _goal_history_file_path(session_dir)
    try:
        history_file.parent.mkdir(parents=True, exist_ok=True)
        record = goal.model_dump()
        record["archived_at"] = _now_iso()
        with session_storage_lock(history_file.parent):
            recover_transaction(history_file.parent)
            with open(history_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as e:
        logger.warning(
            f"[goal_storage] Failed to append goal history to {history_file}: {e}"
        )


def load_goal_history(session_dir: Path) -> List[dict]:
    """Read every archived goal from ``<session_dir>/goal_history.jsonl``,
    oldest first. Returns an empty list if the file is missing or unreadable;
    malformed individual lines are skipped rather than failing the whole read.
    """
    history_file = _goal_history_file_path(session_dir)
    if not history_file.exists():
        return []
    records: List[dict] = []
    try:
        with open(history_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except Exception:
                    logger.warning(
                        f"[goal_storage] Skipping malformed goal_history line in {history_file}"
                    )
    except Exception as e:
        logger.warning(
            f"[goal_storage] Failed to load goal history from {history_file}: {e}"
        )
    return records


def legacy_verification_events(session_dir: Path, *, after_seq: int) -> list[dict]:
    """Project old verdict records without assuming message or turn anchors."""
    goals = load_goal_history(session_dir)
    current = load_goal(session_dir)
    if current is not None:
        goals.append(current.model_dump())
    events = []
    seen = set()
    for record in goals:
        try:
            goal = Goal.model_validate(record)
        except ValueError:
            continue
        for result in goal.verification_results:
            result_id = result.get("id")
            if isinstance(result_id, str) and result_id:
                identity = (goal.id, result_id)
                if identity in seen:
                    continue
                seen.add(identity)
                event_id = uuid5(NAMESPACE_URL, json.dumps(identity)).hex
            else:
                event_id = uuid4().hex
            events.append({
                "type": "goal.verification.finished", "event_id": event_id,
                "seq": after_seq + len(events) + 1,
                "timestamp": session_jsonl.legacy_timestamp(result.get("timestamp")),
                "source": "legacy", "turn_id": None,
                "payload": session_jsonl.goal_result_payload(goal.id, goal.objective, result, None),
            })
    return events

