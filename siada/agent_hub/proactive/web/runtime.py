"""Own the web listener, event loop and optional V3 business lifecycle."""

import asyncio
import errno
import logging
import os
import socket
import threading
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from fastapi import FastAPI
import uvicorn

from siada.config.config_loader import ClientConfig
from siada.agent_hub.proactive.web import INTERFACE_VERSION
from siada.agent_hub.proactive.web.app import create_app
from siada.agent_hub.proactive.web.resources import locate_public_directory

if TYPE_CHECKING:
    from siada.services.proactive.models import NoteAttachment

logger = logging.getLogger("siada.daemon.web")


def bind_listener(port: int) -> socket.socket:
    """Retain a bound socket and retry only an occupied preferred port."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name != "nt":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", port))
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE or port == 0:
                raise
            listener.bind(("127.0.0.1", 0))
        return listener
    except BaseException:
        listener.close()
        raise


class WebServices(Protocol):
    """Future business services owned and used only by the V3 event loop."""

    async def initialize(self) -> None: ...
    async def close(self) -> None: ...
    def configure_routes(self, app: FastAPI) -> None: ...
    async def save_raw_note(
        self, request_id: str, content: str, attachment: "NoteAttachment | None",
    ) -> int: ...


class ProactiveWebRuntime:
    """A reusable daemon component with one thread and listener per start.

    Configuration is immutable. Status is copied under a lock; asyncio and
    service state belong exclusively to the component's loop. The services
    owner initializes storage/runs/providers and closes them in that same loop.
    """

    def __init__(
        self,
        config: ClientConfig,
        data_space: Path,
        *,
        public_dir: Path | None = None,
        services: WebServices | None = None,
    ) -> None:
        self.config = config
        self.data_space = data_space.resolve()
        self.public_dir = public_dir
        self.services = services
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._main_task: asyncio.Task | None = None
        self._stop_signal: asyncio.Event | None = None
        self._server: uvicorn.Server | None = None
        self._stop_requested = threading.Event()
        self._listening = threading.Event()
        self._status = self._initial_status()

    def _initial_status(self) -> dict:
        return {
            "status": "disabled" if not self.config.enabled else "stopped",
            "pid": os.getpid(),
            "instance_id": None,
            "interface_version": INTERFACE_VERSION,
            "data_space": str(self.data_space),
            "preferred_port": self.config.port,
            "port": None,
            "url": None,
            "port_changed": False,
            "http_ready": False,
            "business_ready": False,
            "todo_collaboration_enabled": False,
            "error": None,
        }

    def get_status(self) -> dict:
        with self._lock:
            return dict(self._status)

    async def save_raw_note(
        self, request_id: str, content: str, attachment: "NoteAttachment | None",
    ) -> int:
        """Admit a note from the IM loop on the journal's owning loop."""
        with self._lock:
            loop = self._loop
            if (
                self.services is None or loop is None or self._stop_requested.is_set()
                or not self._status["business_ready"]
            ):
                raise RuntimeError("Journal service is unavailable")
            operation = self.services.save_raw_note(request_id, content, attachment)
            try:
                result = asyncio.run_coroutine_threadsafe(operation, loop)
            except RuntimeError:
                operation.close()
                raise
        return await asyncio.wrap_future(result)

    def _update_status(self, **fields) -> None:
        with self._lock:
            self._status.update(fields)

    def start(self) -> None:
        """Start without blocking the daemon's main thread."""
        with self._lock:
            if not self.config.enabled or (self._thread and self._thread.is_alive()):
                return
            self._status = self._initial_status()
            self._status.update(status="starting", instance_id=str(uuid.uuid4()))
            self._stop_requested.clear()
            self._listening.clear()
            self._thread = threading.Thread(
                target=self._run_thread, name="siada-proactive-web", daemon=True,
            )
            self._thread.start()

    def wait_for_listener(self, timeout: float = 10.0) -> dict:
        """Wait for either a listener or an initialization failure."""
        self._listening.wait(timeout)
        return self.get_status()

    def stop(self, timeout: float = 8.0) -> None:
        """Stop in the owning loop and wait for its thread within a deadline."""
        self._stop_requested.set()
        with self._lock:
            thread, loop = self._thread, self._loop
        if thread is None or not thread.is_alive():
            return
        if threading.current_thread() is thread:
            raise RuntimeError("Web stop must be requested outside its owning thread")
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._request_stop)
            except RuntimeError:
                # The loop can finish between the snapshot and submission.
                pass
        thread.join(timeout)
        if thread.is_alive():
            raise TimeoutError("V3 web component did not stop within its deadline")

    def _request_stop(self) -> None:
        if self._stop_signal:
            self._stop_signal.set()
        # Initialization may be waiting on future business services. Cancel it
        # rather than waiting indefinitely for a server that never started.
        if self._main_task and (self._server is None or not self._server.started):
            self._main_task.cancel()

    def _run_thread(self) -> None:
        try:
            from siada.provider.provider_factory import run_in_provider_runtime
            asyncio.run(run_in_provider_runtime(self._serve()))
        except asyncio.CancelledError:
            pass
        except BaseException as exc:
            logger.exception("V3 web component failed")
            from siada.services.proactive.models import ProactiveError
            if isinstance(exc, ProactiveError):
                reason = f"{exc.code}: {exc.message}"
            elif isinstance(exc, FileNotFoundError):
                reason = "Web page resources are missing."
            else:
                reason = f"{type(exc).__name__}: Web component initialization or serving failed."
            self._update_status(status="unavailable", error=reason)
        finally:
            with self._lock:
                self._loop = None
            status = self.get_status()
            self._update_status(
                status="unavailable" if status["status"] == "unavailable" else "stopped",
                http_ready=False, business_ready=False, todo_collaboration_enabled=False,
            )
            self._listening.set()

    async def _serve(self) -> None:
        with self._lock:
            self._loop = asyncio.get_running_loop()
        self._main_task = asyncio.current_task()
        self._stop_signal = asyncio.Event()
        listener: socket.socket | None = None
        server_task: asyncio.Task | None = None
        stop_task: asyncio.Task | None = None
        services_started = False
        client_host = None
        try:
            if self._stop_requested.is_set():
                return
            public_dir = self.public_dir or locate_public_directory()
            if self.services is not None:
                # close() must also clean partial initialization.
                services_started = True
                await self.services.initialize()
            listener = bind_listener(self.config.port)
            port = listener.getsockname()[1]
            from siada.acp_server.prompt_content import STDIO_FRAME_LIMIT
            from siada.agent_hub.proactive.web.transcribe import configure_transcribe_routes
            from siada_ui.acp_host import BrowserAcpHost
            client_host = BrowserAcpHost()

            def configure_routes(app: FastAPI) -> None:
                client_host.configure_routes(app, port)
                configure_transcribe_routes(app, port)
                if self.services is not None:
                    self.services.configure_routes(app)

            app = create_app(
                public_dir, port, self.get_status,
                configure_routes,
            )
            self._server = uvicorn.Server(uvicorn.Config(
                app, host="127.0.0.1", port=port, workers=1, reload=False,
                access_log=False, log_config=None, ws="websockets", timeout_graceful_shutdown=2,
                ws_max_size=STDIO_FRAME_LIMIT,
            ))
            server_task = asyncio.create_task(self._server.serve(sockets=[listener]))
            async with asyncio.timeout(10):
                while not self._server.started:
                    if server_task.done():
                        await server_task
                        raise RuntimeError("HTTP listener exited before startup")
                    await asyncio.sleep(0.01)
            if self._stop_requested.is_set():
                return
            start_services = getattr(self.services, "start", None)
            if callable(start_services):
                start_services()
            self._update_status(
                status="ready" if self.services is not None else "static_ready",
                port=port, url=f"http://127.0.0.1:{port}",
                port_changed=self.config.port not in {0, port},
                http_ready=True, business_ready=self.services is not None,
                todo_collaboration_enabled=self.services is not None and self.config.todo_collaboration_enabled,
            )
            self._listening.set()
            logger.info("V3 web page listener started on port %s", port)
            stop_task = asyncio.create_task(self._stop_signal.wait())
            done, _ = await asyncio.wait(
                {server_task, stop_task}, return_when=asyncio.FIRST_COMPLETED,
            )
            if server_task in done and not self._stop_requested.is_set():
                await server_task
                raise RuntimeError("HTTP listener exited unexpectedly")
        finally:
            self._update_status(http_ready=False, business_ready=False)
            if client_host is not None:
                await client_host.close()
            from siada.provider.provider_factory import stop_provider_admission
            stop_provider_admission()
            if services_started:
                try:
                    await asyncio.wait_for(self.services.close(), timeout=2)
                except Exception:
                    logger.exception("V3 business lifecycle cleanup failed")
                    self._update_status(
                        status="unavailable", error="V3 business lifecycle cleanup failed.",
                    )
            if self._server is not None:
                self._server.should_exit = True
            if server_task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(server_task), timeout=3)
                except (TimeoutError, asyncio.CancelledError):
                    server_task.cancel()
                    await asyncio.gather(server_task, return_exceptions=True)
                except Exception:
                    logger.exception("V3 HTTP server failed during cleanup")
                    self._update_status(status="unavailable", error="V3 HTTP server failed.")
            if stop_task is not None:
                stop_task.cancel()
                await asyncio.gather(stop_task, return_exceptions=True)
            if listener is not None:
                listener.close()
            self._server = None
            self._main_task = None
            self._stop_signal = None