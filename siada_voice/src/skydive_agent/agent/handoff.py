"""Validation and bounded reading of the action stream following INTERRUPT."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
import re
from urllib.parse import urlsplit

from ..actions.parser import LineActionParser, _INSTANT_APPS, _INSTANT_SITES, _OPEN_VERB_RE, parse_action_line
from ..types import ActionCommand


class DispatchChanged(Exception):
    """The executor has not sent the command and its basis changed while waiting."""


@dataclass(frozen=True)
class Basis:
    epoch: int
    revision: int
    action_id: int
    target: tuple[str, str | None, int | str | None]
    jpeg: bytes | None
    busy: bool
    unknown: bool
    stopped: bool

    def check_send(self, now: Basis, independent: bool) -> None:
        if now.stopped or now.epoch != self.epoch:
            raise asyncio.CancelledError
        if now.revision != self.revision:
            raise DispatchChanged("goal_changed")
        if now.action_id != self.action_id:
            raise DispatchChanged("action_changed")
        if now.target != self.target:
            raise DispatchChanged("target_changed")
        if not now.jpeg:
            raise DispatchChanged("missing_frame")
        if not independent and now.jpeg != self.jpeg:
            raise DispatchChanged("screen_dependent")


def is_replay(cmd: ActionCommand, blocked: set[str]) -> bool:
    if cmd.raw in blocked:
        return True
    if cmd.verb not in ("open_url", "open_app") or not blocked:
        return False

    def target(command: ActionCommand) -> str:
        value = command.args["text"]
        if command.verb == "open_app":
            return value.casefold()
        try:
            url = urlsplit(value)
        except ValueError:
            return value
        return url._replace(netloc=url.netloc.lower(), path=url.path or "/").geturl()

    return any(previous and previous.verb == cmd.verb and target(previous) == target(cmd)
               for previous in map(parse_action_line, blocked))


def independent_open(goal: str, cmd: ActionCommand) -> bool:
    text = re.sub(r"^(?:please\s+|请?(?:帮我)?\s*)", "", goal.strip(), count=1, flags=re.I)
    verb = _OPEN_VERB_RE.match(text)
    if not verb:
        return False
    name = text[verb.end():].lstrip().rstrip(" 。！!.")
    value = cmd.args.get("text", "")
    if cmd.verb == "open_app":
        return any((pattern.fullmatch(name) or name.casefold() == app.casefold())
                   and value.casefold() == app.casefold() for pattern, app in _INSTANT_APPS)
    if cmd.verb != "open_url" or not value.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in value):
        return False
    # All mapped sites are HTTPS roots. Reject credentials, ports and empty delimiters too.
    try:
        url = urlsplit(value)
    except ValueError:
        return False
    return (url.scheme == "https" and url.path in ("", "/") and "?" not in value and "#" not in value
            and any(pattern.fullmatch(name) and url.netloc.lower() == urlsplit(site).netloc
                    for pattern, site in _INSTANT_SITES))


@dataclass(frozen=True)
class Handoff:
    stream: AsyncGenerator[str, None]
    tail: str
    basis: Basis
    revision: int
    goal: str

    def validate(self, now: Basis, cmd: ActionCommand | None = None, dispatched: int = 0) -> str:
        old = self.basis
        if now.stopped:
            return "stopped"
        if now.epoch != old.epoch + 1:
            return "epoch_changed"
        if self.revision != old.revision + 1 or now.revision != self.revision:
            return "goal_changed"
        if old.busy or now.busy:
            return "inflight"
        if old.unknown or now.unknown:
            return "unknown_result"
        if now.action_id != old.action_id + dispatched:
            return "action_changed"
        if now.target != old.target:
            return "target_changed"
        if not old.jpeg or not now.jpeg:
            return "missing_frame"
        if old.jpeg == now.jpeg:
            return "basis_match"
        if not dispatched and cmd and independent_open(self.goal, cmd):
            return "independent_action"
        return "screen_dependent"

    async def read(self, timeout: float, probe: bool, enqueue: Callable[[ActionCommand], bool],
                   check: Callable[[], None]) -> tuple[str, ActionCommand | None]:
        """Only matching streams may enqueue directly. Probes return at most one candidate."""
        parser = LineActionParser()
        remaining = 65536
        chunk = self.tail
        emitted = False
        try:
            async with asyncio.timeout(timeout):
                while True:
                    check()
                    if chunk is None:
                        commands = parser.flush()
                    else:
                        if probe:
                            remaining -= len(chunk.encode())
                            if remaining < 0:
                                return "size_limit", None
                        commands = parser.feed(chunk)
                    if probe and (parser.invalid_lines or parser.invalid_blocks or parser.incomplete_blocks):
                        return "parse_empty", None
                    for command in commands:
                        if probe:
                            return "independent_action", command
                        if not enqueue(command):
                            return "stale", None
                        emitted = True
                    if chunk is None:
                        return ("basis_match" if emitted else "parse_empty"), None
                    try:
                        chunk = await anext(self.stream, None)
                    except TimeoutError:
                        return "timeout", None
                    except Exception:
                        return "stream_disconnected", None
        except TimeoutError:
            return "timeout", None