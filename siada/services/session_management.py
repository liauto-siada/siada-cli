"""
Session management service.
Responsible for listing, loading, and deleting sessions.
"""

import json
import os
import tempfile
from pathlib import Path
from typing import List, Optional
from dataclasses import dataclass
from datetime import datetime

import psutil
from filelock import FileLock, Timeout

from siada.utils import DirectoryUtils
from siada.foundation.logging import logger
from siada.services import session_jsonl
from siada.services.session_storage import (
    SessionStorageError,
    recover_transaction,
    session_storage_lock,
    storage_transaction,
    sync_directory,
    write_json,
)


@dataclass
class SessionInfo:
    """Summary information for a session."""
    session_id: str
    session_path: Path
    created_at: str
    last_updated: str
    message_count: int
    first_user_message: str
    project_root: str  # Project root path
    project_name: str  # Project name
    model_name: Optional[str] = None
    index: int = 0  # Display index (sorted by time)
    session_source: str | None = None
    is_empty: bool = False
    title: Optional[str] = None
    last_prompt: dict | None = None
    active_owner: str | None = None


@dataclass
class SessionData:
    """Complete session data."""
    session_id: str
    items: List[dict]  # items in api_history.json
    metadata: dict
    api_messages: Optional[List[dict]] = None  # compressed messages in api_messages.json
    api_messages_tokens: Optional[int] = None  # tokens_count at save time, restored to usage on resume
    last_index: int = -1  # last_index for incremental update tracking
    last_signature: str = ""  # last_signature for incremental update tracking
    session_path: Optional[Path] = None  # Session directory path
    project_root: Optional[str] = None  # Project root path that the session belongs to
    context_snapshot: Optional[dict] = None  # Explicit versioned runtime context, including empty views
    runtime_state: Optional[dict] = None


