"""Owned file paths, durable JSONL and immutable recording snapshots."""

import json
import os
import re
import uuid
from collections.abc import Callable
from pathlib import Path

from siada.services.proactive.models import IMPORT_TEXT_LIMIT, ProactiveError, check_time, encode, now, source_id

RECORDING_IMAGE_ROUTE = "/api/recording-images/"
RECORDING_IMAGE_TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
_IMAGE_REFERENCE = re.compile(r"[0-9a-f-]{36}/(?:[1-9]|[12][0-9]|3[0-2])\.(png|jpg|webp)")


def sync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def durable_write(path: Path, content: bytes) -> None:
    with path.open("xb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    sync_directory(path.parent)


class ProactiveFiles:
    """Manage owned file paths and recording data under the storage lock."""

    def __init__(self, root: Path, *, check_write: Callable[[], None] | None = None) -> None:
        self.root = root
        self._check_write = check_write

    def directory(self, relative: str, *, create: bool = True) -> Path:
        path = self.root / relative
        if path != path.resolve() or not path.resolve().is_relative_to(self.root):
            raise ProactiveError("invalid_file_path", "File directory escapes the data space.")
        if create:
            if self._check_write is not None:
                self._check_write()
            path.mkdir(parents=True, exist_ok=True)
        return path

    def checked(self, path: str | Path, *, relative: Path | None = None, exists: bool = True) -> Path:
        path = Path(path)
        if not path.is_absolute() or path != path.resolve():
            raise ProactiveError("invalid_file_path", "File references must be normalized absolute paths.")
        owner = self.root / relative if relative is not None else self.root
        if not path.is_relative_to(owner) or not path.resolve().is_relative_to(owner):
            raise ProactiveError("invalid_file_path", "File does not belong to the requested object.")
        if exists and not path.is_file():
            raise ProactiveError("missing_file", "The referenced business file is missing.", 404)
        return path

    def session_path(self, session_id: str, *, create: bool = True) -> Path:
        try:
            if str(uuid.UUID(session_id)) != session_id:
                raise ValueError()
        except (ValueError, AttributeError) as exc:
            raise ProactiveError("invalid_session_id", "Recording sessions use canonical UUIDs.") from exc
        return self.directory(f"recording_sessions/{session_id}", create=create) / "session.jsonl"

    def save_recording_image(self, reference: str, content: bytes) -> None:
        path, _ = self.recording_image_path(reference, exists=False)
        self.directory(str(path.parent.relative_to(self.root)))
        durable_write(path, content)

    def recording_image_path(self, reference: str, *, exists: bool = True) -> tuple[Path, str]:
        match = _IMAGE_REFERENCE.fullmatch(reference)
        if not match:
            raise ProactiveError("invalid_image", "无效的记录图片。", 404)
        relative = Path("recording_sessions")
        return self.checked(self.root / relative / reference, relative=relative, exists=exists), RECORDING_IMAGE_TYPES[match[1]]

    def read_session(self, path: str | Path) -> list[dict]:
        path = self.checked(path, relative=Path("recording_sessions"))
        messages = []
        try:
            lines = path.read_bytes().splitlines(keepends=True)
            for line in lines:
                if not line.endswith(b"\n"):
                    # A final line without its commit delimiter is not durable.
                    break
                message = json.loads(line)
                if set(message) - {"images"} != {"sequence", "role", "content", "created_at"}:
                    raise ValueError("Unexpected recording message fields")
                if type(message["sequence"]) is not int or message["sequence"] != len(messages) + 1:
                    raise ValueError("Invalid recording message sequence")
                if message["role"] not in {"user", "assistant"}:
                    raise ValueError("Invalid recording role")
                content = message["content"]
                images = message.get("images", [])
                if not isinstance(images, list) or (images and message["role"] != "user") or any(
                    not isinstance(image, str) or not image.startswith(RECORDING_IMAGE_ROUTE)
                    or not _IMAGE_REFERENCE.fullmatch(image.removeprefix(RECORDING_IMAGE_ROUTE))
                    for image in images
                ):
                    raise ValueError("Invalid recording image references")
                if not isinstance(content, str) or (not content and not images) or len(content) > IMPORT_TEXT_LIMIT:
                    # The storage read boundary converts legacy assistant objects to prose.
                    if message["role"] != "assistant" or not isinstance(content, dict):
                        raise ValueError("Invalid recording content")
                check_time(message["created_at"])
                if message["created_at"] is None:
                    raise ValueError("Recording messages require timestamps")
                messages.append(message)
            return messages
        except (ValueError, UnicodeError, TypeError) as exc:
            raise ProactiveError("corrupt_recording", "The recording file is corrupt; its contents were preserved.", 409) from exc

    def append(self, session_id: str, role: str, content: str, expected_sequence: int,
               *, images: list[str] | None = None) -> dict:
        if role not in {"user", "assistant"} or not isinstance(content, str) or len(content) > IMPORT_TEXT_LIMIT or (
            not content and not (role == "user" and images)
        ):
            raise ProactiveError("invalid_message", "Recording messages must be text.")
        path = self.session_path(session_id)
        messages = self.read_session(path) if path.exists() else []
        if type(expected_sequence) is not int or expected_sequence < 1:
            raise ProactiveError("input_conflict", "Invalid recording input sequence.", 409)
        if expected_sequence <= len(messages):
            previous = messages[expected_sequence - 1]
            if previous["role"] == role and previous["content"] == content and previous.get("images") == images:
                return previous
            raise ProactiveError("input_conflict", "This recording sequence already contains different input.", 409)
        if expected_sequence != len(messages) + 1:
            raise ProactiveError("input_conflict", "Recording input sequence has changed.", 409)
        message = {"sequence": expected_sequence, "role": role, "content": content, "created_at": now()}
        if images:
            message["images"] = images
        # Repair only the ignored trailing residue, preserving every committed line.
        mode = "r+b" if path.exists() else "w+b"
        with path.open(mode) as stream:
            existing = stream.read()
            committed = existing.rfind(b"\n") + 1
            stream.seek(committed)
            stream.truncate()
            stream.write((encode(message) + "\n").encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        sync_directory(path.parent)
        return message

    def snapshot(self, session_id: str) -> Path:
        session = self.session_path(session_id)
        self.read_session(session)
        directory = self.directory(f"tmp/{uuid.uuid4()}")
        staged = directory / "snapshot.jsonl"
        # Ignore an incomplete tail when publishing the immutable view.
        content = session.read_bytes()
        content = content[:content.rfind(b"\n") + 1]
        if not content:
            raise ProactiveError("empty_recording", "A recording snapshot requires saved messages.")
        durable_write(staged, content)
        target = self.directory(f"recording_sessions/{session_id}/snapshots") / f"{uuid.uuid4()}.jsonl"
        os.replace(staged, target)
        sync_directory(target.parent)
        directory.rmdir()
        return target

    def save_sources(self, snapshot: str | Path, entry_ids: list[int]) -> None:
        """Attach immutable source identities to an existing recording snapshot."""
        if self._check_write is not None:
            self._check_write()
        snapshot = self.checked(snapshot, relative=Path("recording_sessions"))
        target = snapshot.with_suffix(".sources.json")
        self.checked(target, relative=Path("recording_sessions"), exists=False)
        if any(type(value) is not int for value in entry_ids):
            raise ProactiveError("invalid_source_id", "Recording source IDs must be integers.")
        sources = list(dict.fromkeys(source_id(str(value)) for value in entry_ids))
        content = (encode({"sourceIds": sources}) + "\n").encode()
        if target.exists():
            if self.read_sources(snapshot) != sources:
                raise ProactiveError("source_conflict", "Snapshot source identities cannot be changed.", 409)
            return
        staged = target.with_name(f".{uuid.uuid4()}.sources")
        try:
            durable_write(staged, content)
            os.replace(staged, target)
            sync_directory(target.parent)
        finally:
            if staged.exists():
                staged.unlink()

    def read_sources(self, snapshot: str | Path) -> list[int]:
        snapshot = self.checked(snapshot, relative=Path("recording_sessions"))
        target = snapshot.with_suffix(".sources.json")
        self.checked(target, relative=Path("recording_sessions"), exists=False)
        if not target.exists():
            return []
        try:
            value = json.loads(target.read_text(encoding="utf-8"))
            if (not isinstance(value, dict) or set(value) != {"sourceIds"}
                    or not isinstance(value["sourceIds"], list)
                    or any(type(item) is not int for item in value["sourceIds"])):
                raise ValueError()
            sources = [source_id(str(item)) for item in value["sourceIds"]]
            if len(set(sources)) != len(sources):
                raise ValueError()
            return sources
        except (ValueError, TypeError, UnicodeError) as exc:
            raise ProactiveError("corrupt_recording", "Recording source metadata is invalid.", 409) from exc
