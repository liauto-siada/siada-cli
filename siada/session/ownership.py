"""Session ownership management for concurrent access control.

Ensures that a session can only be actively used by one channel at a time:
- If one channel is running a task, another channel cannot access the session
- E.g. CLI vs Lark, CLI vs another CLI instance, Lark vs CLI

Ownership is tracked via `active_owner` field in session metadata.json:
- "lark": Lark agent task is in progress
- "cli": CLI has resumed this session
- None/missing: session is idle, can be claimed by either side
"""

import asyncio
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Optional

import psutil
from filelock import FileLock
from siada.foundation.logging import logger
from siada.services.session_storage import recover_transaction, session_storage_lock



class SessionOwner(str, Enum):
    """Who currently owns/controls the session."""
    LARK = "lark"
    CLI = "cli"
    DESKTOP = "desktop"


class OwnershipError(Exception):
    """Raised when ownership conflict prevents an operation."""
    def __init__(self, message: str, current_owner: Optional[str] = None):
        super().__init__(message)
        self.current_owner = current_owner


class SessionOwnershipManager:
    """Manages session ownership via metadata.json on disk.
    
    Thread/process-safe: uses file locks for atomic read-check-write operations.
    """

    FIELD_ACTIVE_OWNER = "active_owner"
    FIELD_SESSION_SOURCE = "session_source"

    @staticmethod
    def _get_lock(session_dir: Path) -> FileLock:
        """Get a file lock for the session directory."""
        return session_storage_lock(session_dir)

    @staticmethod
    def _get_metadata_path(session_dir: Path) -> Path:
        return session_dir / "metadata.json"

    @staticmethod
    def _read_metadata(metadata_path: Path) -> dict:
        if not metadata_path.exists():
            return {}
        try:
            with open(metadata_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            return {}

    @staticmethod
    def _write_metadata(metadata_path: Path, metadata: dict) -> None:
        temp_file = metadata_path.with_suffix('.tmp')
        try:
            with open(temp_file, 'w', encoding='utf-8') as f:
                json.dump(metadata, f, ensure_ascii=False, indent=2)
            temp_file.replace(metadata_path)
        except Exception:
            if temp_file.exists():
                temp_file.unlink()
            raise

    @classmethod
    def get_active_owner(cls, session_dir: Path) -> Optional[str]:
        """Get the current active owner of a session."""
        with cls._get_lock(session_dir):
            recover_transaction(session_dir)
            metadata_path = cls._get_metadata_path(session_dir)
            metadata = cls._read_metadata(metadata_path)
            return metadata.get(cls.FIELD_ACTIVE_OWNER)

    @classmethod
    def set_active_owner(cls, session_dir: Path, owner: Optional[SessionOwner]) -> None:
        """Set the active owner of a session. Pass None to release ownership."""
        with cls._get_lock(session_dir):
            recover_transaction(session_dir)
            metadata_path = cls._get_metadata_path(session_dir)
            metadata = cls._read_metadata(metadata_path)
            if owner is None:
                metadata.pop(cls.FIELD_ACTIVE_OWNER, None)
            else:
                metadata[cls.FIELD_ACTIVE_OWNER] = owner.value
            cls._write_metadata(metadata_path, metadata)
        logger.debug(f"Session ownership set to {owner} for {session_dir.name}")

    @classmethod
    def set_session_source(cls, session_dir: Path, source: SessionOwner) -> None:
        """Record the original source that created this session."""
        with cls._get_lock(session_dir):
            recover_transaction(session_dir)
            metadata_path = cls._get_metadata_path(session_dir)
            metadata = cls._read_metadata(metadata_path)
            metadata[cls.FIELD_SESSION_SOURCE] = source.value
            cls._write_metadata(metadata_path, metadata)

    @classmethod
    def _update_turn_activity(cls, session_dir: Path, update: Callable[[dict], bool]) -> None:
        """Publish sidebar activity without changing the history timestamps."""
        try:
            if not session_dir.is_dir():
                return
            with cls._get_lock(session_dir):
                recover_transaction(session_dir)
                path = cls._get_metadata_path(session_dir)
                metadata = cls._read_metadata(path)
                if metadata and update(metadata):
                    cls._write_metadata(path, metadata)
        except Exception:
            logger.warning("Could not record activity for session %s", session_dir.name, exc_info=True)

    @classmethod
    def record_desktop_prompt(cls, session_dir: Path) -> None:
        def record(metadata):
            metadata["last_prompt"] = {"at": datetime.now().astimezone().isoformat()}
            return True

        cls._update_turn_activity(session_dir, record)

    @classmethod
    @contextmanager
    def track_cli_turn(cls, session_dir: Path | None, turn_id: str) -> Iterator[dict[str, str]]:
        """Expose a terminal turn to other processes for the duration of execution."""
        activity = {"status": "completed"}
        if session_dir is None:
            yield activity
            return

        def start(metadata):
            process = psutil.Process()
            metadata.setdefault(cls.FIELD_SESSION_SOURCE, SessionOwner.CLI.value)
            metadata["last_prompt"] = {
                "at": datetime.now().astimezone().isoformat(),
                "id": turn_id,
                "status": "running",
                "pid": process.pid,
                "process_started_at": process.create_time(),
            }
            return True

        def finish(metadata):
            record = metadata.get("last_prompt") or {}
            if record.get("id") != turn_id:
                return False
            metadata["last_prompt"] = {"at": record["at"], "status": activity["status"]}
            return True

        cls._update_turn_activity(session_dir, start)
        try:
            yield activity
        except (KeyboardInterrupt, asyncio.CancelledError):
            activity["status"] = "cancelled"
            raise
        except Exception:
            activity["status"] = "failed"
            raise
        finally:
            cls._update_turn_activity(session_dir, finish)

    @classmethod
    def acquire_ownership(
        cls, session_dir: Path, requester: SessionOwner
    ) -> None:
        """Try to acquire ownership. Raises OwnershipError if already owned by another.
        
        Rules:
        - If no active_owner or same owner: grant
        - If different owner and requester is NOT lark (i.e. agenthub/CLI):
          perform secondary verification via daemon IPC to detect stale locks
        - If different owner and requester IS lark: reject immediately
        
        Secondary verification (agenthub only):
        1. If daemon IPC is unreachable → daemon is dead → stale lock → force acquire
        2. If daemon alive but session NOT in _active_sessions → stale → force acquire
        3. If daemon alive AND session IS active → genuine conflict → raise OwnershipError
        
        Uses file lock to prevent TOCTOU race between CLI and Lark.
        """
        lock = cls._get_lock(session_dir)
        with lock:
            current = cls.get_active_owner(session_dir)
            if current is not None and current != requester.value:
                # Only agenthub (non-lark) requesters get stale ownership recovery
                if requester != SessionOwner.LARK and cls._is_ownership_stale(
                    session_dir, current
                ):
                    logger.info(
                        "Stale ownership detected: '%s' owns session %s but is no "
                        "longer active. Force-acquiring for '%s'.",
                        current, session_dir.name, requester.value,
                    )
                else:
                    raise OwnershipError(
                        f"Session is currently owned by '{current}', "
                        f"cannot be claimed by '{requester.value}'",
                        current_owner=current,
                    )
            cls.set_active_owner(session_dir, requester)

    @classmethod
    def _is_ownership_stale(cls, session_dir: Path, current_owner: str) -> bool:
        """Check whether the current ownership is stale via daemon IPC.

        Verification logic:
        - Connect to daemon IPC and ask if the session is actively controlled
        - If IPC is unreachable: daemon is dead → ownership is stale
        - If daemon responds but session is not in _active_sessions → stale
        - If daemon responds and session IS active → not stale

        Returns:
            True if ownership is stale and can be safely overridden.
        """
        session_id = session_dir.name
        try:
            from siada.foundation.ipc_client import DaemonIPCClient

            with DaemonIPCClient(timeout=2.0) as client:
                if not client.is_connected:
                    # Daemon IPC unreachable → daemon is dead → stale
                    logger.info(
                        "Daemon IPC unreachable, ownership by '%s' is stale "
                        "for session %s",
                        current_owner, session_id,
                    )
                    return True

                result = client.is_session_active(session_id)
                if result is None:
                    # IPC call failed → treat as stale to be safe
                    logger.info(
                        "IPC is_session_active returned None for session %s, "
                        "treating ownership by '%s' as stale",
                        session_id, current_owner,
                    )
                    return True

                session_active = result.get("session_active", False)
                if not session_active:
                    # Daemon alive but NOT actively controlling this session → stale
                    logger.info(
                        "Daemon alive but session %s not in active_entries, "
                        "ownership by '%s' is stale",
                        session_id, current_owner,
                    )
                    return True

                # Daemon alive AND actively controlling this session → genuine
                logger.info(
                    "Session %s is actively controlled by '%s' (confirmed via IPC)",
                    session_id, current_owner,
                )
                return False

        except Exception as e:
            # Any unexpected error → treat as stale to prevent lock-out
            logger.warning(
                "Error verifying ownership for session %s: %s. "
                "Treating as stale to prevent lock-out.",
                session_id, e,
            )
            return True

    @classmethod
    def release_ownership(cls, session_dir: Path, owner: SessionOwner) -> None:
        """Release ownership only if current owner matches.
        
        Uses file lock to prevent race with concurrent acquire.
        """
        lock = cls._get_lock(session_dir)
        with lock:
            current = cls.get_active_owner(session_dir)
            if current == owner.value:
                cls.set_active_owner(session_dir, None)
            else:
                logger.debug(
                    f"Skip release: current owner is '{current}', "
                    f"requested release by '{owner.value}'"
                )

    @classmethod
    def is_im_session(cls, session_dir_or_session) -> bool:
        """Check if a session was created by IM (Lark) by reading session_source from metadata.

        Args:
            session_dir_or_session: Either a Path to session directory, or a RunningSession object.
                For RunningSession, extracts session_folder from openai_session automatically.

        Returns:
            True if the session was created by IM (Lark), False otherwise.
        """
        from siada.session.session_models import RunningSession
        if isinstance(session_dir_or_session, RunningSession):
            openai_session = session_dir_or_session.openai_session
            if openai_session and hasattr(openai_session, 'session_folder'):
                session_dir_or_session = openai_session.session_folder
            else:
                return False

        metadata_path = cls._get_metadata_path(session_dir_or_session)
        metadata = cls._read_metadata(metadata_path)
        return metadata.get(cls.FIELD_SESSION_SOURCE) == SessionOwner.LARK.value

    @classmethod
    @contextmanager
    def owned_turn(cls, session_dir: Optional[Path], owner: SessionOwner):
        """Context manager that holds ownership for the duration of a turn.

        Applies to all sessions to prevent concurrent access from different
        channels. If session_dir is None, this is a no-op passthrough.

        Raises OwnershipError if the session is owned by another channel.
        """
        if session_dir is None:
            yield
            return
        cls.acquire_ownership(session_dir, owner)
        try:
            yield
        finally:
            cls.release_ownership(session_dir, owner)

    @classmethod
    def release_all_by_owner(cls, sessions_base: Path, owner: SessionOwner) -> int:
        """Release ownership for ALL sessions owned by the given owner under sessions_base.

        Useful for process shutdown cleanup: ensures no stale locks remain
        when a daemon or CLI process is killed.

        Returns the number of sessions released.
        """
        released = 0
        if not sessions_base.exists():
            return released
        for session_dir in sessions_base.iterdir():
            if not session_dir.is_dir():
                continue
            metadata_path = cls._get_metadata_path(session_dir)
            if not metadata_path.exists():
                continue
            try:
                current = cls.get_active_owner(session_dir)
                if current == owner.value:
                    cls.release_ownership(session_dir, owner)
                    released += 1
                    logger.info(
                        f"Released stale {owner.value} ownership for session {session_dir.name}"
                    )
            except Exception as e:
                logger.debug(f"Error releasing ownership for {session_dir.name}: {e}")
        return released

    @classmethod
    def get_session_dir_from_sessions_base(
        cls, sessions_base: Path, session_id: str
    ) -> Path:
        """Helper to construct session directory path."""
        return sessions_base / session_id