class SessionManager:
    """Session manager."""

    def __init__(self, project_root: str):
        """
        Initialize the session manager.

        Args:
            project_root: Project root directory
        """
        self.project_root = project_root
        self.sessions_dir = Path(DirectoryUtils.get_global_sessions_dir(project_root))
        self.project_name = Path(project_root).name  # Get project name from path
    
    def list_sessions(self, scope: str = 'current') -> List[SessionInfo]:
        """
        List available sessions.

        Args:
            scope: 'current' to list only current project sessions,
                   'all' to list sessions across all projects

        Returns:
            List of session info sorted by time (oldest first, newest has the highest index)
        """
        if scope == 'all':
            return self._list_all_projects_sessions()
        else:
            return self._list_current_project_sessions()
    
    def _list_current_project_sessions(self) -> List[SessionInfo]:
        """List sessions for the current project."""
        sessions = []
        
        if not self.sessions_dir.exists():
            return sessions
        
        # Iterate over all session directories
        for session_dir in self.sessions_dir.iterdir():
            if not session_dir.is_dir():
                continue
            
            session_id = session_dir.name
            api_history_file = session_dir / "api_history.json"
            metadata_file = session_dir / "metadata.json"
            
            # At least api_history.json is required
            if not api_history_file.exists() and not (session_dir / session_jsonl.HISTORY_JSONL).exists():
                continue
            
            try:
                # Read metadata
                if metadata_file.exists():
                    with open(metadata_file, 'r', encoding='utf-8') as f:
                        metadata = json.load(f)
                    if metadata.get("history_format") == "jsonl" and not (session_dir / session_jsonl.HISTORY_JSONL).exists():
                        continue
                else:
                    # If no metadata file, extract from api_history.json
                    metadata = self._extract_metadata_from_history(
                        session_id, self._read_list_history(api_history_file, session_id),
                    )
                
                session_info = SessionInfo(
                    session_id=session_id,
                    session_path=session_dir,
                    created_at=metadata.get('created_at', ''),
                    last_updated=metadata.get('last_updated', ''),
                    message_count=metadata.get('message_count', 0),
                    first_user_message=self._session_title(metadata, api_history_file, session_id),
                    project_root=self.project_root,
                    project_name=self.project_name,
                    model_name=metadata.get('model_name'),
                    session_source=metadata.get("session_source"),
                    # Match the CLI /resume browser before substituting a title.
                    is_empty=not (metadata.get("message_count") or metadata.get("first_user_message")),
                    title=self._listed_title(metadata),
                    last_prompt=metadata.get("last_prompt"),
                    active_owner=metadata.get("active_owner"),
                )
                sessions.append(session_info)
                
            except Exception as e:
                logger.warning(f"Failed to load session {session_id}: {e}")
                continue
        
        # Sort by creation time
        sessions.sort(key=lambda s: s.created_at)
        
        # Assign index numbers (1-based)
        for idx, session in enumerate(sessions, 1):
            session.index = idx
        
        logger.info(f"Found {len(sessions)} sessions in {self.sessions_dir}")
        return sessions
    
    def _list_all_projects_sessions(self) -> List[SessionInfo]:
        """List sessions across all projects."""
        all_sessions = []
        global_temp_dir = Path(DirectoryUtils.get_global_temp_dir())
        
        if not global_temp_dir.exists():
            return all_sessions
        
        # Iterate over all project hash directories
        for project_dir in global_temp_dir.iterdir():
            if not project_dir.is_dir():
                continue
            
            sessions_dir = project_dir / "sessions"
            if not sessions_dir.exists():
                continue
            
            # Load project metadata
            project_metadata = self._load_project_metadata(project_dir)
            project_root = project_metadata.get('project_root', 'Unknown')
            project_name = project_metadata.get('project_name', Path(project_root).name if project_root != 'Unknown' else 'Unknown')
            
            # Iterate over all sessions for this project
            for session_dir in sessions_dir.iterdir():
                if not session_dir.is_dir():
                    continue
                
                session_id = session_dir.name
                api_history_file = session_dir / "api_history.json"
                metadata_file = session_dir / "metadata.json"
                
                if not api_history_file.exists() and not (session_dir / session_jsonl.HISTORY_JSONL).exists():
                    continue
                
                try:
                    # Read metadata
                    if metadata_file.exists():
                        with open(metadata_file, 'r', encoding='utf-8') as f:
                            metadata = json.load(f)
                        if metadata.get("history_format") == "jsonl" and not (session_dir / session_jsonl.HISTORY_JSONL).exists():
                            continue
                    else:
                        metadata = self._extract_metadata_from_history(
                            session_id, self._read_list_history(api_history_file, session_id),
                            session_dir=session_dir,
                        )
                    
                    session_info = SessionInfo(
                        session_id=session_id,
                        session_path=session_dir,
                        created_at=metadata.get('created_at', ''),
                        last_updated=metadata.get('last_updated', ''),
                        message_count=metadata.get('message_count', 0),
                        first_user_message=self._session_title(metadata, api_history_file, session_id),
                        project_root=project_root,
                        project_name=project_name,
                        model_name=metadata.get('model_name'),
                        session_source=metadata.get("session_source"),
                        is_empty=not (metadata.get("message_count") or metadata.get("first_user_message")),
                        title=self._listed_title(metadata),
                        last_prompt=metadata.get("last_prompt"),
                        active_owner=metadata.get("active_owner"),
                    )
                    all_sessions.append(session_info)
                    
                except Exception as e:
                    logger.warning(f"Failed to load session {session_id} from {project_name}: {e}")
                    continue
        
        # Sort by creation time
        all_sessions.sort(key=lambda s: s.created_at)
        
        # Assign index numbers (1-based)
        for idx, session in enumerate(all_sessions, 1):
            session.index = idx
        
        logger.debug("Found %d sessions across all projects", len(all_sessions))
        return all_sessions
    
    def find_session(self, identifier: str, scope: str = 'all') -> Optional[SessionInfo]:
        """
        Find a specific session.

        Args:
            identifier: Session identifier ("latest", an index number, or a session_id)
            scope: 'current' to search only the current project,
                   'all' to search across all projects

        Returns:
            Matching session info, or None if not found
        """
        # First search in current project
        sessions = self.list_sessions(scope='current')
        
        if not sessions:
            sessions = []
        
        # Handle "latest"
        if identifier.lower() == 'latest':
            # Skip empty placeholder sessions: every process eagerly creates a
            # session directory at startup, so the process doing the resume (and
            # any aborted run) leaves behind a newer 0-message session that would
            # otherwise win "latest" and resume an empty history — losing the
            # conversation and forcing a full refresh on the next LLM call.
            for session in reversed(sessions):
                if session.message_count > 0:
                    return session
            return sessions[-1] if sessions else None
        
        # Try as index number
        try:
            index = int(identifier)
            if 1 <= index <= len(sessions):
                return sessions[index - 1]
        except ValueError:
            pass
        
        # Try as session_id (in current project)
        for session in sessions:
            if session.session_id == identifier or session.session_id.startswith(identifier):
                return session
        
        # If not found in current project and scope='all', search in all projects
        if scope == 'all':
            all_sessions = self.list_sessions(scope='all')
            for session in all_sessions:
                if session.session_id == identifier or session.session_id.startswith(identifier):
                    return session
        
        return None
    
    def load_session(self, session_id: str, session_path: Optional[Path] = None) -> SessionData:
        """
        Load complete session data.

        Args:
            session_id: Session ID
            session_path: Session directory path (optional; used directly if provided,
                          otherwise the current project directory is searched)

        Returns:
            Complete session data

        Raises:
            FileNotFoundError: Session does not exist
        """
        if session_path:
            session_dir = session_path
        else:
            session_dir = self.sessions_dir / session_id

        if not session_dir.exists():
            raise FileNotFoundError(f"Session not found: {session_id}")
        with session_storage_lock(session_dir):
            recover_transaction(session_dir)
            return self._load_session_data(session_id, session_dir)

    @staticmethod
    def _read_list_history(legacy_path: Path, session_id: str) -> list[dict]:
        jsonl_path = legacy_path.with_name(session_jsonl.HISTORY_JSONL)
        if jsonl_path.exists() or legacy_path.with_name(session_jsonl.CONTEXT_JSONL).exists():
            _, rows = session_jsonl.read_history(jsonl_path, session_id)
            return session_jsonl.history_items(rows)
        return json.loads(legacy_path.read_bytes()).get("items", [])

    @staticmethod
    def _listed_title(metadata: dict) -> str | None:
        for key in ("custom_name", "title"):
            value = metadata.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    def _load_session_data(self, session_id: str, session_dir: Path) -> SessionData:
        """Load display history and validate prepared runtime data under one lock."""
        
        if not session_dir.exists():
            raise FileNotFoundError(f"Session not found: {session_id}")
        
        api_history_file = session_dir / "api_history.json"
        metadata_file = session_dir / "metadata.json"
        api_messages_file = session_dir / "api_messages.json"
        
        try:
            from siada.services.file_session import FileSession

            store = FileSession.from_file(api_history_file)
            if store.session_file.suffix == ".jsonl":
                items = store.get_history_items_sync()
            else:
                items = json.loads(api_history_file.read_bytes()).get("items", [])
            
            # Load metadata
            if metadata_file.exists():
                with open(metadata_file, 'r', encoding='utf-8') as f:
                    metadata = json.load(f)
            else:
                metadata = self._extract_metadata_from_history(
                    session_id, 
                    items,
                )
            
            # Validate versioned context before exposing any restore data.
            context_snapshot = None
            if store.has_prepared_context:
                context_snapshot = store.get_context_snapshot_sync()

            # Legacy snapshots must not override or invalidate prepared context.
            from siada.services.session_runtime_state import load_state

            runtime_state = load_state(session_dir, session_id)
            api_messages = None
            api_messages_tokens = None
            api_messages_data = {}
            if context_snapshot is None and api_messages_file.exists():
                with open(api_messages_file, 'r', encoding='utf-8') as f:
                    api_messages_data = json.load(f)
                    api_messages = api_messages_data.get('api_messages', [])
                    api_messages_tokens = api_messages_data.get('tokens_count') or None

            session_data = SessionData(
                session_id=session_id,
                items=items,
                metadata=metadata,
                api_messages=api_messages,
                api_messages_tokens=api_messages_tokens,
                last_index=api_messages_data.get('last_index', -1),
                last_signature=api_messages_data.get('last_signature', ''),
                session_path=session_dir,
                context_snapshot=context_snapshot,
                runtime_state=runtime_state,
                project_root=metadata.get("project_root") or self.project_root,
            )
            
            logger.info(f"Loaded session {session_id} with {len(session_data.items)} items")
            return session_data
            
        except Exception as e:
            logger.error(f"Failed to load session {session_id}: {e}")
            raise
    
    def fork_session(self, session_id: str, session_path: Optional[Path] = None) -> SessionData:
        """Publish an independent, validated snapshot of a saved session.

        Preserve message identities within the new session, including admission
        receipts for compacted items. Copy only durable conversation state;
        process ownership, IPC injections and live sub-agent handles stay with
        the source. Readers cannot discover the new session until it is complete.
        """
        from siada.foundation.id_generator import generate_session_id

        if not session_id or Path(session_id).name != session_id or session_id in (".", ".."):
            raise ValueError("Invalid source session ID")
        source_path = session_path or self.sessions_dir / session_id
        if not source_path.is_dir():
            raise FileNotFoundError(f"Session not found: {session_id}")
        with session_storage_lock(source_path):
            recover_transaction(source_path)
            source = self._load_session_data(session_id, source_path)
            origin = source.project_root
            if origin and origin != "Unknown" and Path(origin).resolve() != Path(self.project_root).resolve():
                raise ValueError(f"Session belongs to workspace: {origin}")
            names = ["runtime_state.json", "goal.json"]
            payloads = {"api_history.json": {"session_id": session_id, "items": source.items}}
            if source.context_snapshot is not None:
                payloads["api_message.json"] = source.context_snapshot
            else:
                names.append("api_messages.json")
            source_is_jsonl = source.metadata.get("history_format") == "jsonl" or (
                source_path / session_jsonl.HISTORY_JSONL
            ).exists()
            if source_is_jsonl:
                history_header, history_rows = session_jsonl.read_history(
                    source_path / session_jsonl.HISTORY_JSONL, session_id,
                )
                anchors = {row["event_id"]: row.get("turn_id") for row in history_rows if row["type"] == "message"}
                fork_rows = [
                    row for row in history_rows if row["type"] == "message" or (
                        row["type"] == "goal.verification.finished"
                        and row.get("turn_id") is not None
                        and anchors.get(row["payload"].get("after_event_id")) == row["turn_id"]
                    )
                ]
            for name in names:
                path = source_path / name
                if not path.exists():
                    continue
                data = json.loads(path.read_bytes())
                if not isinstance(data, dict):
                    raise SessionStorageError(f"Invalid session file: {name}")
                if name != "goal.json" and data.get("session_id", session_id) != session_id:
                    raise SessionStorageError(f"Session identity mismatch: {name}")
                payloads[name] = data

        new_id = generate_session_id()
        now = datetime.now().isoformat()
        metadata = self._extract_metadata_from_history(new_id, source.items)
        metadata.update(
            session_id=new_id, created_at=now, last_updated=now,
            project_root=self.project_root, parent_session_id=session_id,
            message_count=sum(1 for item in source.items if not item.get("_injected")),
        )
        for key in ("title", "model_name", "reasoning_effort", "user_reasoning_effort"):
            if key in source.metadata:
                metadata[key] = source.metadata[key]
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        destination = self.sessions_dir / new_id
        with tempfile.TemporaryDirectory(prefix=".session-fork-", dir=self.sessions_dir.parent) as temporary:
            staged = Path(temporary) / new_id
            staged.mkdir()
            for name, data in payloads.items():
                if name != "goal.json":
                    data["session_id"] = new_id
                write_json(staged / name, data)
            write_json(staged / "metadata.json", metadata)
            from siada.services.session_signature import compute_last_item_signature

            native_items = [item for item in source.items if not item.get("_injected")]
            write_json(staged / "signature.json", {
                "signature": compute_last_item_signature(native_items),
                "native_item_count": len(native_items),
            })
            # Migrate only the copy so legacy resume cannot discard a summary
            # or reset its boundary before the fork's first model request.
            from siada.services.file_session import FileSession

            store = FileSession.from_file(staged / "api_history.json")
            snapshot = store.migrate_legacy_context_sync(allow_history_only=True)
            if source_is_jsonl:
                session_jsonl.write_history(
                    staged / session_jsonl.HISTORY_JSONL, new_id, fork_rows,
                    last_seq=history_header["last_seq"], has_context_snapshot=True,
                )
                session_jsonl.write_context(staged / session_jsonl.CONTEXT_JSONL, new_id, snapshot)
                metadata = json.loads((staged / "metadata.json").read_bytes())
                metadata["history_format"] = "jsonl"
                write_json(staged / "metadata.json", metadata)
            result = self.load_session(new_id, staged)
            # Validate legacy goal storage as well as versioned runtime state.
            if "goal.json" in payloads:
                from siada.services.goal.models import Goal

                Goal.model_validate(payloads["goal.json"])
            if destination.exists():
                raise FileExistsError(f"Session already exists: {new_id}")
            os.rename(staged, destination)
            sync_directory(self.sessions_dir)
        result.session_path = destination
        return result

    @staticmethod
    def resolve_session_path(workspace: str, session_id: str) -> Path:
        """
        Resolve the on-disk session directory path for a given workspace + session id.

        Centralizes the "<global sessions dir>/<session_id>" convention so callers
        don't have to repeat the path assembly and Path import.
        """
        return Path(DirectoryUtils.get_global_sessions_dir(workspace)) / session_id

    @staticmethod
    def resolve_api_messages_file(workspace: str, session_id: str) -> Path:
        """Resolve the api_messages.json path for a given workspace + session id."""
        return SessionManager.resolve_session_path(workspace, session_id) / "api_messages.json"

    @staticmethod
    def sync_api_messages(
        session_path: Path,
        session_id: str,
        api_messages: List[dict],
        tokens_count: int = 0,
        last_index: int = -1,
        last_signature: str = "",
    ) -> None:
        """
        Write (overwrite) api_messages.json with the provided real API messages and tracking info.

        Used after checkpoint undo/restore to persist the restored in-memory state to disk.

        Args:
            session_path: Path to the session directory
            session_id: Session ID (written into the JSON payload)
            api_messages: List of real API message dicts to persist
            tokens_count: Token count at the time of this save
            last_index: Last processed message index for incremental tracking
            last_signature: Last processed message signature for incremental tracking
        """
        api_messages_file = session_path / "api_messages.json"
        api_messages_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            with storage_transaction(session_path, ("api_messages.json", "api_message.json")):
                if (session_path / "api_message.json").exists() or (session_path / session_jsonl.CONTEXT_JSONL).exists():
                    raise SessionStorageError("Prepared context rejects legacy snapshot writes")
                with open(api_messages_file, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "session_id": session_id,
                            "tokens_count": tokens_count,
                            "last_index": last_index,
                            "last_signature": last_signature,
                            "api_messages": api_messages,
                        },
                        f,
                        ensure_ascii=False,
                        indent=4,
                    )
            logger.info(f"Synced api_messages.json for session {session_id}")
        except OSError as e:
            logger.error(f"Failed to sync api_messages.json for session {session_id}: {e}")
            raise

    @staticmethod
    def update_api_messages_tracking(session_path: Path, last_index: int, last_signature: str) -> None:
        """Update last_index and last_signature in api_messages.json"""
        api_messages_file = session_path / "api_messages.json"
        if not api_messages_file.exists():
            return
        try:
            with storage_transaction(session_path, ("api_messages.json", "api_message.json")):
                if (session_path / "api_message.json").exists() or (session_path / session_jsonl.CONTEXT_JSONL).exists():
                    raise SessionStorageError("Prepared context rejects legacy snapshot tracking writes")
                with open(api_messages_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                data['last_index'] = last_index
                data['last_signature'] = last_signature
                with open(api_messages_file, 'w', encoding='utf-8') as f:
                    json.dump(data, f, ensure_ascii=False)
            logger.info(f"Updated api_messages.json: last_index={last_index}")
        except SessionStorageError:
            raise
        except Exception as e:
            logger.warning(f"Failed to update api_messages.json: {e}")

    def delete_session(self, session_id: str) -> None:
        """
        Delete a session.

        Args:
            session_id: Session ID
        """
        session_dir = self.sessions_dir / session_id
        
        if not session_dir.exists():
            logger.warning(f"Session directory not found: {session_dir}")
            return
        
        try:
            import shutil
            shutil.rmtree(session_dir)
            from siada.foundation import eval_observer
            eval_observer.close_session(session_id)
            logger.info(f"Deleted session: {session_id}")
        except Exception as e:
            logger.error(f"Failed to delete session {session_id}: {e}")
            raise
    
    def _load_project_metadata(self, project_dir: Path) -> dict:
        """
        Load project metadata.

        Args:
            project_dir: Project directory (hash directory)

        Returns:
            Project metadata dict
        """
        metadata_file = project_dir / "project_metadata.json"
        
        if metadata_file.exists():
            try:
                with open(metadata_file, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception as e:
                logger.warning(f"Failed to load project metadata from {metadata_file}: {e}")
        
        # Return default value
        return {
            'project_root': 'Unknown',
            'project_name': 'Unknown',
            'created_at': datetime.now().isoformat()
        }
    
    def _save_project_metadata(self, project_dir: Path, project_root: str) -> None:
        """
        Save project metadata.

        Args:
            project_dir: Project directory (hash directory)
            project_root: Project root path
        """
        metadata_file = project_dir / "project_metadata.json"
        
        metadata = {
            'project_root': project_root,
            'project_name': Path(project_root).name,
            'created_at': datetime.now().isoformat(),
            'last_accessed': datetime.now().isoformat()
        }
        
        try:
            with open(metadata_file, 'w', encoding='utf-8') as f:
                json.dump(metadata, f, indent=2, ensure_ascii=False)
            logger.debug(f"Saved project metadata to {metadata_file}")
        except Exception as e:
            logger.warning(f"Failed to save project metadata to {metadata_file}: {e}")
    
    def _strip_task_tags(self, text: str) -> str:
        """Strip the <task>...</task> wrapper added by the agent, as well as
        the <user_input>...</user_input> tag added at every user input entry
        point (TUI, Feishu) — see
        ``siada.services.memory.holographic.marker.wrap_user_input``.
        """
        import re

        from siada.services.memory.holographic.marker import strip_user_input
        text = re.sub(r'^\s*<task>\s*', '', text)
        text = re.sub(r'\s*</task>.*$', '', text, flags=re.DOTALL)
        return strip_user_input(text.strip()).strip()

    def _session_title(self, metadata: dict, history_path: Path, session_id: str) -> str:
        from siada.support.message_classifier import (
            first_session_user_text,
            strip_desktop_prompt_context,
        )

        preview = self._strip_task_tags(metadata.get("first_user_message") or "Untitled Session")
        title = strip_desktop_prompt_context(preview)
        if preview and not title:
            # Only recover historical previews known to have lost user text to truncation.
            try:
                items = self._read_list_history(history_path, session_id)
                title = self._strip_task_tags(first_session_user_text(items))[:100]
            except (OSError, ValueError, SessionStorageError):
                logger.warning("Could not recover title for session %s", session_id)
        return title or "Untitled Session"

    def _extract_metadata_from_history(
        self, session_id: str, items: List[dict], *, session_dir: Path | None = None,
    ) -> dict:
        """Extract metadata from session history items."""
        from siada.support.message_classifier import first_session_user_text

        first_user_message = self._strip_task_tags(first_session_user_text(items))[:100] or "Untitled Session"
        
        # Try to get timestamp from filesystem
        session_dir = session_dir or self.sessions_dir / session_id
        if session_dir.exists():
            stat = session_dir.stat()
            created_at = datetime.fromtimestamp(stat.st_ctime).isoformat()
            last_updated = datetime.fromtimestamp(stat.st_mtime).isoformat()
        else:
            now = datetime.now().isoformat()
            created_at = now
            last_updated = now
        
        return {
            'session_id': session_id,
            'created_at': created_at,
            'last_updated': last_updated,
            'message_count': len(items),
            'first_user_message': first_user_message
        }


def _cli_turn_status(prompt: dict) -> str | None:
    status = prompt.get("status")
    if status != "running":
        return status if status in ("completed", "cancelled", "failed") else None
    try:
        process = psutil.Process(prompt["pid"])
        if process.create_time() == prompt["process_started_at"] and process.status() != psutil.STATUS_ZOMBIE:
            return "running"
    except (psutil.Error, KeyError, TypeError, ValueError):
        pass
    return "cancelled"


def _legacy_cli_turn_is_running(info: SessionInfo) -> bool:
    """Require a live runtime before trusting ownership from an older CLI."""
    if info.active_owner != "cli":
        return False
    lease_path = info.session_path / "managed_agents" / ".runtime.lease"
    if not lease_path.is_file():
        return False
    try:
        with FileLock(lease_path).acquire(timeout=0):
            return False
    except Timeout:
        return True
    except OSError:
        return False


def list_acp_sessions(cwd: str | None = None) -> list[dict]:
    """Read the saved sessions shared by the ACP and desktop history lists."""
    manager = SessionManager(cwd or str(Path.cwd()))
    infos = manager.list_sessions(scope="current" if cwd else "all")
    sessions = []
    for info in infos:
        project_root = info.project_root or ""
        if cwd and project_root and project_root != "Unknown" and (
            os.path.normpath(project_root) != os.path.normpath(cwd)
        ):
            continue
        prompt = info.last_prompt if isinstance(info.last_prompt, dict) else {}
        prompt_at = prompt.get("at")
        session_meta = {"sessionSource": info.session_source or "cli", "empty": info.is_empty}
        if _timestamp(prompt_at) != float("-inf"):
            session_meta["lastPromptAt"] = prompt_at
            session_meta["cliTurnStatus"] = _cli_turn_status(prompt)
        else:
            prompt_at = None
            if _legacy_cli_turn_is_running(info):
                session_meta["cliTurnStatus"] = "running"
        sessions.append({
            "session_id": info.session_id,
            "cwd": project_root or (cwd or ""),
            "title": info.title or (info.first_user_message[:80] if not info.is_empty else None),
            "updated_at": prompt_at or info.last_updated or info.created_at,
            "meta": {"siada": session_meta},
        })
    return sorted(sessions, key=lambda session: _timestamp(session["updated_at"]), reverse=True)


def _timestamp(value: str | None) -> float:
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError, OSError, OverflowError):
        return float("-inf")
