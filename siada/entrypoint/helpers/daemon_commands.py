"""
Proactive daemon CLI command handlers.
"""
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from siada.foundation.logging import logger


def _ensure_safe_stdio() -> None:
    """Avoid UnicodeEncodeError on non-UTF-8 Windows consoles (e.g. GBK/cp936)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(errors="replace")
            except Exception:
                pass


def ensure_daemon_running(conf, verbose: bool = False) -> None:
    """Ensure proactive daemon is running in a background thread.

    Deferred by 3 s so the heavy psutil scan does not compete with the
    agent import threads during the critical startup path.
    """
    def _run():
        import time
        time.sleep(3)  # Yield to agent warmup threads.
        try:
            from siada.foundation.constants import SIADA_HOME
            from siada.agent_hub.proactive.daemon_manager import DaemonManager

            pid_file = SIADA_HOME / "siada-daemon.pid"
            daemon_script = Path(__file__).parent.parent.parent / "agent_hub/proactive/daemon.py"

            manager = DaemonManager(pid_file, daemon_script)
            manager.ensure_daemon()
        except Exception as e:
            logger.error(f"Failed to ensure daemon running: {e}")

    threading.Thread(target=_run, daemon=True).start()


def handle_stop_daemon() -> int:
    """Stop proactive daemon. Returns exit code."""
    _ensure_safe_stdio()
    try:
        from siada.foundation.constants import SIADA_HOME
        from siada.agent_hub.proactive.daemon_manager import DaemonManager

        pid_file = SIADA_HOME / "siada-daemon.pid"
        daemon_script = Path(__file__).parent.parent.parent / "agent_hub/proactive/daemon.py"

        manager = DaemonManager(pid_file, daemon_script)

        if not manager.is_running():
            print("Proactive daemon is not running")
            return 0

        if manager.stop_daemon():
            print("✓ Proactive daemon stopped")
            return 0
        else:
            print("✗ Failed to stop daemon", file=sys.stderr)
            return 1
    except Exception as e:
        print(f"✗ Error stopping daemon: {e}", file=sys.stderr)
        logger.error(f"Error stopping daemon: {e}", exc_info=True)
        return 1


def handle_restart_daemon() -> int:
    """Restart proactive daemon (stop then start). Returns exit code."""
    _ensure_safe_stdio()
    try:
        from siada.foundation.constants import SIADA_HOME
        from siada.agent_hub.proactive.daemon_manager import DaemonManager

        pid_file = SIADA_HOME / "siada-daemon.pid"
        daemon_script = Path(__file__).parent.parent.parent / "agent_hub/proactive/daemon.py"

        manager = DaemonManager(pid_file, daemon_script)

        # Stop existing daemon if running
        if manager.is_running():
            print("Stopping existing daemon...")
            if not manager.stop_daemon():
                print("✗ Failed to stop daemon", file=sys.stderr)
                return 1
            print("✓ Daemon stopped")

        # Start a new daemon
        print("Starting daemon...")
        was_started, pid = manager.ensure_daemon()
        if was_started and pid:
            print(f"✓ Proactive daemon restarted (PID: {pid})")
            status = _wait_for_web_status(manager, 20.0)
            _print_web_status(status)
            if status["status"] == "unavailable":
                return 1
            return 0
        elif was_started:
            print("✓ Proactive daemon restarted (PID pending)")
            status = _wait_for_web_status(manager, 20.0)
            _print_web_status(status)
            if status["status"] == "unavailable":
                return 1
            return 0
        else:
            print("✗ Failed to start daemon", file=sys.stderr)
            return 1
    except Exception as e:
        print(f"✗ Error restarting daemon: {e}", file=sys.stderr)
        logger.error(f"Error restarting daemon: {e}", exc_info=True)
        return 1


def handle_daemon_status() -> int:
    """Show daemon status. Returns 0 if running, 1 if not."""
    _ensure_safe_stdio()
    try:
        from siada.foundation.constants import SIADA_HOME
        from siada.agent_hub.proactive.daemon_manager import DaemonManager

        pid_file = SIADA_HOME / "siada-daemon.pid"
        daemon_script = Path(__file__).parent.parent.parent / "agent_hub/proactive/daemon.py"

        manager = DaemonManager(pid_file, daemon_script)
        status = _query_web_status()
        if _status_matches_current_daemon(status):
            pid = status["pid"]
        else:
            pid = manager.get_pid()
            if status is not None and status.get("pid") != pid:
                status = None

        if pid:
            print(f"✓ Proactive daemon is running (PID: {pid})")
            try:
                import psutil
                import datetime
                proc = psutil.Process(pid)
                start_time = datetime.datetime.fromtimestamp(proc.create_time())
                print(f"  Started: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
            except (psutil.NoSuchProcess, psutil.AccessDenied, Exception):
                pass

            from siada.foundation.logging import get_log_directory
            log_file = Path(get_log_directory()) / "siada_daemon.log"
            if log_file.exists():
                print(f"  Log: {log_file}")

            try:
                from siada.services.auto_update import format_status_lines
                for line in format_status_lines():
                    print(f"  {line}")
            except Exception:
                pass

            if status is not None and status.get("pid") == pid:
                _print_web_status(status)
            else:
                print("  V3 Web: status unavailable (restart the daemon after upgrading)")

            return 0
        else:
            print("✗ Proactive daemon is not running")
            return 1
    except Exception as e:
        print(f"✗ Error checking daemon status: {e}", file=sys.stderr)
        logger.error(f"Error checking daemon status: {e}", exc_info=True)
        return 1


def _query_web_status() -> Optional[dict]:
    from siada.foundation.ipc_client import DaemonIPCClient

    with DaemonIPCClient(timeout=0.5) as client:
        if client.is_connected:
            return client.proactive_web_status()
    return None


def _status_matches_current_daemon(status: Optional[dict]) -> bool:
    """Verify an IPC status snapshot came from a live daemon owning SIADA_HOME."""
    if not isinstance(status, dict):
        return False
    pid = status.get("pid")
    if type(pid) is not int or pid <= 0:
        return False
    from siada.foundation.constants import SIADA_HOME
    data_space = status.get("data_space")
    if data_space is not None and data_space != str(SIADA_HOME.resolve()):
        return False
    if data_space is None:
        return False
    import psutil
    return psutil.pid_exists(pid)


def _print_web_status(status: dict) -> None:
    print(f"  V3 Web: {status.get('status', 'unknown')}")
    if status.get("http_ready"):
        print(f"  URL: {status['url']}")
        if status.get("port_changed"):
            print(f"  Preferred port {status['preferred_port']} was occupied; using {status['port']}")
        if not status.get("business_ready"):
            print("  Page service is available; V3 business services are not connected yet.")
    if status.get("error"):
        print(f"  Reason: {status['error']}")


def _wait_for_web_status(manager, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = _query_web_status()
        if status is not None and (
            _status_matches_current_daemon(status)
            or (status.get("data_space") is None and status.get("pid") == manager.get_pid())
        ):
            if status.get("status") in {"static_ready", "ready", "disabled", "unavailable"}:
                return status
        time.sleep(0.1)
    raise TimeoutError("V3 web service did not become available; check --daemon-status and restart the daemon.")


def _validate_web_address(status: dict) -> str:
    """Accept only the listener identity returned by the local owning daemon."""
    import uuid
    from siada.foundation.constants import SIADA_HOME
    from siada.agent_hub.proactive.web import INTERFACE_VERSION

    port = status.get("port")
    if (
        type(port) is not int or not 0 < port <= 65535
        or type(status.get("interface_version")) is not int
        or status["interface_version"] != INTERFACE_VERSION
        or status.get("data_space") != str(SIADA_HOME.resolve())
        or status.get("http_ready") is not True
        or status.get("url") != f"http://127.0.0.1:{port}"
    ):
        raise ValueError("The daemon returned an invalid V3 listener identity.")
    uuid.UUID(status["instance_id"])
    return status["url"]


def handle_open_web(timeout: float = 20.0, *, print_url: bool = False) -> int:
    """Ensure the configured daemon exists and open its actual page URL."""
    _ensure_safe_stdio()
    try:
        from siada.config.config_loader import load_conf
        from siada.foundation.constants import SIADA_HOME
        from siada.agent_hub.proactive.daemon_manager import DaemonManager
        import webbrowser

        config = load_conf()
        if config.client_error:
            raise ValueError(config.client_error)
        if not config.client_config.enabled:
            print(
                "V3 Web is disabled. Set client.enabled: true in conf.yaml, "
                "then restart the daemon and run --open-web.",
                file=sys.stderr,
            )
            return 1
        status = _query_web_status()
        if not (
            _status_matches_current_daemon(status)
            and status.get("status") in {"static_ready", "ready", "disabled", "unavailable"}
        ):
            daemon_script = Path(__file__).parent.parent.parent / "agent_hub/proactive/daemon.py"
            manager = DaemonManager(SIADA_HOME / "siada-daemon.pid", daemon_script)
            if not _status_matches_current_daemon(status):
                manager.ensure_daemon()
            status = _wait_for_web_status(manager, timeout)
        if not print_url:
            _print_web_status(status)
        if status["status"] == "disabled":
            raise RuntimeError("The running daemon has Web disabled; use --restart-daemon to reload configuration.")
        if status["status"] == "unavailable":
            raise RuntimeError(status.get("error") or "V3 Web is unavailable.")
        url = _validate_web_address(status)
        if print_url:
            if status.get("business_ready") is not True:
                raise RuntimeError("The local journal service is unavailable.")
            print(url)
            return 0
        if not webbrowser.open(url):
            print(f"Open this address in your browser: {url}")
        return 0
    except Exception as exc:
        print(f"Unable to open V3 Web: {exc}", file=sys.stderr)
        return 1


def handle_web_url() -> int:
    """Resolve the local journal service without opening a browser."""
    return handle_open_web(print_url=True)


def handle_task_list() -> int:
    """Show discovered pending tasks from proactive agent. Returns exit code."""
    try:
        from siada.agent_hub.proactive.task_storage import TaskStorage

        storage = TaskStorage()
        task_list = storage.load()
        if task_list is None or len(task_list) == 0:
            task_files = sorted(storage.storage_dir.glob("tasks_*.json"), reverse=True)
            for task_file in task_files:
                date_str = task_file.stem.replace("tasks_", "")
                task_list = storage.load(date=date_str)
                if task_list and len(task_list) > 0:
                    break

        if task_list is None or len(task_list) == 0:
            print("No tasks found. Run the proactive daemon to discover tasks.")
            return 0

        priority_order = {"high": 0, "medium": 1, "low": 2}
        tasks = sorted(task_list.tasks, key=lambda t: priority_order.get(t.priority, 3))

        priority_icons = {"high": "!!!", "medium": "!", "low": " "}
        status_icons = {"pending": "[ ]", "in_progress": "[>]", "completed": "[x]", "cancelled": "[-]"}
        category_colors = {"feature": "feat", "bug": "bug", "refactor": "rfct", "doc": "doc", "test": "test", "other": "other"}

        print(f"\nPending Tasks ({len(tasks)} total)  [updated: {task_list.last_updated[:10]}]\n")
        print(f"{'#':<3} {'P':<4} {'Status':<5} {'Cat':<6} {'Conf':<6} {'Title'}")
        print("-" * 72)

        for i, task in enumerate(tasks, 1):
            prio = priority_icons.get(task.priority, " ")
            status = status_icons.get(task.status, "[ ]")
            cat = category_colors.get(task.category, task.category)[:5]
            conf = f"{task.confidence:.2f}"
            confirm = " [confirm]" if task.needs_confirmation else ""
            print(f"{i:<3} {prio:<4} {status:<5} {cat:<6} {conf:<6} {task.title}{confirm}")

        print()
        return 0
    except Exception as e:
        print(f"Error reading task list: {e}", file=sys.stderr)
        logger.error(f"Error reading task list: {e}", exc_info=True)
        return 1
