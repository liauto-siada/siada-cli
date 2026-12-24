"""Persistent display identities, separate from task text and turn numbers."""

import asyncio
import copy
import json
import re
from pathlib import Path

from siada.services.session_storage import write_json


def short_agent_name(value: object, fallback: str = "Agent") -> str:
    """Bound explicit names; legacy instructions are handled by the caller."""
    if not isinstance(value, str):
        return fallback
    text = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", value).split())
    # The runtime owns hierarchy numbers. A model-supplied "1 Alpha" is a name
    # with a duplicated prefix, not a second identity or a new task number.
    text = re.sub(r"^(?:(?:#\s*)?\(?\d+(?:\.\d+)*\)?[.)、:-]?\s+)+", "", text)
    if re.fullmatch(r"(?:#\s*)?\(?\d+(?:\.\d+)*\)?", text):
        return fallback
    return text[:24].strip() or fallback


def legacy_agent_name(value: object) -> str:
    """Recover a role label without displaying an old instruction as a name."""
    if not isinstance(value, str):
        return "Agent"
    if len(value.strip()) <= 24:
        return short_agent_name(value)
    roles = (
        ("Backend", r"后端|\bbackend\b"),
        ("Context", r"上下文|\bcontext\b"),
        ("UI", r"前端|界面|\bui\b|\bfrontend\b"),
        ("Tests", r"测试|\btests?\b"),
        ("Review", r"审核|审查|\breview\b"),
        ("Research", r"调研|\bresearch\b"),
        ("Runtime", r"生命周期|\bruntime\b"),
    )
    for name, pattern in roles:
        if re.search(pattern, value, re.IGNORECASE):
            return name
    return "Agent"


class AgentIdentityStore:
    """Keep reservations after close, and atomically commit before publishing."""

    def __init__(self, root_id: str, directory: Path | None = None):
        self.root_id = root_id
        self.path = directory / ".navigation.json" if directory is not None else None
        self.items: dict[str, dict] = {}
        self.generation = 0
        self.committed = 0
        self._lock = asyncio.Lock()
        if self.path is not None and self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("version") != 1 or data.get("rootId") != root_id:
                raise ValueError("Agent navigation storage owner mismatch")
            self.items = data["items"]
            used = set()
            for identity, item in self.items.items():
                ordinal = item.get("ordinal")
                key = (item.get("parentId"), ordinal)
                if (
                    not isinstance(identity, str)
                    or not isinstance(item.get("parentId"), str)
                    or type(ordinal) is not int or ordinal < 1
                    or key in used
                    or not isinstance(item.get("displayName"), str)
                ):
                    raise ValueError("Invalid stored agent display identity")
                used.add(key)
                name = short_agent_name(item["displayName"])
                if name != item["displayName"]:
                    item["displayName"] = name
                    self.generation += 1
            for identity in self.items:
                self.number(identity)

    def assign(self, identity: str, parent: str, meta: dict) -> dict:
        if identity in self.items:
            item = self.items[identity]
            if item["parentId"] != parent:
                raise ValueError("Stored display identity has a different parent")
        else:
            ordinal = max(
                (item["ordinal"] for item in self.items.values() if item["parentId"] == parent),
                default=0,
            ) + 1
            legacy = meta.get("title", "")
            definition = meta.get("definition")
            name = meta.get("displayName") or (
                definition.get("name") if isinstance(definition, dict) else None
            ) or legacy_agent_name(legacy)
            item = {"parentId": parent, "ordinal": ordinal, "displayName": short_agent_name(name)}
            self.items[identity] = item
            self.generation += 1
        meta.setdefault("taskTitle", meta.get("title", ""))
        meta.update({"displayName": item["displayName"], "ordinal": item["ordinal"]})
        return item

    def number(self, identity: str) -> str:
        parts = []
        seen = set()
        while identity != self.root_id:
            if identity in seen or identity not in self.items:
                raise ValueError("Invalid stored display identity parent tree")
            seen.add(identity)
            item = self.items[identity]
            parts.append(str(item["ordinal"]))
            identity = item["parentId"]
        return ".".join(reversed(parts))

    async def save(self) -> None:
        if self.path is None or self.generation == self.committed:
            return
        async with self._lock:
            if self.generation == self.committed:
                return
            generation = self.generation
            payload = {
                "version": 1, "rootId": self.root_id,
                "items": copy.deepcopy(self.items),
            }
            task = asyncio.create_task(asyncio.to_thread(write_json, self.path, payload))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise
            self.committed = generation