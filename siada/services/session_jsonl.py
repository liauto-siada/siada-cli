"""Encode session history and effective-context snapshots as UTF-8 JSON Lines."""

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from siada.services.session_storage import SessionStorageError, atomic_write

HISTORY_JSONL = "api_history.jsonl"
CONTEXT_JSONL = "api_message.jsonl"
_COLLECTIONS = ("items", "routed_items", "message_receipts")


@dataclass
class _HistoryTurn:
    store: object
    turn_id: str
    request_id: str | None
    active: bool = True


_history_turn: ContextVar[_HistoryTurn | None] = ContextVar("history_turn", default=None)
input_submission: ContextVar[tuple[object, str] | None] = ContextVar("input_submission", default=None)
_active_turns_lock = threading.Lock()
_active_turns: dict[int, list[str]] = {}


@contextmanager
def history_turn(store: object, turn_id: str, *, request_id: str | None = None) -> Iterator[None]:
    """Associate writes with this execution, including SDK tasks and worker threads."""
    scope = _HistoryTurn(store, turn_id, request_id)
    token = _history_turn.set(scope)
    store_key = id(store)
    with _active_turns_lock:
        _active_turns.setdefault(store_key, []).append(turn_id)
    try:
        yield
    finally:
        scope.active = False
        _history_turn.reset(token)
        with _active_turns_lock:
            stack = _active_turns.get(store_key)
            if stack:
                try:
                    stack.pop()
                except IndexError:
                    pass
                if not stack:
                    _active_turns.pop(store_key, None)


def active_turn_id(store: object) -> str | None:
    """Return the active turn_id for a store across threads (e.g. stdin monitor thread)."""
    with _active_turns_lock:
        stack = _active_turns.get(id(store))
        return stack[-1] if stack else None


def current_turn_id(store: object) -> str | None:
    scope = _history_turn.get()
    if scope is not None and scope.active and scope.store is store:
        return scope.turn_id
    return None


def current_request_id(store: object) -> str | None:
    scope = _history_turn.get()
    if scope is not None and scope.active and scope.store is store:
        return scope.request_id
    return None


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def legacy_timestamp(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (ValueError, OverflowError):
        return None


def goal_result_payload(goal_id: str, objective: str, result: dict, after_event_id: str | None) -> dict:
    payload = {
        "goal_id": goal_id, "check_index": result.get("turns"),
        "after_event_id": after_event_id, "objective": result.get("objective", objective),
        "outcome": result.get("outcome"), "continuing": result.get("continuing"),
    }
    for key, field in (
        ("reason", "reason"), ("nextAction", "next_action"),
        ("elapsedSeconds", "elapsed_seconds"), ("tokensUsed", "tokens_used"),
    ):
        if key in result:
            payload[field] = result[key]
    return payload


def _parse_timestamp(value: str) -> None:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("expected a UTC timestamp")
    parsed = datetime.fromisoformat(value)
    if parsed.isoformat(timespec="milliseconds").replace("+00:00", "Z") != value:
        raise ValueError("expected a millisecond UTC timestamp")


def _header(view: str, session_id: str) -> dict:
    return {
        "type": "header",
        "view": view,
        "jsonl_format_version": 1,
        "session_id": session_id,
        "snapshot_id": uuid4().hex,
        "written_at": timestamp(),
    }


def _read_row(data: bytes) -> dict:
    if not data.endswith(b"\n") or b"\r" in data or data.startswith(b"\xef\xbb\xbf"):
        raise ValueError("expected UTF-8 JSONL with LF line endings")
    row = json.loads(data.decode("utf-8"))
    if not isinstance(row, dict):
        raise ValueError("expected a JSON object")
    return row


def _read_header(stream: BinaryIO, view: str, session_id: str) -> dict:
    header = _read_row(stream.readline())
    if (
        header.get("type") != "header"
        or header.get("view") != view
        or type(header.get("jsonl_format_version")) is not int
        or header["jsonl_format_version"] != 1
        or header.get("session_id") != session_id
        or not isinstance(header.get("snapshot_id"), str)
        or not header["snapshot_id"]
    ):
        raise ValueError("invalid JSONL header or session identity")
    _parse_timestamp(header["written_at"])
    return header


def _read_rows(path: Path, view: str, session_id: str) -> tuple[dict, list[dict]]:
    with path.open("rb") as stream:
        return _read_header(stream, view, session_id), [_read_row(line) for line in stream]


def history_has_context(path: Path, session_id: str) -> bool:
    return read_history_header(path, session_id)["has_context_snapshot"]


def read_history_header(path: Path, session_id: str) -> dict:
    try:
        with path.open("rb") as stream:
            header = _read_header(stream, "history", session_id)
        if type(header["has_context_snapshot"]) is not bool:
            raise ValueError("invalid history context flag")
        return header
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SessionStorageError("Invalid JSONL session history header") from error


def _write_rows(path: Path, header: dict, rows: list[dict]) -> None:
    data = "".join(
        json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
        for row in (header, *rows)
    )
    atomic_write(path, data.encode("utf-8"))


def history_items(rows: list[dict]) -> list[dict]:
    messages = sorted(
        (row for row in rows if row["type"] == "message"),
        key=lambda row: row["item_index"],
    )
    if any(row["item_index"] != index for index, row in enumerate(messages)):
        raise ValueError("invalid history message positions")
    return [row["payload"] for row in messages]


def read_history(path: Path, session_id: str) -> tuple[dict, list[dict]]:
    try:
        header, rows = _read_rows(path, "history", session_id)
        if (
            type(header.get("record_count")) is not int
            or header["record_count"] != len(rows)
            or type(header.get("last_seq")) is not int
            or header["last_seq"] < 0
            or type(header.get("has_context_snapshot")) is not bool
        ):
            raise ValueError("invalid history counts")
        validate_history_rows(rows, header["last_seq"])
        return header, rows
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SessionStorageError("Invalid JSONL session history") from error


def validate_history_rows(rows: list[dict], max_seq: int) -> None:
    event_ids = set()
    last_seq = 0
    if not isinstance(rows, list):
        raise ValueError("expected a list of history events")
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("type"), str)
            or row["type"] in ("", "header")
            or not isinstance(row.get("event_id"), str)
            or not row["event_id"]
            or row["event_id"] in event_ids
            or type(row.get("seq")) is not int
            or not last_seq < row["seq"] <= max_seq
            or row.get("source") not in ("legacy", "backend", "frontend")
            or not isinstance(row.get("payload"), dict)
            or "timestamp" not in row
        ):
            raise ValueError("invalid history event")
        if row["timestamp"] is not None:
            _parse_timestamp(row["timestamp"])
        if row["type"] == "message" and type(row.get("item_index")) is not int:
            raise ValueError("invalid history message position")
        event_ids.add(row["event_id"])
        last_seq = row["seq"]
    history_items(rows)


