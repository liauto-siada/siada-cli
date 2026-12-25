from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import time
from uuid import uuid4
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, Callable, Awaitable, Iterator
from datetime import datetime

from agents.memory.session import SessionABC
from siada.foundation.logging import logger
from siada.foundation import eval_observer
from siada.services import session_jsonl
from siada.services.session_signature import compute_last_item_signature
from siada.services.session_storage import (
    ContextVersionConflict,
    SessionStorageError,
    invalidate_prepared_context,
    recover_transaction,
    session_storage_lock,
    storage_transaction,
    write_json,
)

if TYPE_CHECKING:
    from agents.items import TResponseInputItem
    from siada.models.model_run_config import ModelRunConfig
    from siada.services.goal.models import Goal


@dataclass(frozen=True)
class GoalVerificationBoundary:
    session_id: str
    restore_generation: int
    goal: Goal
    turn_id: str
    after_event_id: str | None
    event_id: str


_UI_ONLY_RESPONSE = "_ui_only_response"


class FileSession(SessionABC):
    """File-based implementation of session storage.

    Each session directory has a history view, a versioned context view once
    prepared, and metadata. Migration switches both views from JSON to JSONL
    and retains the original snapshots. The older api_messages.json
    snapshot remains available as a legacy context preparation source.

    The default agent entry points use a per-run EffectiveContextSession bridge.
    Unprepared legacy storage is retained only for migration compatibility.
    """

    def __init__(
        self,
        session_id: str,
        sessions_dir: str | Path = ".siada_sessions",
        on_items_added: Optional[Callable[[list], Awaitable[None]]] = None,
        project_root: Optional[str] = None,
        model_name: Optional[str] = None,
        *,
        default_to_jsonl: bool = False,
        initial_model_config: ModelRunConfig | None = None,
    ):
        """Initialize the file session.

        Args:
            session_id: Unique identifier for the conversation session
            sessions_dir: Directory to store session files. Defaults to '.siada_sessions'
            on_items_added: Optional async callback function called after items are added to session
            project_root: Project root directory for metadata storage
            model_name: Current model name; used to gate lpai-specific history
                repair. Updated in place by /model switches.
            default_to_jsonl: Initialize or migrate storage at an application entry point.
        """
        self.session_id = session_id
        self.sessions_dir = Path(sessions_dir)
        self.on_items_added = on_items_added
        self.project_root = project_root
        self.model_name = model_name

        # Create session-specific directory
        self.session_folder = self.sessions_dir / session_id
        self.session_folder.mkdir(parents=True, exist_ok=True)
        
        # File paths
        self.metadata_file = self.session_folder / "metadata.json"
        # Tracks the pending IPC injection for cross-session routing.
        # Written by inject_items(), cleared by clear_inject_info().
        # Always read from disk — no in-memory state.
        self._inject_info_file = self.session_folder / "inject_info.json"
        
        # Initialize session file and metadata if not exists
        with self._mutation():
            existing_history = self.session_file.exists()
            if default_to_jsonl:
                if existing_history or self._uses_jsonl():
                    self.migrate_to_jsonl_sync()
                else:
                    if (
                        self.context_file.exists()
                        or (self.session_folder / "api_messages.json").exists()
                        or self._read_metadata_if_present().get("message_count", 0)
                    ):
                        raise SessionStorageError("Missing history for an existing session")
                    session_jsonl.write_history(
                        self.session_folder / session_jsonl.HISTORY_JSONL, self.session_id, [],
                        last_seq=0, has_context_snapshot=True,
                    )
                    session_jsonl.write_context(
                        self.session_folder / session_jsonl.CONTEXT_JSONL, self.session_id,
                        {
                            "format_version": 1, "session_id": self.session_id,
                            "context_version": 0, "items": [], "routed_items": [],
                        },
                    )
                    metadata = self._read_metadata()
                    metadata["history_format"] = "jsonl"
                    self._write_metadata(metadata)
            elif self._uses_jsonl():
                self._read_jsonl_history()
            else:
                self._init_session_file()
            self._init_metadata()
            if not existing_history and initial_model_config is not None:
                self._write_model_settings(
                    self._read_metadata(), initial_model_config.model_name,
                    initial_model_config.reasoning_effort, initial_model_config.user_reasoning_effort,
                )
        eval_observer.session_opened(session_id, existing=existing_history, model_name=model_name)
        
        # Save project metadata if project_root is provided
        if project_root:
            self._save_project_metadata()

    def _init_session_file(self) -> None:
        """Pre-create the session file (api_history.json) with empty items if it doesn't exist.

        This ensures the session is immediately discoverable by external components
        (e.g. session_management listing) right after construction, rather than
        only after the first write via add_items/inject_items.
        """
        if not self.session_file.exists():
            self._write_session_data([])

    def _uses_jsonl(self) -> bool:
        return (
            (self.session_folder / session_jsonl.HISTORY_JSONL).exists()
            or (self.session_folder / session_jsonl.CONTEXT_JSONL).exists()
            or self._read_metadata_if_present().get("history_format") == "jsonl"
        )

    def _read_metadata_if_present(self) -> dict:
        try:
            metadata = json.loads(self.metadata_file.read_bytes())
        except (OSError, ValueError):
            return {}
        return metadata if isinstance(metadata, dict) else {}

    @property
    def session_file(self) -> Path:
        return self.session_folder / (session_jsonl.HISTORY_JSONL if self._uses_jsonl() else "api_history.json")

    @property
    def history_file(self) -> Path:
        return self.session_file

    @property
    def context_file(self) -> Path:
        return self.session_folder / (session_jsonl.CONTEXT_JSONL if self._uses_jsonl() else "api_message.json")

    def _read_jsonl_history(self) -> tuple[dict, list[dict]]:
        header, rows = session_jsonl.read_history(self.session_folder / session_jsonl.HISTORY_JSONL, self.session_id)
        if header["has_context_snapshot"] != (self.session_folder / session_jsonl.CONTEXT_JSONL).exists():
            raise SessionStorageError("JSONL history and effective context disagree")
        return header, rows

    def history_snapshot_id(self) -> str | None:
        with self._storage_guard():
            if self._uses_jsonl():
                return session_jsonl.read_history_header(self.history_file, self.session_id)["snapshot_id"]
            return None

    def read_history_events(self, *, known_snapshot_id: str | None = None) -> tuple[dict, list[dict]] | None:
        """Read a consistent event snapshot when it differs from the caller's."""
        with self._storage_guard():
            if not self._uses_jsonl():
                return None
            if known_snapshot_id is not None:
                header = session_jsonl.read_history_header(self.history_file, self.session_id)
                if header["snapshot_id"] == known_snapshot_id:
                    return None
            return self._read_jsonl_history()

    def _has_jsonl_context(self) -> bool:
        expected = session_jsonl.history_has_context(
            self.session_folder / session_jsonl.HISTORY_JSONL, self.session_id,
        )
        if expected != self.context_file.exists():
            raise SessionStorageError("JSONL history and effective context disagree")
        return expected

    def migrate_to_jsonl_sync(self) -> None:
        """Switch both views atomically, keeping the original JSON files."""
        from siada.services.goal.goal_storage import legacy_verification_events

        with self._mutation():
            if self._uses_jsonl():
                self._read_jsonl_history()
                if self.context_file.exists():
                    self._read_context_snapshot()
                return

            records = self._read_history_snapshot(allow_missing_identity=True)
            context = self._read_context_snapshot() if self.context_file.exists() else None
            rows = [
                session_jsonl.message_event(item, seq=index + 1, index=index, source="legacy", observed_at=None)
                for index, item in enumerate(records)
            ]
            rows.extend(legacy_verification_events(self.session_folder, after_seq=len(rows)))
            session_jsonl.write_history(
                self.session_folder / session_jsonl.HISTORY_JSONL, self.session_id, rows,
                last_seq=len(rows), has_context_snapshot=context is not None,
            )
            if context is not None:
                session_jsonl.write_context(self.session_folder / session_jsonl.CONTEXT_JSONL, self.session_id, context)
            metadata = self._read_metadata()
            metadata["history_format"] = "jsonl"
            self._write_metadata(metadata)

    def _init_metadata(self) -> None:
        """Initialize metadata file if it doesn't exist."""
        if not self.metadata_file.exists():
            metadata = {
                'session_id': self.session_id,
                'created_at': datetime.now().isoformat(),
                'last_updated': datetime.now().isoformat(),
                'message_count': 0,
                'first_user_message': None,
                'model_name': None,
                'project_root': self.project_root
            }
            self._write_metadata(metadata)
    
    def _read_metadata(self) -> dict:
        """Read metadata from file."""
        if not self.metadata_file.exists():
            self._init_metadata()
        
        try:
            with open(self.metadata_file, 'r', encoding='utf-8') as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            # Return default metadata if file is corrupted
            return {
                'session_id': self.session_id,
                'created_at': datetime.now().isoformat(),
                'last_updated': datetime.now().isoformat(),
                'message_count': 0
            }

    def _write_model_settings(
        self, metadata: dict, model_name: str, effort: str | None, user_effort: str | None,
    ) -> None:
        self._write_metadata({
            **metadata, "model_name": model_name, "reasoning_effort": effort, "user_reasoning_effort": user_effort,
        })

    def save_model_settings(
        self, model_name: str, effort: str | None, user_effort: str | None, *, initialize: bool = False,
    ) -> None:
        with self._storage_guard():
            metadata = self._read_metadata()
            if not initialize and "reasoning_effort" not in metadata:
                return
            if "reasoning_effort" in metadata and (
                metadata.get("model_name"), metadata["reasoning_effort"], metadata.get("user_reasoning_effort"),
            ) == (model_name, effort, user_effort):
                return
            with self._mutation("metadata.json"):
                self._write_model_settings(metadata, model_name, effort, user_effort)
    
    def _write_metadata(self, metadata: dict) -> None:
        """Write metadata to file."""
        # Ownership and activity have their own writer; preserve nested updates.
        if self.metadata_file.exists():
            latest = json.loads(self.metadata_file.read_bytes())
            metadata = dict(metadata)
            for key in ("active_owner", "session_source", "last_prompt"):
                if key in latest:
                    metadata[key] = latest[key]
                else:
                    metadata.pop(key, None)
        temp_file = self.metadata_file.with_suffix('.tmp')
        try:
            with open(temp_file, 'w', encoding='utf-8') as f:
                json.dump(metadata, f, ensure_ascii=False, indent=2)
            temp_file.replace(self.metadata_file)
        except Exception:
            if temp_file.exists():
                temp_file.unlink()
            raise
    
    def _save_project_metadata(self) -> None:
        """Save project metadata to parent directory."""
        if not self.project_root:
            return
        
        # Get project directory (parent of sessions directory)
        project_dir = self.sessions_dir.parent
        metadata_file = project_dir / "project_metadata.json"
        
        # Check if already exists and update last_accessed
        if metadata_file.exists():
            try:
                with open(metadata_file, 'r', encoding='utf-8') as f:
                    existing_metadata = json.load(f)
                existing_metadata['last_accessed'] = datetime.now().isoformat()
                with open(metadata_file, 'w', encoding='utf-8') as f:
                    json.dump(existing_metadata, f, indent=2, ensure_ascii=False)
                return
            except Exception:
                pass  # Fall through to create new
        
        # Create new metadata
        metadata = {
            'project_root': self.project_root,
            'project_name': Path(self.project_root).name,
            'created_at': datetime.now().isoformat(),
            'last_accessed': datetime.now().isoformat()
        }
        
        try:
            with open(metadata_file, 'w', encoding='utf-8') as f:
                json.dump(metadata, f, indent=2, ensure_ascii=False)
        except Exception as e:
            # Log warning but don't fail session creation
            logger.warning("Failed to save project metadata: %s", e)
    
    @staticmethod
    def _is_injected(item) -> bool:
        """Check if an item is an injected cross-session message."""
        return isinstance(item, dict) and item.get('_injected') is True

    @staticmethod
    def _is_ui_only_response(item: Any) -> bool:
        return isinstance(item, dict) and _UI_ONLY_RESPONSE in item

    def _update_metadata(self, items: list) -> None:
        """Update metadata after items are added.
        
        Note: message_count only counts native messages (excludes injected items).
        """
        metadata = self._read_metadata()
        metadata['last_updated'] = datetime.now().isoformat()
        # Only count native messages, exclude injected items
        metadata['message_count'] = sum(
            1 for item in items if not self._is_injected(item)
        )
        
        # Only native user text can supply the session title.
        from siada.support.message_classifier import first_session_user_text, strip_desktop_prompt_context

        previous = metadata.get('first_user_message') or ""
        if not strip_desktop_prompt_context(previous).strip():
            preview = first_session_user_text(items)
            if preview:
                metadata['first_user_message'] = preview[:100]
        
        self._write_metadata(metadata)

    @classmethod
    def from_file(cls, session_file: str | Path) -> "FileSession":
        """Open an existing session using its committed history format."""
        session_file = Path(session_file)
        if not session_file.parent.is_dir():
            raise FileNotFoundError(f"Session file not found: {session_file}")
        if session_file.name not in ("api_history.json", session_jsonl.HISTORY_JSONL):
            if not session_file.exists():
                raise FileNotFoundError(f"Session file not found: {session_file}")
            raise ValueError(f"Expected api_history.json or api_history.jsonl, got {session_file.name}")

        session_id = session_file.parent.name

        instance = cls.__new__(cls)
        instance.session_id = session_id
        instance.session_folder = session_file.parent
        instance.sessions_dir = session_file.parent.parent
        instance.metadata_file = session_file.parent / "metadata.json"
        instance.on_items_added = None
        instance.model_name = None
        instance.project_root = None
        instance._inject_info_file = session_file.parent / "inject_info.json"
        with instance._storage_guard():
            if instance._uses_jsonl():
                instance._read_jsonl_history()
            elif not session_file.exists():
                raise FileNotFoundError(f"Session file not found: {session_file}")
            else:
                try:
                    data = json.loads(session_file.read_bytes())
                except (json.JSONDecodeError, OSError):
                    data = {}
                if not isinstance(data, dict):
                    raise SessionStorageError("Invalid session history")
                if data.get("session_id") not in (None, "", session_id):
                    raise ValueError(f"Session ID mismatch: folder={session_id}, file={data['session_id']}")
        eval_observer.session_opened(session_id, existing=True)
        
        return instance

    @contextmanager
    def _storage_guard(self) -> Iterator[None]:
        """Readers share the mutation/ownership lock and recover interrupted writes."""
        with session_storage_lock(self.session_folder):
            recover_transaction(self.session_folder)
            yield

    def _mutation(self, *files: str) -> AbstractContextManager[None]:
        if files:
            return storage_transaction(self.session_folder, files)
        return storage_transaction(self.session_folder)

    def _invalidate_prepared_context(self) -> None:
        """Legacy writes invalidate preparation until the atomic reader cutover.

        A prepared context must not look authoritative after an old writer
        changes history. The later request-chain migration will replace this
        guard with identity-aware runtime/UI admission.
        """
        if not self._uses_jsonl():
            invalidate_prepared_context(self.session_folder, self.session_id)

    @staticmethod
    def _limit_items(items: list, limit: int | None) -> list:
        if limit is None:
            return items
        if limit < 0:
            raise ValueError("Message limit must be nonnegative")
        return [] if limit == 0 else items[-limit:]

    async def get_history_items(
        self, limit: int | None = None, *, include_injected: bool = True,
    ) -> list[TResponseInputItem]:
        """Read full history explicitly for UI or existing history telemetry."""
        return await asyncio.to_thread(
            self.get_history_items_sync, limit, include_injected=include_injected,
        )

    def get_history_items_sync(
        self, limit: int | None = None, *, include_injected: bool = True,
    ) -> list[TResponseInputItem]:
        """Read UI history from synchronous presentation entry points."""
        with self._storage_guard():
            items = self._read_session_data()
            if not include_injected:
                items = [item for item in items if not self._is_injected(item)]
            return self._limit_items(items, limit)

    def _read_context_snapshot(self) -> dict:
        """Read only versioned context; never reconstruct from UI history."""
        if self._uses_jsonl():
            self._has_jsonl_context()
            return self._validate_context_snapshot(session_jsonl.read_context(self.context_file, self.session_id))
        try:
            data = json.loads(self.context_file.read_bytes())
        except (OSError, ValueError) as error:
            raise SessionStorageError("Effective context is unavailable; explicit migration is required") from error
        return self._validate_context_snapshot(data)

    def _write_context_snapshot(self, data: dict) -> None:
        path = self.context_file
        if path.suffix == ".json":
            write_json(path, data)
            return
        if path.exists():
            session_jsonl.write_context(path, self.session_id, data)
            return
        header, rows = self._read_jsonl_history()
        session_jsonl.write_context(path, self.session_id, data)
        session_jsonl.write_history(
            self.history_file, self.session_id, rows, last_seq=header["last_seq"], has_context_snapshot=True,
        )

    def _read_history_snapshot(self, *, allow_missing_identity: bool = False) -> list[dict]:
        if self._uses_jsonl():
            _, rows = self._read_jsonl_history()
            return session_jsonl.history_items(rows)
        data = json.loads(self.history_file.read_bytes())
        if (
            not isinstance(data, dict)
            or data.get("session_id", self.session_id if allow_missing_identity else None) != self.session_id
            or not isinstance(data.get("items"), list)
            or not all(isinstance(item, dict) for item in data["items"])
        ):
            raise ValueError("invalid history format or identity")
        return data["items"]

    def _validate_context_snapshot(self, data: dict) -> dict:
        """Validate detached checkpoint data with the live storage contract."""
        if (
            not isinstance(data, dict)
            or type(data.get("format_version")) is not int
            or data["format_version"] != 1
            or data.get("session_id") != self.session_id
            or type(data.get("context_version")) is not int
            or data["context_version"] < 0
            or type(data.get("restore_generation", 0)) is not int
            or data.get("restore_generation", 0) < 0
            or not isinstance(data.get("items"), list)
            or not isinstance(data.get("routed_items"), list)
            or not all(isinstance(item, dict) and not self._is_injected(item) for item in data["items"])
            or not all(isinstance(item, dict) and self._is_injected(item) for item in data["routed_items"])
        ):
            raise SessionStorageError("Invalid effective context format or identity")
        if data.get("preparation_invalidated"):
            raise ContextVersionConflict("Prepared context was invalidated by a legacy writer")
        receipts = data.get("message_receipts", {})
        if not isinstance(receipts, dict) or any(
            not isinstance(identity, str) or not identity
            or not isinstance(digest, str) or len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)
            for identity, digest in receipts.items()
        ):
            raise SessionStorageError("Invalid message admission receipts")
        return data

    def get_checkpoint_snapshot_sync(self) -> dict:
        """Capture both durable views under one lock after SDK persistence."""
        with self._storage_guard():
            context = self._read_context_snapshot()
            records = None
            try:
                if self._uses_jsonl():
                    _, records = self._read_jsonl_history()
                    history = session_jsonl.history_items(records)
                else:
                    history = self._read_history_snapshot()
            except (OSError, ValueError) as error:
                raise SessionStorageError("Cannot capture damaged checkpoint history") from error
            from siada.services.session_runtime_state import load_state
            from siada.services.goal import goal_storage

            runtime_state = load_state(self.session_folder, self.session_id)
            if runtime_state is not None:
                goal = goal_storage.load_goal(self.session_folder)
                runtime_state["goal"] = goal.model_dump() if goal is not None else None
            snapshot = {"history_items": history, "context_snapshot": context, "runtime_state": runtime_state}
            if records is not None:
                snapshot["history_records"] = records
            return snapshot

    def restore_checkpoint_sync(
        self, history_items: list[dict], context_snapshot: dict, *,
        expected_version: int, before_commit: Callable[[], None],
        rollback_project: Callable[[], None] | None = None,
        structured_state: dict | None = None,
        history_records: list[dict] | None = None,
        action: str = "restore",
        request_id: str | None = None,
        checkpoint_id: str | None = None,
    ) -> int:
        """Restore both views with a version fence and compensated file writes.

        The callback restores project files only after storage writes succeed.
        Storage is rolled back if it fails; the optional rollback callback
        compensates project changes on ordinary failures. This is not a durable
        transaction across Git and session storage on process interruption.
        Admission receipts remain monotonic so abandoned retries cannot resurrect
        messages discarded by the restore.
        """
        history_items = copy.deepcopy(history_items)
        saved = self._validate_context_snapshot(copy.deepcopy(context_snapshot))
        if not isinstance(history_items, list) or not all(isinstance(item, dict) for item in history_items):
            raise SessionStorageError("Checkpoint history must contain message dictionaries")
        with self._storage_guard():
            project_started = False
            try:
                with self._mutation():
                    current = self._read_context_snapshot()
                    if type(expected_version) is not int or current["context_version"] != expected_version:
                        raise ContextVersionConflict("Effective context changed before checkpoint restore")
                    receipts = current.setdefault("message_receipts", {})
                    for identity, digest in saved.get("message_receipts", {}).items():
                        if identity in receipts and receipts[identity] != digest:
                            raise SessionStorageError("Checkpoint admission receipt conflicts with live storage")
                        receipts[identity] = digest
                    current["items"] = saved["items"]
                    current["routed_items"] = saved["routed_items"]
                    current["context_version"] += 1
                    current["restore_generation"] = current.get("restore_generation", 0) + 1
                    self._write_context_snapshot(current)
                    if self._uses_jsonl():
                        records = self._retain_operation(copy.deepcopy(history_records or []), request_id)
                        self._write_session_data(history_items, replacement_records=records)
                        self._history_change(action, request_id=request_id, checkpoint_id=checkpoint_id)
                    else:
                        self._write_session_data(history_items)
                    self._update_metadata(history_items)
                    self._sync_inject_info_with_last_unlocked(history_items)
                    if structured_state is not None:
                        from siada.services.session_runtime_state import restore_state

                        restore_state(self.session_folder, self.session_id, structured_state)
                    project_started = True
                    before_commit()
                eval_observer.session_rewritten(self.session_id)
                return current["context_version"]
            except BaseException:
                if project_started and rollback_project is not None:
                    try:
                        rollback_project()
                    except Exception as error:
                        raise SessionStorageError("Checkpoint restore failed and project rollback failed") from error
                raise

    def get_context_snapshot_sync(self) -> dict:
        """Capture a detached, versioned context for a future replacement."""
        with self._storage_guard():
            return self._read_context_snapshot()

    async def get_context_snapshot(self) -> dict:
        return await asyncio.to_thread(self.get_context_snapshot_sync)

    async def get_context_items(self, limit: int | None = None) -> list[TResponseInputItem]:
        """Read prepared runtime context without reconstructing it from history."""
        snapshot = await self.get_context_snapshot()
        items = self._limit_items(snapshot["items"], limit)
        logger.info(
            "[effective-context][read] session=%s mode=prepared source=%s version=%d items=%d",
            self.session_id, self.context_file.name, snapshot["context_version"], len(items),
        )
        return items

    @property
    def has_prepared_context(self) -> bool:
        """Detect the versioned format without treating corruption as absence."""
        with self._storage_guard():
            if self._uses_jsonl():
                return self._has_jsonl_context()
            return self.context_file.exists()

    async def get_runtime_items(self) -> list[TResponseInputItem]:
        """Select versioned context, retaining legacy reads only before migration."""
        def prepared_snapshot():
            with self._storage_guard():
                present = self._has_jsonl_context() if self._uses_jsonl() else self.context_file.exists()
                if present:
                    return self._read_context_snapshot()
                return None

        snapshot = await asyncio.to_thread(prepared_snapshot)
        if snapshot is not None:
            logger.info(
                "[effective-context][read] session=%s mode=prepared source=%s version=%d items=%d",
                self.session_id, self.context_file.name, snapshot["context_version"], len(snapshot["items"]),
            )
            return snapshot["items"]
        return await self.get_effective_messages()

    def _read_admission_history(self) -> list[dict]:
        try:
            return self._read_history_snapshot()
        except (OSError, ValueError) as error:
            raise SessionStorageError("Cannot admit messages into damaged UI history") from error

    def stage_assistant_messages_sync(
        self, items: list[dict], *, request_identity: str, expected_restore_generation: int,
    ) -> None:
        """Make completed assistant messages replayable while their tools run."""
        with self._mutation(self.history_file.name, "signature.json", "metadata.json", "inject_info.json"):
            context = self._read_context_snapshot()
            if context.get("restore_generation", 0) != expected_restore_generation:
                raise ContextVersionConflict("Effective context was restored during the SDK run")
            history = self._read_admission_history()
            existing = [item for item in history if item.get(_UI_ONLY_RESPONSE) == request_identity]
            staged = [dict(item, **{_UI_ONLY_RESPONSE: request_identity}) for item in items]
            added = [item for item in staged if item not in existing]
            if added:
                history.extend(added)
                self._write_session_data(history)
                self._update_metadata(history)
                self._sync_inject_info_with_last_unlocked(history)

    def append_context_items_sync(
        self, items: list[dict], *, message_ids: list[str], expected_version: int | None = None,
        expected_restore_generation: int | None = None,
        submission_id: str | None = None,
        ui_response_identity: str | None = None,
    ) -> list[dict]:
        """Admit identified native messages into both views in one transaction.

        Receipts survive compaction: an SDK retry must not resurrect messages
        removed from effective context. Identical content with distinct IDs is
        deliberately not deduplicated. IDs never become provider-visible fields.
        """
        items = copy.deepcopy(items)
        message_ids = copy.deepcopy(message_ids)
        if (
            not isinstance(items, list)
            or not isinstance(message_ids, list)
            or len(items) != len(message_ids)
            or any(
                not isinstance(item, dict) or self._is_injected(item) or _UI_ONLY_RESPONSE in item
                for item in items
            )
            or any(not isinstance(identity, str) or not identity for identity in message_ids)
        ):
            raise ValueError("Admission requires native messages and matching nonempty identities")
        with self._mutation():
            current = self._read_context_snapshot()
            if expected_restore_generation is not None and (
                type(expected_restore_generation) is not int
                or current.get("restore_generation", 0) != expected_restore_generation
            ):
                raise ContextVersionConflict("Effective context was restored during the SDK run")
            if expected_version is not None and (
                type(expected_version) is not int or current["context_version"] != expected_version
            ):
                raise ContextVersionConflict("Effective context changed; retry from a fresh snapshot")
            receipts = current.setdefault("message_receipts", {})
            added = []
            added_ids = []
            for identity, item in zip(message_ids, items, strict=True):
                digest = hashlib.sha256(json.dumps(
                    item, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                ).encode("utf-8")).hexdigest()
                if identity in receipts:
                    if receipts[identity] != digest:
                        raise SessionStorageError("Message admission identity was reused with different content")
                else:
                    receipts[identity] = digest
                    added.append(item)
                    added_ids.append(identity)
            if not added and ui_response_identity is None:
                return []
            history = self._read_admission_history()
            history_size = len(history)
            if ui_response_identity is not None:
                admitted = [
                    dict(item, **{_UI_ONLY_RESPONSE: ui_response_identity})
                    for item in items if item.get("role") == "assistant"
                ]
                history = [
                    item for item in history
                    if item.get(_UI_ONLY_RESPONSE) != ui_response_identity or item not in admitted
                ]
            if added:
                current["items"].extend(self._filter_invalid_tool_calls(added, self.model_name))
                current["context_version"] += 1
                self._write_context_snapshot(current)
            elif len(history) == history_size:
                return []
            history.extend(added)
            submission = (
                (len(history) - 1, submission_id)
                if submission_id and len(items) == 1 and added and added[0].get("role") == "user" else None
            )
            self._write_session_data(history, submission=submission)
            self._update_metadata(history)
            self._sync_inject_info_with_last_unlocked(history)
        if added:
            eval_observer.notify(
                "messages", items=added, message_ids=added_ids,
                message_seq_start=len(history) - len(added),
            )
        return added

    async def append_context_items(
        self, items: list[dict], *, message_ids: list[str], expected_version: int | None = None,
        expected_restore_generation: int | None = None,
        submission_id: str | None = None,
    ) -> list[dict]:
        """Notify history consumers only for messages newly committed to both views."""
        added = await asyncio.to_thread(
            self.append_context_items_sync, items, message_ids=message_ids, expected_version=expected_version,
            expected_restore_generation=expected_restore_generation, submission_id=submission_id,
        )
        if added and self.on_items_added:
            try:
                await self.on_items_added(copy.deepcopy(added))
            except Exception as error:
                logger.debug("Error in on_items_added hook: %s", error)
        return added

    def _append_history_event_with_snapshot(
        self, header: dict, rows: list[dict], event_type: str, payload: dict, *,
        event_id: str | None = None, turn_id: str | None = None, timestamp: str | None = None,
        frontend: dict | None = None, request_id: str | None = None,
    ) -> tuple[dict, str]:
        seq = header["last_seq"] + 1
        event = {
            "type": event_type, "event_id": event_id or uuid4().hex, "seq": seq,
            "timestamp": timestamp or session_jsonl.timestamp(), "source": "backend", "payload": payload,
        }
        if turn_id is not None:
            event["turn_id"] = turn_id
        if request_id is not None:
            event["request_id"] = request_id
        if frontend is not None:
            event.update(frontend)
        rows.append(event)
        after_snapshot = session_jsonl.write_history(
            self.history_file, self.session_id, rows, last_seq=seq,
            has_context_snapshot=header["has_context_snapshot"],
        )
        return event, after_snapshot

    def _append_history_event(
        self, header: dict, rows: list[dict], event_type: str, payload: dict, *,
        event_id: str | None = None, turn_id: str | None = None, timestamp: str | None = None,
        frontend: dict | None = None, request_id: str | None = None,
    ) -> dict:
        event, _ = self._append_history_event_with_snapshot(
            header, rows, event_type, payload,
            event_id=event_id, turn_id=turn_id, timestamp=timestamp,
            frontend=frontend, request_id=request_id,
        )
        return event

    def _history_binding(self, connection_nonce: str) -> str:
        generation = self._read_metadata().get("history_generation", 0)
        return hashlib.sha256(f"{connection_nonce}:{self.session_id}:{generation}".encode()).hexdigest()

    def frontend_history_binding(self, connection_nonce: str) -> dict | None:
        with self._storage_guard():
            if self._uses_jsonl():
                return {"sessionId": self.session_id, "binding": self._history_binding(connection_nonce)}
            return None

    def record_frontend_operation_result(
        self, operation: dict, connection_nonce: str, *, received_at: str,
    ) -> tuple[dict | None, bool, str | None, str | None]:
        """Persist a frontend operation and atomically report dedup and snapshot transition."""
        from siada.services.history_operation import operation_payload, valid_identifier

        if operation.get("sessionId") != self.session_id:
            return None, False, None, None
        event_type = operation.get("type")
        request_id = operation.get("requestId")
        payload = operation_payload(event_type, operation.get("payload"))
        if payload is None or not valid_identifier(request_id):
            return None, False, None, None
        with self._storage_guard():
            if not self._uses_jsonl() or operation.get("binding") != self._history_binding(connection_nonce):
                return None, False, None, None
            header, rows = self._read_jsonl_history()
            before_snapshot = header["snapshot_id"]
            for row in reversed(rows):
                if row["type"] == event_type and row.get("request_id") == request_id:
                    return row, False, before_snapshot, before_snapshot
            with self._mutation(session_jsonl.HISTORY_JSONL):
                event, after_snapshot = self._append_history_event_with_snapshot(
                    header, rows, event_type, payload, request_id=request_id,
                    frontend={
                        "source": "frontend",
                        "timestamp": session_jsonl.legacy_timestamp(operation.get("timestamp")),
                        "received_at": received_at,
                    },
                )
            return event, True, before_snapshot, after_snapshot

    def record_frontend_operation(
        self, operation: dict, connection_nonce: str, *, received_at: str,
    ) -> dict | None:
        event, _, _, _ = self.record_frontend_operation_result(
            operation, connection_nonce, received_at=received_at,
        )
        return event

    def record_transcript_item_result(
        self,
        kind: str,
        content: str,
        *,
        hook_event: str | None = None,
        hook_status: str | None = None,
        command: str | None = None,
        command_id: str | None = None,
        error: bool | None = None,
        request_id: str | None = None,
        turn_id: str | None = None,
    ) -> tuple[dict | None, str | None, str | None]:
        """Persist a display-only main-transcript item and atomically report snapshot transition."""
        from siada.services.history_operation import transcript_item_payload

        payload = transcript_item_payload(
            kind,
            content,
            hook_event=hook_event,
            hook_status=hook_status,
            command=command,
            command_id=command_id,
            error=error,
        )
        if payload is None:
            return None, None, None
        resolved_turn_id = turn_id if turn_id is not None else session_jsonl.current_turn_id(self)
        resolved_request_id = request_id if request_id is not None else session_jsonl.current_request_id(self)
        with self._storage_guard():
            if not self._uses_jsonl():
                return None, None, None
            header, rows = self._read_jsonl_history()
            before_snapshot = header["snapshot_id"]
            with self._mutation(session_jsonl.HISTORY_JSONL):
                event, after_snapshot = self._append_history_event_with_snapshot(
                    header,
                    rows,
                    "ui.transcript_item",
                    payload,
                    turn_id=resolved_turn_id,
                    request_id=resolved_request_id,
                )
            return event, before_snapshot, after_snapshot

    def record_transcript_item(
        self,
        kind: str,
        content: str,
        *,
        hook_event: str | None = None,
        hook_status: str | None = None,
        command: str | None = None,
        command_id: str | None = None,
        error: bool | None = None,
        request_id: str | None = None,
        turn_id: str | None = None,
    ) -> dict | None:
        """Persist a display-only main-transcript item in api_history.jsonl."""
        event, _, _ = self.record_transcript_item_result(
            kind,
            content,
            hook_event=hook_event,
            hook_status=hook_status,
            command=command,
            command_id=command_id,
            error=error,
            request_id=request_id,
            turn_id=turn_id,
        )
        return event

    def record_turn_interrupted(
        self,
        *,
        reason: str = "user_interrupt",
        silent: bool = False,
        message: str = "Execution interrupted",
        turn_id: str | None = None,
        request_id: str | None = None,
    ) -> dict | None:
        """Persist a backend-confirmed turn interruption in api_history.jsonl."""
        resolved_turn_id = turn_id if turn_id is not None else session_jsonl.current_turn_id(self)
        resolved_request_id = request_id if request_id is not None else session_jsonl.current_request_id(self)
        payload = {
            "reason": reason,
            "silent": bool(silent),
            "message": message,
        }
        with self._storage_guard():
            if not self._uses_jsonl():
                return None
            header, rows = self._read_jsonl_history()
            if resolved_turn_id is not None:
                for row in reversed(rows):
                    if row["type"] == "turn.interrupted" and row.get("turn_id") == resolved_turn_id:
                        return row
            with self._mutation(session_jsonl.HISTORY_JSONL):
                return self._append_history_event(
                    header,
                    rows,
                    "turn.interrupted",
                    payload,
                    turn_id=resolved_turn_id,
                    request_id=resolved_request_id,
                )

    def _history_change(
        self, action: str, *, request_id: str | None = None, checkpoint_id: str | None = None,
    ) -> None:
        metadata = self._read_metadata()
        metadata["history_generation"] = metadata.get("history_generation", 0) + 1
        self._write_metadata(metadata)
        header, rows = self._read_jsonl_history()
        payload = {"action": action}
        if checkpoint_id is not None:
            payload["checkpoint_id"] = checkpoint_id
        self._append_history_event(header, rows, "session.history_changed", payload, request_id=request_id)

    def _retain_operation(self, records: list[dict], request_id: str | None) -> list[dict]:
        if request_id is None:
            return records
        _, rows = self._read_jsonl_history()
        known = {row["event_id"] for row in records}
        retained = [
            row for row in rows if row["source"] == "frontend" and row.get("request_id") == request_id
            and row["event_id"] not in known
        ]
        return sorted([*records, *retained], key=lambda event: event["seq"])

    def capture_goal_verification(self, goal: Goal, turn_id: str) -> GoalVerificationBoundary | None:
        """Capture the last committed message of the turn and the Goal revision."""
        from siada.services.goal.goal_storage import load_goal

        with self._storage_guard():
            saved = load_goal(self.session_folder)
            if saved is None or saved.id != goal.id or saved.status != "active" or saved.turns != goal.turns:
                return None
            _, rows = self._read_jsonl_history()
            anchor = max(
                (row for row in rows if row["type"] == "message" and row.get("turn_id") == turn_id),
                key=lambda row: row["item_index"], default=None,
            )
            return GoalVerificationBoundary(
                session_id=self.session_id,
                restore_generation=self._read_context_snapshot().get("restore_generation", 0),
                goal=saved,
                turn_id=turn_id,
                after_event_id=anchor["event_id"] if anchor is not None else None,
                event_id=uuid4().hex,
            )

    def commit_goal_verification(
        self, boundary: GoalVerificationBoundary, goal: Goal, result: dict,
    ) -> dict | None:
        """Commit the verdict and new Goal state, or return the prior event on retry."""
        from siada.services.goal.goal_storage import GOAL_FILE_NAME, load_goal

        with self._storage_guard():
            if self.session_id != boundary.session_id or not self._uses_jsonl():
                return None
            if self._read_context_snapshot().get("restore_generation", 0) != boundary.restore_generation:
                return None
            saved = load_goal(self.session_folder)
            if saved is None or saved.id != boundary.goal.id or goal.id != saved.id:
                return None
            header, rows = self._read_jsonl_history()
            for row in reversed(rows):
                if row["event_id"] == boundary.event_id:
                    return row
            if saved != boundary.goal:
                return None
            payload = session_jsonl.goal_result_payload(goal.id, goal.objective, result, boundary.after_event_id)
            with self._mutation(session_jsonl.HISTORY_JSONL, GOAL_FILE_NAME):
                write_json(self.session_folder / GOAL_FILE_NAME, goal.model_dump(mode="json"))
                return self._append_history_event(
                    header, rows, "goal.verification.finished", payload,
                    event_id=boundary.event_id, turn_id=boundary.turn_id, timestamp=result["timestamp"],
                )

    def start_compaction(self, compaction_id: str, snapshot: dict, *, trigger: str, strategy: str) -> None:
        """Record an attempt before it computes a replacement outside the lock."""
        with self._mutation(session_jsonl.HISTORY_JSONL):
            header, rows = self._read_jsonl_history()
            current = self._read_context_snapshot()
            if current["context_version"] != snapshot["context_version"]:
                raise ContextVersionConflict("Effective context changed before compaction")
            self._append_history_event(header, rows, "context.compaction.started", {
                "compaction_id": compaction_id, "trigger": trigger, "strategy": strategy,
                "context_version_before": current["context_version"],
                "restore_generation": current.get("restore_generation", 0),
                "items_before": len(current["items"]),
            })

    def _finish_compaction(self, compaction_id: str, current: dict, outcome: dict) -> bool:
        """Publish a single result if the attempt still belongs to this history."""
        header, rows = self._read_jsonl_history()
        start = None
        for row in reversed(rows):
            if row["payload"].get("compaction_id") != compaction_id:
                continue
            if row["type"] == "context.compaction.finished":
                return False
            if row["type"] == "context.compaction.started":
                start = row["payload"]
                break
        if start is None or start["restore_generation"] != current.get("restore_generation", 0):
            return False
        self._append_history_event(header, rows, "context.compaction.finished", {
            "compaction_id": compaction_id, **outcome,
        })
        return True

    def finish_compaction(self, compaction_id: str, *, status: str, reason_code: str) -> None:
        """Record a terminal outcome without changing the effective context."""
        with self._mutation(session_jsonl.HISTORY_JSONL):
            self._finish_compaction(compaction_id, self._read_context_snapshot(), {
                "status": status, "reason_code": reason_code,
            })

    def replace_context_items_sync(
        self, items: list, *, expected_version: int,
        compaction_id: str | None = None, compaction_strategy: str | None = None,
    ) -> int:
        """Compare-and-swap runtime context, preserving UI and routing records."""
        items = copy.deepcopy(items)
        if not isinstance(items, list) or any(
            not isinstance(item, dict) or self._is_injected(item) for item in items
        ):
            raise ValueError("Context replacement requires native message dictionaries")
        with self._storage_guard(), self._mutation(
            self.context_file.name, *((self.history_file.name,) if compaction_id is not None else ()),
        ):
            current = self._read_context_snapshot()
            if type(expected_version) is not int or current["context_version"] != expected_version:
                raise ContextVersionConflict("Effective context changed; retry from a fresh snapshot")
            current["items"] = items
            current["context_version"] += 1
            self._write_context_snapshot(current)
            if compaction_id is not None and not self._finish_compaction(compaction_id, current, {
                "status": "committed", "strategy": compaction_strategy,
                "context_version_after": current["context_version"], "items_after": len(items),
            }):
                raise ContextVersionConflict("Compaction attempt is no longer active")
            return current["context_version"]

    async def replace_context_items(self, items: list, *, expected_version: int) -> int:
        return await asyncio.to_thread(
            self.replace_context_items_sync, items, expected_version=expected_version,
        )

    def migrate_legacy_context_sync(self, *, allow_history_only: bool = False) -> dict:
        """Prepare versioned context once and activate authoritative SDK reads.

        A valid snapshot may end in a summary without a native anchor of its
        own. Its persisted history boundary, not matching summary contents,
        controls the one-time delta. Legacy files are retained untouched.
        Reset tracking can be recovered from a unique signature or an exact
        final snapshot item. Untrusted boundaries rebuild from native history
        instead of guessing which tail the snapshot already covers. This may
        restore previously compacted content; normal request filters still run.
        """
        with self._storage_guard(), self._mutation(*(
            (self.context_file.name, self.history_file.name) if self._uses_jsonl() else (self.context_file.name,)
        )):
            if self.context_file.exists():
                return self._read_context_snapshot()
            try:
                records = self._read_history_snapshot(allow_missing_identity=True)
                native = [
                    item for item in records
                    if not self._is_injected(item) and not self._is_ui_only_response(item)
                ]
                fallback_reason = None
                legacy_file = self.session_folder / "api_messages.json"
                if legacy_file.exists():
                    snapshot = json.loads(legacy_file.read_bytes())
                    if not isinstance(snapshot, dict) or snapshot.get("session_id") != self.session_id:
                        raise ValueError("invalid snapshot identity")
                    items = snapshot["api_messages"]
                    index = snapshot["last_index"]
                    if not isinstance(items, list) or not all(
                        isinstance(item, dict) and not self._is_injected(item) for item in items
                    ):
                        raise ValueError("invalid snapshot items")
                    if type(index) is not int:
                        raise ValueError("invalid snapshot boundary")
                    if not -1 <= index < len(native):
                        fallback_reason = "invalid_snapshot_boundary"
                    elif index == -1:
                        if native or snapshot.get("last_signature", ""):
                            signature = snapshot.get("last_signature", "")
                            if signature:
                                boundaries = [
                                    position for position, item in enumerate(native)
                                    if compute_last_item_signature([item]) == signature
                                ]
                            else:
                                boundaries = [
                                    position for position, item in enumerate(native)
                                    if items and item == items[-1]
                                ]
                            if len(boundaries) != 1:
                                fallback_reason = "untrustworthy_snapshot_boundary"
                            else:
                                index = boundaries[0]
                                logger.info(
                                    "[effective-context][migration] session=%s recovered_last_index=%d anchor=%s",
                                    self.session_id, index, "signature" if signature else "snapshot_tail",
                                )
                    elif snapshot.get("last_signature") != compute_last_item_signature(native[:index + 1]):
                        fallback_reason = "snapshot_signature_mismatch"
                    if fallback_reason is not None:
                        items = native
                        source = "legacy_history_fallback"
                    else:
                        items = items + native[index + 1:]
                        source = "legacy_snapshot"
                elif allow_history_only:
                    items = native
                    source = "explicit_history_only"
                else:
                    raise ValueError("history-only migration requires explicit approval")
            except (OSError, ValueError, KeyError, TypeError) as error:
                raise SessionStorageError(f"Cannot migrate legacy context: {error}") from error
            data = {
                "format_version": 1,
                "session_id": self.session_id,
                "context_version": 0,
                "items": items,
                "routed_items": [item for item in records if self._is_injected(item)],
                "migration_source": source,
            }
            if fallback_reason is not None:
                data["migration_fallback_reason"] = fallback_reason
            self._write_context_snapshot(data)
        if fallback_reason is not None:
            logger.warning(
                "[effective-context][migration] session=%s action=rebuild_from_history "
                "source=api_history.json reason=%s items=%d legacy_snapshot=retained",
                self.session_id, fallback_reason, len(items),
            )
        return copy.deepcopy(data)

    async def migrate_legacy_context(self, *, allow_history_only: bool = False) -> dict:
        return await asyncio.to_thread(
            self.migrate_legacy_context_sync, allow_history_only=allow_history_only,
        )

    def _read_session_data(self) -> list[TResponseInputItem]:
        """Read session data from file."""
        if self._uses_jsonl():
            return self._read_history_snapshot()
        if not self.session_file.exists():
            return []
        
        try:
            with open(self.session_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
                return data.get('items', [])
        except (json.JSONDecodeError, IOError):
            # Return empty list if file is corrupted or unreadable
            return []

    def _write_session_data(
        self, items: list[TResponseInputItem], *, prepended: int = 0,
        replacement_records: list[dict] | None = None,
        submission: tuple[int, str] | None = None,
    ) -> None:
        """Write session data to file and update signature snapshot."""
        if self._uses_jsonl():
            header, rows = self._read_jsonl_history()
            last_seq = header["last_seq"]
            if replacement_records is not None:
                try:
                    session_jsonl.validate_history_rows(replacement_records, last_seq)
                except ValueError as error:
                    raise SessionStorageError("Invalid checkpoint history records") from error
                rows = replacement_records
            observed_at = session_jsonl.timestamp()
            previous = {row["item_index"] + prepended: row for row in rows if row["type"] == "message"}
            retained = [row for row in rows if row["type"] != "message"]
            turn_id = session_jsonl.current_turn_id(self)
            request_id = session_jsonl.current_request_id(self)
            for index, item in enumerate(items):
                row = previous.get(index)
                if row is not None and (prepended or row["payload"] == item):
                    retained.append({**row, "item_index": index, "payload": item})
                else:
                    last_seq += 1
                    event = session_jsonl.message_event(
                        item, seq=last_seq, index=index, source="backend", observed_at=observed_at,
                    )
                    if turn_id is not None and index >= prepended and replacement_records is None:
                        event["turn_id"] = turn_id
                        if request_id is not None:
                            event["request_id"] = request_id
                    if submission is not None and index == submission[0]:
                        event["submission_id"] = submission[1]
                    retained.append(event)
            retained.sort(key=lambda row: row["seq"])
            session_jsonl.write_history(
                self.history_file, self.session_id, retained, last_seq=last_seq,
                has_context_snapshot=header["has_context_snapshot"],
            )
        else:
            self._write_legacy_history(items)

        native_items = [item for item in items if not self._is_injected(item)]
        self._write_signature_file(compute_last_item_signature(native_items), len(native_items))

    def _write_legacy_history(self, items: list[TResponseInputItem]) -> None:
        session_data = {
            'session_id': self.session_id,
            'items': items
        }
        
        # Write to temporary file first, then rename for atomic operation
        temp_file = self.session_file.with_suffix('.tmp')
        try:
            with open(temp_file, 'w', encoding='utf-8') as f:
                json.dump(session_data, f, ensure_ascii=False, indent=2)
            
            # Atomic rename
            temp_file.replace(self.session_file)
        except Exception:
            # Clean up temp file if something went wrong
            if temp_file.exists():
                temp_file.unlink()
            raise
        
    def _write_signature_file(self, signature: str, native_count: int) -> None:
        """Persist signature and native item count to a sidecar file."""
        sig_file = self.session_folder / "signature.json"
        temp_file = sig_file.with_suffix(".tmp")
        try:
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump({"signature": signature, "native_item_count": native_count}, f)
            temp_file.replace(sig_file)
        except Exception:
            if temp_file.exists():
                temp_file.unlink()
            raise

    def _read_signature_file(self) -> dict:
        """Read persisted signature from sidecar file.

        Returns:
            dict with keys 'signature' (str) and 'native_item_count' (int).
            Returns defaults if the file does not exist or is unreadable.
        """
        sig_file = self.session_folder / "signature.json"
        if not sig_file.exists():
            return {"signature": "", "native_item_count": 0}
        try:
            with open(sig_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            return {"signature": "", "native_item_count": 0}

    @property
    def last_signature(self) -> str:
        """MD5 signature of the last native item, read from disk."""
        with self._storage_guard():
            return self._read_signature_file()["signature"]

    @property
    def native_item_count(self) -> int:
        """Count of native (non-injected) items, read from disk."""
        with self._storage_guard():
            return self._read_signature_file()["native_item_count"]

    async def get_items(self, limit: int | None = None) -> list[TResponseInputItem]:
        """Retrieve authoritative context, or legacy items before preparation.

        Injected messages (from cross-session injection) are filtered out.
        Use get_all_items() to include injected messages.

        Args:
            limit: Maximum number of items to retrieve. If None, retrieves all items.
                   When specified, returns the latest N items in chronological order.

        Returns:
            List of native input items (excluding injected messages)
        """
        def _get_items_sync():
            with self._storage_guard():
                if self.context_file.exists():
                    return self._limit_items(self._read_context_snapshot()["items"], limit)
                _t_start = time.perf_counter()
                items = self._read_session_data()
                _t_read = time.perf_counter()
                # Legacy history can also contain display-only records.
                native_items = [
                    item for item in items
                    if not self._is_injected(item) and not self._is_ui_only_response(item)
                ]
                _t_filter = time.perf_counter()
                logger.debug(
                    "[PERF][file_session.get_items] raw_items=%d native_items=%d "
                    "read=%.1fms filter=%.1fms total=%.1fms",
                    len(items), len(native_items),
                    (_t_read - _t_start) * 1000,
                    (_t_filter - _t_read) * 1000,
                    (_t_filter - _t_start) * 1000,
                )
                return self._limit_items(native_items, limit)

        return await asyncio.to_thread(_get_items_sync)

    async def get_api_messages(self) -> tuple[list[TResponseInputItem] | None, int]:
        """Read the compressed API messages snapshot for this session.

        Reads ``api_messages.json``, which is the post-compaction snapshot
        persisted by ``ApiMessageTransferFilter`` immediately BEFORE each
        LLM call. Its ``last_index`` tracks the index in api_history
        (i.e. ``get_items()`` result) that was last sync'd into the snapshot.

        This is intentionally a thin reader. For the higher-level "what the
        model effectively saw plus the latest unsent turn" view, prefer
        ``get_effective_messages()``.

        Returns:
            Tuple of ``(api_messages, last_index)``:
              * ``api_messages`` — list of compressed items, or ``None`` if
                the file does not exist or is unreadable / malformed.
              * ``last_index`` — last sync'd index in api_history, ``-1`` if
                unknown or unavailable.
        """
        def _read_snapshot_unlocked() -> tuple[list[TResponseInputItem] | None, int]:
            api_messages_file = self.session_folder / "api_messages.json"
            if not api_messages_file.exists():
                return None, -1
            try:
                with open(api_messages_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
                logger.warning(
                    "read api_messages.json failed (session=%s): %s",
                    self.session_id, e,
                )
                return None, -1

            messages = data.get("api_messages") if isinstance(data, dict) else None
            if not isinstance(messages, list):
                return None, -1

            try:
                last_index = int(data.get("last_index", -1))
            except (TypeError, ValueError, OverflowError):
                last_index = -1
            return messages, last_index

        def _read_sync() -> tuple[list[TResponseInputItem] | None, int]:
            with self._storage_guard():
                return _read_snapshot_unlocked()

        return await asyncio.to_thread(_read_sync)

    async def get_effective_messages(self) -> list[TResponseInputItem]:
        """Return the "effective" message view for this session.

        Combines two on-disk artifacts produced by ``ApiMessageTransferFilter``:
          * ``api_messages.json`` — the post-compaction snapshot of what was
            actually sent to the LLM on the last call (always written BEFORE
            the call, so it lacks the most recent assistant turn).
          * ``api_history.json`` — the full conversation log; the items at
            indices > ``last_index`` are the "delta tail" that was appended
            after the last LLM call (typically the latest assistant /
            function_call / function_call_output trio).

        Resolution order:
          1. If a compressed snapshot exists → return ``snapshot + delta``.
          2. Otherwise → fall back to the raw api_history items
             (legacy / pre-compaction sessions).

        Edge cases:
          * snapshot empty → fall through to history.
          * ``last_index`` out of bounds vs current history → trust the
            snapshot only (no splice; history may have been truncated /
            reset since the snapshot was written).
          * empty delta → snapshot only.

        Injected cross-session items are filtered out (same semantics as
        ``get_items()``).

        Returns:
            Combined list of native input items, ready for downstream
            consumers (memory persistence, replay, debug views, ...).
        """
        if self.has_prepared_context:
            return await self.get_context_items()
        history_items = await self.get_items()
        snapshot, last_index = await self.get_api_messages()

        # No snapshot OR empty snapshot → raw history is the best view.
        if not snapshot:
            logger.info(
                "[effective-context][read] session=%s mode=legacy source=api_history.json items=%d "
                "reason=no_nonempty_snapshot",
                self.session_id, len(history_items),
            )
            return list(history_items)

        n_history = len(history_items)
        # Stale / invalid checkpoint → cannot safely splice.
        if last_index < 0 or last_index >= n_history:
            logger.info(
                "[effective-context][read] session=%s mode=legacy source=api_messages.json items=%d "
                "last_index=%d reason=unaligned_last_index",
                self.session_id, len(snapshot), last_index,
            )
            return list(snapshot)

        delta = history_items[last_index + 1:]
        items = list(snapshot) + list(delta)
        logger.info(
            "[effective-context][read] session=%s mode=legacy source=%s items=%d last_index=%d delta_items=%d",
            self.session_id, "api_messages.json+delta" if delta else "api_messages.json",
            len(items), last_index, len(delta),
        )
        return items

    async def get_all_items(self, limit: int | None = None) -> list[TResponseInputItem]:
        """Retrieve runtime items and the cross-session records used for routing.

        Prepared sessions return effective context followed by routing records.
        Legacy sessions return history in storage order. Use get_history_items()
        to read the full history in either format.

        Args:
            limit: Maximum number of items to retrieve. If None, retrieves all items.
                   When specified, returns the latest N items in chronological order.

        Returns:
            List of all input items including injected messages
        """
        def _get_all_items_sync():
            with self._storage_guard():
                if self.context_file.exists():
                    snapshot = self._read_context_snapshot()
                    return self._limit_items(snapshot["items"] + snapshot["routed_items"], limit)
                items = [item for item in self._read_session_data() if not self._is_ui_only_response(item)]
                return self._limit_items(items, limit)

        return await asyncio.to_thread(_get_all_items_sync)

    @staticmethod
    def _filter_invalid_tool_calls(items: list, model_name: Optional[str] = None) -> list:
        """Repair function_call items whose arguments are not valid JSON.

        Full-list scan (not tail-only): a malformed call in the middle of the
        history poisons every subsequent request just the same. This is the
        persistence-side last line of defense — ``add_items`` receives the
        runtime's raw items, which never passed through the context-filter
        chain. Repair (not removal) keeps the call/output pairing intact so
        the gateway's structural checks keep passing. No offload dir here:
        the raw payload was already saved by MalformedToolCallFilter when the
        item first flowed through the request path.

        Uses the same model scope as the request filter, including lpai-*
        and baidu-deepseek-v4.1-flash. Other models retain their raw history.
        """
        from siada.agent_hub.context_filter.malformed_tool_call_filter import (
            should_repair_tool_call_arguments,
            sanitize_malformed_tool_calls,
        )

        if not should_repair_tool_call_arguments(model_name):
            return items
        new_items, _ = sanitize_malformed_tool_calls(items, offload_dir=None)
        return new_items

    def inject_items(
        self,
        items: list[TResponseInputItem],
        source_session_id: str,
        position: str = "append",
    ) -> None:
        """Inject external messages from another session into this session's history.

        Injected messages are tagged with metadata and stored in history.
        They are invisible to the agent system (filtered out by get_items()) but can be
        retrieved via get_all_items().

        This is a synchronous method, as the injection caller may operate from a
        different process/context.

        Args:
            items: List of input items to inject
            source_session_id: The session ID that produced these messages
            position: Where to insert items - "append" (end) or "prepend" (beginning)
        """
        if not items:
            return

        with self._mutation():
            current_items = self._read_session_data()
            context = self._read_context_snapshot() if self.context_file.exists() else None
            now_iso = datetime.now().isoformat()

            tagged_items = []
            for item in items:
                # Ensure item is a dict so we can add metadata tags
                if not isinstance(item, dict):
                    item = dict(item) if hasattr(item, '__iter__') else {"content": str(item)}
                else:
                    item = dict(item)  # shallow copy to avoid mutating caller's data

                if position == "prepend":
                    seq = len(tagged_items)
                else:
                    seq = len(current_items) + len(tagged_items)

                item['_injected'] = True
                item['_source_session_id'] = source_session_id
                item['_injected_at'] = now_iso
                item['_injected_seq'] = seq
                tagged_items.append(item)

            if position == "prepend":
                merged = tagged_items + current_items
                # Re-calculate _injected_seq for all injected items based on final positions
                for i, it in enumerate(merged):
                    if self._is_injected(it):
                        it['_injected_seq'] = i
            else:
                merged = current_items + tagged_items

            if position == "prepend" and self._uses_jsonl():
                self._write_session_data(merged, prepended=len(tagged_items))
            else:
                self._write_session_data(merged)
            if context is not None:
                context["routed_items"] = [item for item in merged if self._is_injected(item)]
                context["context_version"] += 1
                self._write_context_snapshot(context)
            self._update_metadata(merged)

            # Persist inject_info so cross-session routing survives restarts.
            # Only append changes the last item; prepend leaves it unchanged.
            if position == "append" and tagged_items:
                last = tagged_items[-1]
                self._write_inject_info(
                    last.get('_source_session_id', ''),
                    last.get('content'),
                )

    def _write_inject_info(self, source_session_id: str, content: object) -> None:
        """Persist the routing marker as part of the caller's storage transaction."""
        write_json(self._inject_info_file, {"source_session_id": source_session_id, "content": content})

    def get_inject_info(self) -> Optional[tuple[str, Any]]:
        """Read pending IPC injection metadata from inject_info.json.

        Semantics: when present, the current session has a pending IPC
        injection and the next routing decision should route AWAY from it.

        Returns (source_session_id, content) if a valid inject_info file
        exists; None otherwise. A half-written / corrupt file is treated
        as "no pending info" and silently self-heals by being overwritten
        on the next successful write.
        """
        with self._storage_guard():
            return self._read_inject_info()

    def _read_inject_info(self) -> Optional[tuple[str, Any]]:
        if not self._inject_info_file.exists():
            return None
        try:
            with open(self._inject_info_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            source_session_id = data.get("source_session_id") if isinstance(data, dict) else None
            if not isinstance(source_session_id, str) or not source_session_id:
                return None
            return source_session_id, data.get("content")
        except Exception as e:
            logger.warning(
                "read inject_info failed (session=%s): %s",
                self.session_id, e,
            )
            return None

    def _clear_inject_info_unlocked(self) -> None:
        """Remove the marker as part of the caller's storage transaction."""
        self._inject_info_file.unlink(missing_ok=True)

    def _sync_inject_info_with_last_unlocked(self, items: list) -> None:
        """Re-sync inject_info.json with the current last item of ``items``.

        inject_info semantically means "the current tail of api_history is an
        injected IPC item".  After any mutation of api_history we must keep
        this invariant in one of two ways:

          * if the new last item is still injected → rewrite inject_info to
            reflect that item (source_session_id may have changed);
          * otherwise → clear inject_info (tail is no longer an injection).

        The caller must hold the shared storage lock.
        """
        if (
            items
            and isinstance(items[-1], dict)
            and items[-1].get("_injected") is True
        ):
            last = items[-1]
            self._write_inject_info(
                last.get("_source_session_id", ""),
                last.get("content"),
            )
        else:
            self._clear_inject_info_unlocked()


    def clear_inject_info(self) -> None:
        """Remove inject_info.json, marking any pending injection as consumed.

        Called in three situations (see module-level design note):
          1. After router has successfully routed away based on this info
             ("injection consumed").
          2. After user explicitly switches INTO this session ("acknowledged";
             prevents a stale injection from re-triggering routing on resume).
          3. After api_history has been mutated via add/pop/clear/reset
             ("data is now stale").
        """
        with self._mutation():
            self._clear_inject_info_unlocked()


    def _add_items_sync(self, items: list[TResponseInputItem]) -> None:
        if not items:
            return

        with self._mutation():
            if self.context_file.exists():
                batch = uuid4().hex
                self.append_context_items_sync(items, message_ids=[f"append:{batch}:{index}" for index in range(len(items))])
                return
            _t_start = time.perf_counter()
            current_items = self._read_session_data()
            _t_read = time.perf_counter()
            added_at = len(current_items)
            current_items.extend(items)
            current_items = FileSession._filter_invalid_tool_calls(
                current_items, model_name=self.model_name
            )
            _t_filter = time.perf_counter()
            self._write_session_data(current_items)
            self._invalidate_prepared_context()
            _t_write = time.perf_counter()
            self._update_metadata(current_items)
            _t_metadata = time.perf_counter()
            self._sync_inject_info_with_last_unlocked(current_items)
            _t_sync_inject = time.perf_counter()
            logger.debug(
                "[PERF][file_session.add_items] items=%d total_items=%d "
                "read=%.1fms filter=%.1fms write=%.1fms metadata=%.1fms "
                "sync_inject=%.1fms total=%.1fms",
                len(items), len(current_items),
                (_t_read - _t_start) * 1000,
                (_t_filter - _t_read) * 1000,
                (_t_write - _t_filter) * 1000,
                (_t_metadata - _t_write) * 1000,
                (_t_sync_inject - _t_metadata) * 1000,
                (_t_sync_inject - _t_start) * 1000,
            )
        eval_observer.notify("messages", items=items, message_seq_start=added_at)

    def add_items_sync(self, items: list[TResponseInputItem]) -> None:
        """Persist items immediately for synchronous command handlers.

        This uses the same locked, atomic session write as ``add_items`` but
        intentionally does not run the asynchronous telemetry callback.
        """
        self._add_items_sync(items)

    async def add_items(self, items: list[TResponseInputItem]) -> None:
        """Add new items to the conversation history."""
        if not items:
            return

        await asyncio.to_thread(self._add_items_sync, items)

        # Call the hook after items are added
        if self.on_items_added:
            try:
                await self.on_items_added(items)
            except Exception as e:
                # Hook errors should not affect session operations
                import logging
                logging.debug(f"Error in on_items_added hook: {e}")

    async def pop_item(self) -> TResponseInputItem | None:
        """Remove and return the most recent item from the session.

        Returns:
            The most recent item if it exists, None if the session is empty
        """
        def _pop_item_sync():
            with self._mutation():
                if self.context_file.exists():
                    raise SessionStorageError("Prepared context rewind requires an explicit checkpoint restore")
                items = self._read_session_data()
                
                if not items:
                    return None
                
                # Remove and return the last item
                popped_item = items.pop()
                self._write_session_data(items)
                self._invalidate_prepared_context()
                # After pop, a previously-hidden injected item may now be
                # the new tail — re-sync accordingly.
                self._sync_inject_info_with_last_unlocked(items)
                return popped_item

        popped = await asyncio.to_thread(_pop_item_sync)
        if popped is not None:
            eval_observer.session_rewritten(self.session_id)
        return popped

    async def clear_session(self) -> None:
        """Clear all items for this session."""
        def _clear_session_sync():
            with self._mutation():
                if self.context_file.exists():
                    context = self._read_context_snapshot()
                    context["items"] = []
                    context["routed_items"] = []
                    context["context_version"] += 1
                    context["restore_generation"] = context.get("restore_generation", 0) + 1
                    self._write_context_snapshot(context)
                if self._uses_jsonl():
                    self._write_session_data([], replacement_records=[])
                    self._history_change("clear")
                elif self.context_file.exists():
                    self._write_session_data([])
                else:
                    self.session_file.unlink(missing_ok=True)
                    self._write_signature_file("", 0)
                self._update_metadata([])
                (self.session_folder / "api_messages.json").unlink(missing_ok=True)
                # History wiped — any pending inject_info is stale.
                self._clear_inject_info_unlocked()

        await asyncio.to_thread(_clear_session_sync)
        eval_observer.session_rewritten(self.session_id)

    async def safe_reset_items(self, items: list[TResponseInputItem]) -> None:
        """Reset the conversation history to a specific set of items.

        This method replaces the entire conversation history with the provided items,
        useful for restoring from checkpoints or resetting to a known state.

        Injected messages from the current file are preserved and re-inserted at
        their original positions (using _injected_seq).

        Args:
            items: List of input items to set as the new conversation history
        """
        def _reset_items_sync():
            with self._mutation():
                if self.context_file.exists():
                    raise SessionStorageError("Prepared context reset requires explicit dual-view checkpoint data")
                # Preserve injected messages from the current file
                existing_items = self._read_session_data()
                injected_items = [
                    item for item in existing_items
                    if self._is_injected(item)
                ]

                if not injected_items:
                    if self._uses_jsonl():
                        self._write_session_data(items, replacement_records=[])
                        self._history_change("reset")
                    else:
                        self._write_session_data(items)
                    self._invalidate_prepared_context()
                    self._update_metadata(items)
                    # No injected items preserved — tail cannot be injected.
                    self._sync_inject_info_with_last_unlocked(items)
                    return

                # Re-insert injected messages at their original positions
                merged = list(items)
                for inj in sorted(injected_items, key=lambda x: x.get('_injected_seq', len(merged))):
                    seq = inj.get('_injected_seq', len(merged))
                    insert_pos = max(0, min(seq, len(merged)))
                    merged.insert(insert_pos, inj)

                if self._uses_jsonl():
                    self._write_session_data(merged, replacement_records=[])
                    self._history_change("reset")
                else:
                    self._write_session_data(merged)
                self._invalidate_prepared_context()
                self._update_metadata(merged)
                # Re-sync with the new tail — if an injected item ended up
                # at the end after re-insertion, inject_info is refreshed
                # to match it; otherwise it is cleared.
                self._sync_inject_info_with_last_unlocked(merged)

        await asyncio.to_thread(_reset_items_sync)
        eval_observer.session_rewritten(self.session_id)
        
        # Call the hook after items are reset
        if self.on_items_added:
            try:
                await self.on_items_added(items)
            except Exception as e:
                # Hook errors should not affect session operations
                import logging
                logging.debug(f"Error in on_items_added hook: {e}")
