from dataclasses import dataclass, field
from typing import Dict, Any, List, Optional, TYPE_CHECKING
from siada.foundation.id_generator import generate_session_id

from siada.entrypoint.interaction.running_config import RunningConfig
from siada.services.cache_usage import CacheUsage
from siada.services.response_throughput import ThroughputTurn
from siada.session.task_message_state import TaskMessageState

if TYPE_CHECKING:
    from siada.support.checkpoint_tracker import CheckPointTracker
    from siada.services.file_session import FileSession
    from agents.usage import Usage
# Note: FileSession, Usage, CheckPointTracker are Optional[Any] in dataclass fields
# to avoid pulling in agents SDK (~557ms) at module load time.


@dataclass
class SessionState:
    """
    Interaction session state data model
    
    Stores state information during user interactions, complementing FileSession:
    - FileSession: Stores large language model conversation history in JSON files
    - SessionState: Stores interaction state and context information
    """

    # Core state fields
    context_vars: Dict[str, Any] = field(default_factory=dict)
    """Context variables, works with foundation.context module"""

    # Agent-related state
    current_agent: Optional[str] = None
    """Currently active Agent name"""

    agent_context: Optional[Any] = field(default=None, repr=False)
    """Live context owned by this session; never serialized or transferred on resume."""

    # FileSession is created lazily on first access to avoid importing agents SDK
    # (~710ms) on the critical startup path.  Use the property below; do NOT access
    # _openai_session / _openai_session_factory directly.
    _openai_session: Optional[Any] = field(default=None, init=False, repr=False)
    _openai_session_factory: Optional[Any] = field(default=None, init=False, repr=False)

    @property
    def openai_session(self) -> Optional[Any]:  # runtime type: FileSession
        if self._openai_session is None and self._openai_session_factory is not None:
            self._openai_session = self._openai_session_factory()
            self._openai_session_factory = None
        return self._openai_session

    @openai_session.setter
    def openai_session(self, value: Optional[Any]) -> None:
        self._openai_session = value
        self._openai_session_factory = None

    @property
    def openai_session_if_loaded(self) -> Optional[Any]:
        """Return the bound store without creating a fresh session directory."""
        return self._openai_session
    
    # Task message state
    task_message_state: TaskMessageState = field(default_factory=TaskMessageState)
    """Task message state for managing conversation history"""

    # Recovered todo list after session resume; consumed once by SiadaRunner to populate context.todos.
    # Actual item type is List[TodoItem]; typed as Any to avoid circular imports.
    pending_todos: Optional[List[Any]] = field(default=None)

    # Recovered goal after session resume; consumed once by SiadaRunner to populate context.goal.
    # Actual type is Optional[Goal]; typed as Any to avoid circular imports.
    pending_goal: Optional[Any] = field(default=None)
    pending_goal_loaded: bool = False
    pending_runtime_state: Optional[dict] = None
    # Unique notice for this restore operation; consumed only after durable staging.
    pending_session_resume_note: Optional[str] = None

    # Skill names staged by a slash command and consumed by the next agent run.
    pending_skill_names: List[str] = field(default_factory=list)

    # Staged by ResumeService.restore_to_running_session after scanning
    # <session>/subagents/index.json for entries still "running" (i.e. the
    # main agent process ended abnormally mid-run and never got a chance to
    # mark them completed/failed). Consumed once by
    # SiadaRunner._prepare_context_for_run into
    # context.hook_pending_contexts, so the note surfaces as a system
    # message before the next real LLM call — only relevant when
    # sub_agent.allow_recursive_subagents is enabled (subagent_persistence
    # writes index.json only in that mode).
    pending_subagent_resume_note: Optional[str] = field(default=None)

    usage: Optional[Any] = None  # runtime type: agents.usage.Usage; Any avoids heavy import at module level
    cache_usage: Optional[CacheUsage] = None

    throughput_turn: Optional[ThroughputTurn] = field(default=None, repr=False, compare=False)
    """Output and decode totals for the current main-agent turn, never persisted."""
    throughput_run: Optional[Any] = field(default=None, repr=False)
    timed_response_ids: set[str] = field(default_factory=set, repr=False, compare=False)
    ttft_samples: List[float] = field(default_factory=list, repr=False, compare=False)
    """Committed TTFT seconds for this live session only; never persisted or restored."""

    context_token_baseline: Optional[Any] = field(default=None, repr=False)
    """Post-response usage anchor restored only with validated durable metadata."""
    
    pending_memory_task: Optional[Any] = field(default=None, repr=False, compare=False)
    """Session-owned background memory save; never serialized."""

    session_title: Optional[str] = None
    """Short session title generated by the fast LLM (see siada.services.session_title).
    Mirrors the terminal tab/window title so completion notifications can reference
    the same title, letting the user identify which window just finished."""



@dataclass
class RunningSession:

    siada_config: RunningConfig

    session_id: str = field(default_factory=generate_session_id)

    state: SessionState = field(default_factory=SessionState)

    checkpoint_tracker: Optional[Any] = None  # runtime type: CheckPointTracker; Any avoids heavy import at module level


    @property
    def task_message_state(self) -> TaskMessageState:
        return self.state.task_message_state
    

    def get_input(self) -> str:
        return self.siada_config.io.get_input()
    
    @property
    def openai_session(self) -> Optional[Any]:  # runtime type: FileSession
        return self.state.openai_session