def write_history(
    path: Path, session_id: str, rows: list[dict], *,
    last_seq: int, has_context_snapshot: bool,
) -> str:
    header = _header("history", session_id)
    header.update(
        record_count=len(rows), last_seq=last_seq, has_context_snapshot=has_context_snapshot,
    )
    _write_rows(path, header, rows)
    return header["snapshot_id"]


def message_event(item: dict, *, seq: int, index: int, source: str, observed_at: str | None) -> dict:
    return {
        "type": "message", "event_id": uuid4().hex, "seq": seq, "item_index": index,
        "timestamp": observed_at, "source": source, "payload": item,
    }


def read_context(path: Path, session_id: str) -> dict:
    try:
        header, rows = _read_rows(path, "context", session_id)
        metadata = header["metadata"]
        counts = header["counts"]
        if (
            not isinstance(metadata, dict)
            or metadata.keys() & {"session_id", *_COLLECTIONS}
            or not isinstance(counts, dict)
            or counts.keys() != set(_COLLECTIONS)
        ):
            raise ValueError("invalid context metadata")
        data = {**metadata, "session_id": session_id}
        offset = 0
        for collection in _COLLECTIONS:
            count = counts[collection]
            if collection == "message_receipts" and count is None:
                continue
            if type(count) is not int or not 0 <= count <= len(rows) - offset:
                raise ValueError("invalid context count")
            values = [] if collection != "message_receipts" else {}
            for row in rows[offset:offset + count]:
                payload = row.get("payload")
                if not isinstance(payload, dict):
                    raise ValueError("invalid context payload")
                if collection == "message_receipts":
                    identity = payload.get("message_id")
                    if (
                        row.get("type") != "receipt"
                        or not isinstance(identity, str)
                        or identity in values
                        or not isinstance(payload.get("digest"), str)
                    ):
                        raise ValueError("invalid context receipt")
                    values[identity] = payload["digest"]
                else:
                    if row.get("type") != "message" or row.get("collection") != collection:
                        raise ValueError("invalid context message collection")
                    values.append(payload)
            data[collection] = values
            offset += count
        if offset != len(rows):
            raise ValueError("unexpected context rows")
        return data
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SessionStorageError("Invalid JSONL effective context") from error


def write_context(path: Path, session_id: str, data: dict) -> None:
    header = _header("context", session_id)
    header["metadata"] = {key: value for key, value in data.items() if key not in {"session_id", *_COLLECTIONS}}
    header["counts"] = {
        key: len(data[key]) if key in data else None for key in _COLLECTIONS
    }
    rows = [
        {"type": "message", "collection": collection, "payload": item}
        for collection in ("items", "routed_items") for item in data[collection]
    ]
    rows.extend(
        {"type": "receipt", "payload": {"message_id": identity, "digest": digest}}
        for identity, digest in data.get("message_receipts", {}).items()
    )
    _write_rows(path, header, rows)
