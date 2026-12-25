"""Core types and strict schemas for skydive-agent."""
from __future__ import annotations

import base64
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


def format_ts(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time())
    return dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


@dataclass(frozen=True)
class ScreenFrame:
    """One captured desktop screenshot with exact timestamp and optional persisted path."""

    jpeg_bytes: bytes
    width: int
    height: int
    seq: int = 0
    ts: float = field(default_factory=time.time)
    mime_type: str = "image/jpeg"
    saved_path: str | None = None

    @property
    def ts_str(self) -> str:
        return format_ts(self.ts)

    def data_url(self) -> str:
        b64 = base64.b64encode(self.jpeg_bytes).decode("ascii")
        return f"data:{self.mime_type};base64,{b64}"

    def estimate_image_tokens(self, default_tokens: int = 900) -> int:
        if self.width > 0 and self.height > 0:
            return max(512, min(1600, (self.width * self.height) // 600))
        return default_tokens


@dataclass(frozen=True)
class ActionCommand:
    verb: str
    args: dict[str, Any]
    raw: str
    emitted_at: float = field(default_factory=time.time)


@dataclass(frozen=True)
class ActionResult:
    command: ActionCommand
    ok: bool = True
    error: str | None = None
    elapsed_ms: float = 0.0
    simulated: bool = False
    finished_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw": self.command.raw,
            "verb": self.command.verb,
            "args": self.command.args,
            "ok": self.ok,
            "error": self.error,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "simulated": self.simulated,
            "ts": format_ts(self.finished_at),
        }


class ReflectionDecision(BaseModel):
    """Strict 3-key JSON output produced by the post-action low-thinking reflection call."""

    task_completed: bool = Field(description="True if the user's goal is completely done.")
    should_continue: bool = Field(description="True if another fast-action step is needed.")
    next_action_plan: str = Field(
        default="",
        description="Concrete next-step plan (including any user-facing `say` reply) when should_continue is true; empty when complete.",
    )


@dataclass(frozen=True)
class EngineEvent:
    type: Literal[
        "vad.speech_start",
        "vad.speech_end",
        "asr.partial",
        "asr.final",
        "frame.captured",
        "input.accepted",
        "task.started",
        "action.emit",
        "action.result",
        "assistant.reply",
        "reflection.json",
        "history.recalled",
        "bash.result",
        "context.stats",
        "context.prefilled",
        "task.completed",
        "task.stopped",
        "error",
    ]
    data: dict[str, Any]
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type, "ts": format_ts(self.ts), "data": self.data}
