"""Per-utterance monotonic timing for the desktop voice pipeline."""
from __future__ import annotations

import json
import math
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Iterator


@dataclass
class VoiceTrace:
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    start: float = field(default_factory=time.monotonic)
    end: float | None = None
    first_partial: bool = False


# Child tasks inherit the utterance at creation, even if the next utterance
# starts before the previous model stream or command acknowledgement finishes.
current: ContextVar[VoiceTrace | None] = ContextVar("voice_trace", default=None)
early: ContextVar[bool] = ContextVar("voice_early", default=False)


@contextmanager
def bind(trace: VoiceTrace | None, *, partial: bool = False) -> Iterator[None]:
    token = current.set(trace)
    phase = early.set(partial)
    try:
        yield
    finally:
        early.reset(phase)
        current.reset(token)


def elapsed(start: float) -> float:
    return (time.monotonic() - start) * 1000


def mark(stage: str, **metrics: object) -> None:
    """Emit only internal stage names, known categories and numeric measurements."""
    trace = current.get()
    if trace is None:
        return
    now = time.monotonic()
    row: dict[str, object] = {
        "trace_id": trace.trace_id, "stage": stage, "early": early.get(),
        "unix_ms": time.time_ns() // 1_000_000,
        "offset_ms": round((now - trace.start) * 1000, 2),
    }
    if trace.end is not None:
        row["after_end_ms"] = round((now - trace.end) * 1000, 2)
    for key, value in metrics.items():
        if key == "reason" and value in (
            "stopped", "epoch_changed", "goal_changed", "inflight", "unknown_result",
            "action_changed", "target_changed", "missing_frame", "screen_dependent",
            "basis_match", "independent_action", "parse_empty", "stream_disconnected",
            "timeout", "size_limit", "overflow", "match", "first", "uncertain", "reject",
        ):
            row[key] = value
        elif key == "state" and value in ("off", "empty", "provisional", "active", "unavailable"):
            row[key] = value
        elif key == "verb" and value in (
            "open_app", "open_url", "click", "double_click", "right_click", "type", "press",
            "hotkey", "move", "drag", "scroll", "noop", "done", "say", "escalate",
            "clear", "pen", "marker", "caption", "label",
        ):
            row[key] = value
        elif key == "session_source" and value in ("warm", "wait", "fresh"):
            row[key] = value
        elif key == "engine" and value in ("siada", "local", "http", "ws", "mock"):
            row[key] = value
        elif isinstance(value, (int, bool)):
            row[key] = value
        elif isinstance(value, float) and math.isfinite(value):
            row[key] = round(value, 2)
    try:
        print("[VOICE_TIMING] " + json.dumps(row, separators=(",", ":")), flush=True)
    except OSError:
        # A closed log sink must not interrupt a voice command.
        pass