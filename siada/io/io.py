import functools
import os
import re
import subprocess
import sys
import time
import webbrowser
from dataclasses import dataclass
from typing import Optional, TextIO

from siada.foundation.logging import logger

from siada.io.notification_command import NotificationCommandUtil

# Constants
NOTIFICATION_MESSAGE = "Siada is waiting for your input"

# Sentinel returned by get_input() when the wait was interrupted by a
# background sub-agent completion (see subagent_async.register_session_wakeup)
# rather than by real user input. NUL-prefixed so it can never collide with
# anything a user or the frontend could type.
BACKGROUND_WAKEUP_SENTINEL = "\x00siada-bg-wakeup"


def _is_dumb_terminal() -> bool:
    """Detect terminals that do not support line editing."""
    return os.environ.get("TERM", "").lower() in ("dumb", "unknown")


@dataclass
class ConfirmGroup:
    preference: str = None
    show_group: bool = True

    def __init__(self, items=None):
        if items is not None:
            self.show_group = len(items) > 1

class InputOutput:
    num_error_outputs = 0
    num_user_asks = 0
    clipboard_watcher = None
    bell_on_next_input = False
    notifications_command = None
    _instance = None  # Singleton instance for get_instance()
    _notification_handler = None  # Handler for JSON-RPC notifications from frontend
    _transcript_observer = None  # Observer persisting ACP main-transcript items
    _consume_silent_cancel = None  # Callback reporting whether the latest turn cancel is silent
    _pending_image_paths = None   # Image file paths received with the last user message
    _pending_session_refs = None  # Session reference hints received with the last user message

    @classmethod
    def get_instance(cls) -> "InputOutput | None":
        """Get the current InputOutput singleton instance.
        
        Returns the most recently created InputOutput instance,
        or None if no instance has been created yet.
        """
        return cls._instance

    @staticmethod
    def _restore_multiline(func):
        """Decorator to restore multiline mode after function execution"""

        @functools.wraps(func)
        def wrapper(self, *args, **kwargs):
            orig_multiline = self.multiline_mode
            self.multiline_mode = False
            try:
                return func(self, *args, **kwargs)
            except Exception:
                raise
            finally:
                self.multiline_mode = orig_multiline

        return wrapper

    def __init__(
        self,
        yes=None,
        input=None,
        output=None,
        encoding="utf-8",
        line_endings="platform",
        editingmode="EMACS",
        fancy_input=True,
        multiline_mode=False,
        notifications=False,
        notifications_command=None,
        acp_enabled=False,
        acp_transport=None,
        acp_fallback=True,
        allow_stdin=True,
    ):
        # Register as singleton instance
        InputOutput._instance = self
        
        self.placeholder = None
        self.interrupted = False
        self.never_prompts = set()
        self.editingmode = editingmode
        self.multiline_mode = multiline_mode
        self.bell_on_next_input = False
        self.notifications = notifications
        if notifications and notifications_command is None:
            self.notifications_command = (
                NotificationCommandUtil.get_default_notification_command()
            )
        else:
            self.notifications_command = notifications_command

        self.input = input
        self.output = output
        self.yes = yes

        self.encoding = encoding
        valid_line_endings = {"platform", "lf", "crlf"}
        if line_endings not in valid_line_endings:
            raise ValueError(
                f"Invalid line_endings value: {line_endings}. "
                f"Must be one of: {', '.join(valid_line_endings)}"
            )
        self.newline = (
            None if line_endings == "platform" else "\n" if line_endings == "lf" else "\r\n"
        )

        self.prompt_session = None
        self.is_dumb_terminal = _is_dumb_terminal()
        self.acp_enabled = acp_enabled
        self.acp_adapter = None
        self.allow_stdin = allow_stdin

        if fancy_input and allow_stdin and not acp_enabled and not self.is_dumb_terminal:
            from prompt_toolkit.enums import EditingMode
            from prompt_toolkit.shortcuts import PromptSession

            if isinstance(self.editingmode, str):
                self.editingmode = EditingMode[self.editingmode]
            try:
                self.prompt_session = PromptSession(
                    input=self.input, output=self.output, editing_mode=self.editingmode,
                )
            except Exception as err:
                self.print_error(f"Can't initialize prompt toolkit: {err}")
        
        # Initialize ACP if enabled
        if self.acp_enabled:
            self._initialize_acp(acp_transport, acp_fallback)

    def _initialize_acp(self, transport=None, fallback=True):
        """Initialize ACP adapter for structured communication"""
        try:
            from siada.io.acp.legacy_adapter import create_io_adapter
            
            self.acp_adapter = create_io_adapter(
                acp_enabled=True,
                transport=transport,
                fallback_to_console=fallback
            )
            
            logger.info("ACP mode enabled")
        except Exception as e:
            logger.warning(f"Failed to initialize ACP: {e}")
            if not fallback:
                raise
            # Fallback leaves stdout reserved for ACP.

    def _write_text(self, text: str, *, file: TextIO | None = None, end: str = "\n") -> None:
        if self.acp_enabled:
            return
        stream = file if file is not None else self.output
        if stream is None:
            stream = sys.stdout
        line = text + end
        try:
            stream.write(line)
        except UnicodeEncodeError:
            stream.write(line.encode("ascii", errors="replace").decode("ascii"))
        stream.flush()

    def rule(self, title: str = "") -> None:
        self._write_text(title)

    def interrupt_input(self):
        if self.prompt_session and self.prompt_session.app:
            # Store any partial input before interrupting
            self.placeholder = self.prompt_session.app.current_buffer.text
            self.interrupted = True
            self.prompt_session.app.exit()

    async def get_input_async(self):
        """Read a framed ACP prompt on the session loop.

        Synchronous get_input remains available to interactive tool handlers.
        Only the idle controller consumes this async reader.
        """
        import asyncio
        import json
        from uuid import uuid4
        from siada.io.stdin_interrupt_monitor import get_stdin_monitor

        monitor = get_stdin_monitor()
        while True:
            lines = getattr(self, "_async_message_lines", None)
            if lines is None:
                line = await monitor.readline_async()
                if line.strip() != "<<<SIADA_MSG_START>>>":
                    continue
                lines = []
                self._async_message_lines = lines
            while True:
                line = await monitor.readline_async()
                if line.strip() == "<<<SIADA_MSG_END>>>":
                    break
                if line.strip() == "<<<SIADA_MSG_START>>>":
                    lines.clear()  # An interrupted/incomplete frame was replaced.
                    continue
                lines.append(line.rstrip("\n"))
            text = "\n".join(lines)
            self._async_message_lines = None
            self._pending_image_paths = []
            self._pending_session_refs = []
            try:
                parsed = json.loads(text)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, dict):
                params = parsed.get("params", parsed)
                has_prompt = isinstance(params, dict) and "prompt" in params
                if (
                    self._notification_handler
                    and parsed.get("jsonrpc") == "2.0"
                    and "method" in parsed and "id" not in parsed
                    and not has_prompt
                ):
                    await asyncio.to_thread(
                        self._notification_handler,
                        parsed["method"], parsed.get("params", {}),
                    )
                    continue
                if has_prompt:
                    text = params["prompt"]
                    if not isinstance(text, (str, list)):
                        self.print_error("Invalid prompt payload")
                        continue
                    self._pending_image_paths = params.get("image_paths") or []
                    session_refs = params.get("session_refs")
                    self._pending_session_refs = session_refs if isinstance(session_refs, list) else []
                meta = parsed.get("_meta") or (params.get("_meta") if isinstance(params, dict) else {}) or {}
                if self._notification_handler and isinstance(meta, dict) and isinstance(meta.get("historyOperation"), dict):
                    await asyncio.to_thread(self._notification_handler, "ui/historyOperation", meta["historyOperation"])
                log_meta = meta.get("siadaLog") or {} if isinstance(meta, dict) else {}
                request_id = log_meta.get("requestId") if isinstance(log_meta, dict) else None
                queued = isinstance(params, dict) and params.get("queue_id")
                self._input_submission_id = (
                    request_id if not queued and isinstance(request_id, str) and request_id else None
                )
                self._input_request_id = request_id or uuid4().hex
            else:
                self._pending_image_paths = []
                self._pending_session_refs = []
                self._input_submission_id = None
                self._input_request_id = uuid4().hex
            return text

    def get_input(
        self,
        completer=None,
        display_rule: bool = True,
        wakeup_event=None,
    ):
        """Block until the user submits input and return it.

        When ``wakeup_event`` (a ``threading.Event``) is provided, the wait
        also ends early — returning ``BACKGROUND_WAKEUP_SENTINEL`` — as soon
        as the event is set (e.g. a background sub-agent task completed while
        the session was idle). The caller must recognize the sentinel and
        treat it as "no user input; check staged background results".
        """
        if not self.allow_stdin:
            raise EOFError("Interactive stdin is disabled for this InputOutput instance")

        if display_rule:
            self.rule()

        # Ring the bell if needed
        self.ring_bell()

        show = ""

        prompt_prefix = ""
        if self.multiline_mode:
            prompt_prefix += "multi"
        prompt_prefix += "> "

        show += prompt_prefix
        self.prompt_prefix = prompt_prefix

        inp = ""
        multiline_input = False
        input_request_id = None
        self._pending_session_refs = []

        completer_instance = None
        kb = None
        if self.prompt_session:
            from prompt_toolkit.completion import ThreadedCompleter
            from .key_bindings import KeyBindingsFactory

            completer_instance = ThreadedCompleter(completer=completer) if completer else None

            kb_factory = KeyBindingsFactory(self)
            kb = kb_factory.create_key_bindings()

        while True:
            if multiline_input:
                show = self.prompt_prefix

            try:
                if self.prompt_session:
                    # Use placeholder if set, then clear it
                    default = self.placeholder or ""
                    self.placeholder = None

                    self.interrupted = False
                    message="  "
                    if not multiline_input:
                        message="> "
                        if self.clipboard_watcher:
                            self.clipboard_watcher.start()

                    def get_continuation(width, line_number, is_soft_wrap):
                        # Only show prompt prefix for hard line breaks (user pressed Enter)
                        # For soft wraps (automatic line wrapping), return spaces to maintain alignment
                        # if is_soft_wrap:
                        return " " * len(self.prompt_prefix)
                        # return self.prompt_prefix

                    prompt_kwargs = {
                        "default": default,
                        "key_bindings": kb,
                        "prompt_continuation": get_continuation,
                        "completer": completer_instance,  # Explicitly set, even if None
                        "complete_while_typing": bool(completer),  # Only enable when completer exists
                    }

                    # Only add completion-related extra configurations when completer exists
                    if completer:
                        from prompt_toolkit.shortcuts import CompleteStyle

                        prompt_kwargs.update({
                            "reserve_space_for_menu": 8,
                            "complete_style": CompleteStyle.COLUMN,
                        })

                    line = self.prompt_session.prompt(show, **prompt_kwargs)
                    # The prompt can also end via app.exit(result=SENTINEL)
                    # from the background-wakeup callback on another thread.
                    if line == BACKGROUND_WAKEUP_SENTINEL:
                        return line
                else:
                    # In non-fancy mode (ACP/programmatic input), use sys.stdin directly
                    # This allows us to handle EOF gracefully
                    # Only print prompt on first attempt (not on retries after EOF)
                    if not hasattr(self, '_waiting_for_input') or not self._waiting_for_input:
                        self._write_text(show, end="")
                        self._waiting_for_input = True
                    
                    # Choose stdin reader: use StdinInterruptMonitor when active
                    # (Windows ACP mode), otherwise read directly from sys.stdin.
                    from siada.io.stdin_interrupt_monitor import is_monitor_active, get_stdin_monitor
                    _use_monitor = is_monitor_active()
                    def _read_line():
                        if _use_monitor:
                            ln = get_stdin_monitor().readline(timeout=0.1)
                            if ln == "":
                                return ""  # timeout, caller retries
                            return ln
                        return sys.stdin.readline()

                    # Read multiline message with boundary markers
                    line = _read_line()
                    logger.debug(f"[IO.get_input] First line read from stdin: {repr(line[:200] if len(line) > 200 else line)}, length={len(line)}")
                    if not line:  # EOF or empty
                        raise EOFError("EOF when reading a line")
                    
                    # Check for message start marker
                    if line.strip() == '<<<SIADA_MSG_START>>>':
                        logger.debug("[IO.get_input] Detected SIADA_MSG_START marker, reading multiline message...")
                        # Read complete message until end marker
                        # Use retry mechanism to handle incomplete data due to backpressure
                        message_lines = []
                        total_bytes = 0
                        line_count = 0
                        eof_retry_count = 0
                        max_eof_retries = 50  # Max retries when encountering EOF (5 seconds total)
                        
                        while True:
                            content_line = _read_line()
                            if not content_line:  # EOF - data may not have arrived yet
                                eof_retry_count += 1
                                if eof_retry_count <= max_eof_retries:
                                    logger.debug(f"[IO.get_input] EOF while reading multiline message (retry {eof_retry_count}/{max_eof_retries}). "
                                                   f"Read {line_count} lines, {total_bytes} bytes so far. Waiting for more data...")
                                    import time
                                    time.sleep(0.1)  # Wait 100ms for more data to arrive
                                    continue  # Retry reading
                                else:
                                    # Exceeded max retries, message is truly incomplete
                                    logger.error(f"[IO.get_input] EOF after {max_eof_retries} retries! Message incomplete. "
                                                 f"Read {line_count} lines, {total_bytes} bytes. Missing END marker.")
                                    raise EOFError(f"EOF while reading multiline message after {max_eof_retries} retries")
                            
                            # Successfully read a line, reset EOF retry counter
                            eof_retry_count = 0
                            
                            if content_line.strip() == '<<<SIADA_MSG_END>>>':
                                logger.debug(f"[IO.get_input] Detected SIADA_MSG_END marker. Total lines={line_count}, total_bytes={total_bytes}")
                                break
                            message_lines.append(content_line.rstrip('\n'))
                            total_bytes += len(content_line)
                            line_count += 1
                            # Log progress for large messages
                            if line_count % 1000 == 0:
                                logger.debug(f"[IO.get_input] Reading progress: {line_count} lines, {total_bytes} bytes")
                        line = '\n'.join(message_lines)
                        logger.debug("[IO.get_input] Multiline message assembled: total_length=%d", len(line))
                        
                        # Intercept JSON-RPC notifications from frontend (e.g. session/pullHistory)
                        # Notifications have jsonrpc="2.0", method, but no id field.
                        # Also handle agent/execute JSON envelope with image_paths.
                        if line.strip().startswith('{'):
                            try:
                                import json
                                parsed = json.loads(line)
                                if isinstance(parsed, dict):
                                    # JSON-RPC notification (no id field)
                                    if (self._notification_handler
                                            and parsed.get("jsonrpc") == "2.0"
                                            and "method" in parsed
                                            and "id" not in parsed):
                                        method = parsed["method"]
                                        params = parsed.get("params", {})
                                        logger.info(f"[IO.get_input] Intercepted JSON-RPC notification: method={method}")
                                        try:
                                            self._notification_handler(method, params)
                                        except Exception as e:
                                            logger.error(f"[IO.get_input] Notification handler error: {e}")
                                        # Continue reading next input, don't return this as user message
                                        continue
                                    # Multimodal message: {"prompt": "...", "image_paths": [...]}
                                    if "prompt" in parsed:
                                        from siada.foundation.context import set_context_var
                                        from siada.foundation.log_context import REQUEST_ID
                                        from uuid import uuid4
                                        meta = parsed.get("_meta") or {}
                                        if self._notification_handler and isinstance(meta, dict) and isinstance(meta.get("historyOperation"), dict):
                                            self._notification_handler("ui/historyOperation", meta["historyOperation"])
                                        log_meta = meta.get("siadaLog") or {} if isinstance(meta, dict) else {}
                                        request_id = log_meta.get("requestId") if isinstance(log_meta, dict) else None
                                        input_request_id = str(request_id or uuid4().hex)
                                        set_context_var(REQUEST_ID, input_request_id)
                                        image_paths = parsed.get("image_paths") or []
                                        if image_paths:
                                            self._pending_image_paths = image_paths
                                            logger.info(f"[IO.get_input] Multimodal message: {len(image_paths)} image(s)")
                                        session_refs = parsed.get("session_refs")
                                        self._pending_session_refs = (
                                            session_refs if isinstance(session_refs, list) else []
                                        )
                                        line = parsed["prompt"]
                            except (json.JSONDecodeError, ValueError):
                                pass  # Not valid JSON, treat as normal user input
                    else:
                        # No marker - in ACP mode, discard incomplete/malformed messages
                        # and continue waiting for a properly formatted message
                        if self.acp_enabled:
                            logger.warning(f"[IO.get_input] Message without SIADA_MSG_START marker received, discarding: {repr(line[:100] if len(line) > 100 else line)}")
                            # Don't reset _waiting_for_input, continue waiting for valid message
                            continue
                        else:
                            # Non-ACP mode: treat as single line (backward compatibility)
                            line = line.rstrip('\n')
                            logger.debug(f"[IO.get_input] Single line input (no marker): length={len(line)}")
                    
                    # Successfully read input, reset flag
                    self._waiting_for_input = False

                # Check if we were interrupted by a file change
                if self.interrupted:
                    line = line or ""

            except EOFError:
                # In ACP mode (programmatic input), EOF is expected when no data is available yet
                # Wait a bit and continue the loop to retry
                if self.acp_enabled:
                    # This poll loop doubles as the wakeup check: a background
                    # sub-agent completing sets the event (via the registered
                    # session wakeup callback) and we return the sentinel so
                    # the controller can inject the staged result immediately
                    # instead of waiting for the user's next message.
                    if wakeup_event is not None and wakeup_event.is_set():
                        self._waiting_for_input = False
                        return BACKGROUND_WAKEUP_SENTINEL
                    import time
                    time.sleep(0.1)  # Wait 100ms for stdin to have data
                    continue  # Retry reading input
                else:
                    # A direct terminal or pipe has no more input.
                    raise
            except KeyboardInterrupt:
                # Re-raise KeyboardInterrupt to allow controller to handle it
                # Don't catch it here, let it propagate up
                raise
            except Exception as err:
                import traceback

                self.print_error(str(err))
                self.print_error(traceback.format_exc())
                return ""
            except UnicodeEncodeError as err:
                self.print_error(str(err))
                return ""
            finally:
                if self.clipboard_watcher:
                    self.clipboard_watcher.stop()

            if line.strip("\r\n") and not multiline_input:
                stripped = line.strip("\r\n")
                if stripped == "{":
                    multiline_input = True
                    multiline_tag = None
                    inp += ""
                elif stripped[0] == "{":
                    # Extract tag if it exists (only alphanumeric chars)
                    tag = "".join(c for c in stripped[1:] if c.isalnum())
                    if stripped == "{" + tag:
                        multiline_input = True
                        multiline_tag = tag
                        inp += ""
                    else:
                        inp = line
                        break
                else:
                    inp = line
                    break
                continue
            elif multiline_input and line.strip():
                if multiline_tag:
                    # Check if line is exactly "tag}"
                    if line.strip("\r\n") == f"{multiline_tag}}}":
                        break
                    else:
                        inp += line + "\n"
                # Check if line is exactly "}"
                elif line.strip("\r\n") == "}":
                    break
                else:
                    inp += line + "\n"
            elif multiline_input:
                inp += line + "\n"
            else:
                inp = line
                break

        self._write_text("")
        if inp.strip() and input_request_id is None:
            from siada.foundation.context import set_context_var
            from siada.foundation.log_context import REQUEST_ID
            from uuid import uuid4
            set_context_var(REQUEST_ID, uuid4().hex)
        return inp

    def offer_url(self, url, prompt="Open URL for more info?", allow_never=True):
        """Offer to open a URL in the browser, returns True if opened."""
        if url in self.never_prompts:
            return False
        if self.confirm_ask(prompt, subject=url, allow_never=allow_never):
            webbrowser.open(url)
            return True
        return False

    @_restore_multiline
    def confirm_ask(
        self,
        question,
        default="y",
        subject=None,
        explicit_yes_required=False,
        group=None,
        allow_never=False,
    ):
        self.num_user_asks += 1

        # Ring the bell if needed
        self.ring_bell()

        question_id = (question, subject)

        if question_id in self.never_prompts:
            return False

        if group and not group.show_group:
            group = None
        if group:
            allow_never = True

        valid_responses = ["yes", "no", "skip", "all"]
        options = " (Y)es/(N)o"
        if group:
            if not explicit_yes_required:
                options += "/(A)ll"
            options += "/(S)kip all"
        if allow_never:
            options += "/(D)on't ask again"
            valid_responses.append("don't")

        if default.lower().startswith("y"):
            question += options + " [Yes]: "
        elif default.lower().startswith("n"):
            question += options + " [No]: "
        else:
            question += options + f" [{default}]: "

        if subject:
            self.print_info()
            self.print_info(subject, bold=True)

        def is_valid_response(text):
            if not text:
                return True
            return text.lower() in valid_responses

        if self.yes is True:
            res = "n" if explicit_yes_required else "y"
        elif self.yes is False:
            res = "n"
        elif group and group.preference:
            res = group.preference
            self.user_input(f"{question}{res}", log_only=False)
        elif not self.allow_stdin:
            logger.warning("Skipping interactive confirm_ask while stdin is disabled: %s", question.strip())
            res = "n"
        else:
            while True:
                try:
                    if self.prompt_session:
                        res = self.prompt_session.prompt(
                            question,
                            complete_while_typing=False,
                        )
                    else:
                        res = input(question if not self.acp_enabled else "")
                except EOFError:
                    # Treat EOF (Ctrl+D) as if the user pressed Enter
                    res = default
                    break

                if not res:
                    res = default
                    break
                res = res.lower()
                good = any(valid_response.startswith(res) for valid_response in valid_responses)
                if good:
                    break

                error_message = f"Please answer with one of: {', '.join(valid_responses)}"
                self.print_error(error_message)

        res = res.lower()[0]

        if res == "d" and allow_never:
            self.never_prompts.add(question_id)
            hist = f"{question.strip()} {res}"
            return False

        if explicit_yes_required:
            is_yes = res == "y"
        else:
            is_yes = res in ("y", "a")

        is_all = res == "a" and group is not None and not explicit_yes_required
        is_skip = res == "s" and group is not None

        if group:
            if is_all and not explicit_yes_required:
                group.preference = "all"
            elif is_skip:
                group.preference = "skip"

        hist = f"{question.strip()} {res}"

        return is_yes

    @_restore_multiline
    def prompt_ask(self, question, default="", subject=None):
        self.num_user_asks += 1

        # Ring the bell if needed
        self.ring_bell()

        if subject:
            self.print_info()
            self.print_info(subject, bold=True)

        if self.yes is True:
            res = "yes"
        elif self.yes is False:
            res = "no"
        elif not self.allow_stdin:
            logger.warning("Skipping interactive prompt_ask while stdin is disabled: %s", question.strip())
            res = default
        else:
            try:
                if self.prompt_session:
                    res = self.prompt_session.prompt(
                        question + " ",
                        default=default,
                        complete_while_typing=True,
                    )
                else:
                    res = input(question + " " if not self.acp_enabled else "")
            except EOFError:
                # Treat EOF (Ctrl+D) as if the user pressed Enter
                res = default

        hist = f"{question.strip()} {res.strip()}"
        if self.yes in (True, False):
            self.print_info(hist)

        return res

    def _notify_transcript_observer(self, kind: str, content: str, **extra) -> None:
        if not getattr(self, "acp_enabled", False):
            return
        observer = getattr(self, "_transcript_observer", None)
        if not callable(observer):
            return
        try:
            observer(kind, content, **extra)
        except Exception as exc:
            logger.debug("Transcript observer failed: %s", exc)

    def print_error(self, message="", strip=True):
        # Convert exception objects to strings for ACP
        if isinstance(message, Exception):
            error_str = f"{type(message).__name__}: {str(message)}"
        else:
            error_str = str(message) if message else ""
        
        # Send lifecycle event
        self._send_lifecycle_event({
            "type": "error",
            "content": error_str,
            "timestamp": time.time()
        })
        
        # ACP mode
        if self.acp_enabled and self.acp_adapter:
            self.acp_adapter.error(error_str)
        self._notify_transcript_observer("error", error_str)

        self.num_error_outputs += 1
        self._write_text(str(message))

    def print_hook(
        self, message: str, event: str, status: str = "notification"
    ) -> None:
        """Display hook feedback without reporting an application failure."""
        if not message:
            return
        if self.acp_enabled and self.acp_adapter:
            self._send_lifecycle_event({
                "type": "hook",
                "content": message,
                "hook_event": event,
                "hook_status": status,
                "timestamp": time.time(),
            })
            self._notify_transcript_observer(
                "hook", message, hook_event=event, hook_status=status,
            )
            return
        self._write_text(f"[Hook · {event} · {status}] {message}")

    def print_warning(self, message="", strip=True):
        # ACP mode: only send lifecycle event, no additional message_chunk
        if self.acp_enabled and self.acp_adapter:
            # Send lifecycle event only
            self._send_lifecycle_event({
                "type": "warning",
                "content": message,
                "timestamp": time.time()
            })
            self._notify_transcript_observer("warning", str(message))
            return  # Don't send additional messages or print to console
        
        self._write_text(str(message))

    def tool_output(self, message="", bold=False):
        """Print tool output message.
        
        In ACP mode, sends via acp_adapter.tool_output().
        Direct CLI invocations use plain text.
        """
        if self.acp_enabled and self.acp_adapter:
            self.acp_adapter.tool_output(message)
            return
        self._write_text(str(message))

    def tool_warning(self, message=""):
        """Print tool warning message."""
        if self.acp_enabled and self.acp_adapter:
            self.acp_adapter.tool_output(message)
            return
        self._write_text(str(message))

    def print_tool_result(self, message="", strip=True):
        self._write_text(str(message))

    def print_tool_call(self, message="", strip=True):
        self._write_text(str(message))

    def print_tool_call_all_stages(self, message="", final=False, append=True):
        """Send tool call updates to ACP or write them as plain text."""
        # ACP mode: accumulate and send as streaming chunks + lifecycle events
        if self.acp_enabled and self.acp_adapter:
            # Initialize ACP tool call buffer and chunk counter if not exists
            if not hasattr(self, '_acp_tool_buffer') or self._acp_tool_buffer is None:
                self._acp_tool_buffer = ''
                self._acp_tool_chunk_counter = 0
            
            # Accumulate content
            if append:
                self._acp_tool_buffer += message
            else:
                self._acp_tool_buffer = message
            
            # Send lifecycle event for tool_call_delta (incremental updates)
            if message:
                self._send_lifecycle_event({
                    "type": "tool_use", 
                    "delta": message,
                    "chunk_index": self._acp_tool_chunk_counter,
                    "is_final": final,
                    "stream_end": final,
                    "timestamp": time.time()
                })
                self._acp_tool_chunk_counter += 1
            
            # Clear buffer and counter on final
            if final:
                self._acp_tool_buffer = None
                self._acp_tool_chunk_counter = 0
            
            return

        if message or final:
            self._write_text(message, end="\n" if final else "")

    def advance_tool_call_stage(self):
        """Notify the ACP client that the tool call has reached its next stage."""
        if self.acp_enabled and self.acp_adapter:
            self._send_lifecycle_event({
                "type": "tool_call_stage_advance",
                "timestamp": time.time()
            })

    def print_info(self, *messages, bold=False):
        message = " ".join(str(part) for part in messages)
        if not self.acp_enabled:
            self._write_text(message)
            return

        self._send_lifecycle_event({
            "type": "tool_use",
            "delta": message,
            "chunk_index": 0,
            "is_final": True,
            "stream_end": True,
            "timestamp": time.time(),
        })
        self._notify_transcript_observer("info", message)

    def print_compaction_notice(self, message: str) -> None:
        """Display compaction feedback independently of tool-output streams."""
        if not self.acp_enabled or not self.acp_adapter:
            # Preserve non-ACP adapters' existing info-output routing.
            self.print_info(message)
            return
        self._send_lifecycle_event({
            "type": "info",
            "content": message,
            "bold": False,
            "timestamp": time.time(),
        })
        self._notify_transcript_observer("compaction_notice", str(message))

    def assistant_output(self, message, stream_end=False, stream_start_id=None):
        if not message:
            return

        if self.acp_enabled and self.acp_adapter:
            self.acp_adapter.answer(message, stream_end=stream_end, stream_start_id=stream_start_id)
            return

        self._write_text(str(message))

    def set_placeholder(self, placeholder):
        """Set a one-time placeholder text for the next input prompt."""
        self.placeholder = placeholder

    def print(self, message="", file=None):
        self._write_text(str(message), file=file)

    def llm_started(self):
        """Mark that the LLM has started processing, so we should ring the bell on next input"""
        self.bell_on_next_input = True

    def ring_bell(self):
        """Ring the terminal bell if needed and clear the flag"""
        if self.bell_on_next_input and self.notifications:
            if self.notifications_command:
                try:
                    from siada.foundation.shell_env import make_user_shell_env
                    result = subprocess.run(
                        self.notifications_command, shell=True, capture_output=True,
                        env=make_user_shell_env(),
                    )
                    if result.returncode != 0 and result.stderr:
                        error_msg = result.stderr.decode("utf-8", errors="replace")
                        self.print_warning(f"Failed to run notifications command: {error_msg}")
                except Exception as e:
                    self.print_warning(f"Failed to run notifications command: {e}")
            else:
                self._write_text("\a", end="")
            self.bell_on_next_input = False  # Clear the flag

    def toggle_multiline_mode(self):
        """Toggle between normal and multiline input modes"""
        self.multiline_mode = not self.multiline_mode
        if self.multiline_mode:
            self.print_info(
                "Multiline mode: Enabled. Enter inserts newline, Alt-Enter submits text"
            )
        else:
            self.print_info(
                "Multiline mode: Disabled. Alt-Enter inserts newline, Enter submits text"
            )
    
    # ========== ACP-specific methods ==========
    
    def start_acp_session(self):
        """Start an ACP streaming session"""
        if self.acp_enabled and self.acp_adapter:
            self.acp_adapter.start_session()
    
    def end_acp_session(self, final_answer=None):
        """End the ACP streaming session"""
        if self.acp_enabled and self.acp_adapter:
            self.acp_adapter.end_session(final_answer)
    
    def acp_thinking(self, message):
        """Send ACP thinking message"""
        if self.acp_enabled and self.acp_adapter:
            self.acp_adapter.thinking(message)
    
    def acp_tool_call(self, tool_name, arguments, result=None):
        """Send ACP tool call message"""
        if self.acp_enabled and self.acp_adapter:
            tool_call_id = f"call_{self.acp_adapter._tool_call_counter}"
            self.acp_adapter.tool_call(tool_name, arguments, result, tool_call_id)
    
    def _send_lifecycle_event(self, event_data: dict):
        """
        Send lifecycle event to ACP
        
        Args:
            event_data: Event data dictionary containing lifecycle information
        """
        # Only send in ACP mode.
        if not getattr(self, "acp_enabled", False) or not getattr(self, "acp_adapter", None):
            return
        
        try:
            from siada.foundation.logging import logger
            
            # Use acp_adapter's builder to create custom message
            message = self.acp_adapter.builder.build_session_update(
                reason="lifecycle_event",
                metadata=event_data
            )
            
            # Send message
            if self.acp_adapter.transport and self.acp_adapter.transport.is_connected:
                from siada.io.acp.transport.stdio import StdioTransport
                if isinstance(self.acp_adapter.transport, StdioTransport):
                    self.acp_adapter.transport.enqueue(message)
                else:
                    self.acp_adapter.transport.send_sync(message)
                logger.debug(f"Sent lifecycle event: {event_data.get('type', 'unknown')}")
                
        except Exception as e:
            # Silent failure, don't break normal flow
            from siada.foundation.logging import logger
            logger.error(f"Failed to send lifecycle event: {e}")
