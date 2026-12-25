"""Bridge local pages to retained ACP channels in a daemon-owned worker."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import logging
import os
import secrets
import sys
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from time import time_ns
from urllib.parse import quote
from uuid import uuid4

import anyio
import psutil
from fastapi import FastAPI, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from siada.acp_server.prompt_content import STDIO_FRAME_LIMIT
from siada.foundation.workspace import get_default_code_workspace

COOKIE = "siada_acp_owner"
MAX_AGENT_MESSAGE_BYTES = 2 * 1024 * 1024
MAX_REPLAY_BYTES = 16 * 1024 * 1024
MAX_CLIENTS = 8
MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
ARTIFACT_PREVIEW_PATH = "/api/acp/file-preview"
ARTIFACT_PREVIEW_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data: blob:; font-src data:; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'self'; sandbox allow-scripts"
)
STOP_TIMEOUT = 2.0
GRACEFUL_STOP_TIMEOUT = 0.25
KILL_TIMEOUT = 1.0
logger = logging.getLogger(__name__)


def snapshot_processes(identity: psutil.Process | None) -> list[psutil.Process]:
    """Capture descendants before exit and surviving members of the ACP group."""
    if identity is None:
        return []
    processes = {}
    try:
        current = psutil.Process(identity.pid)
        if current != identity:
            # Never treat a reused PID as the old ACP process or group.
            return []
        processes[identity.pid] = identity
        processes.update((child.pid, child) for child in identity.children(recursive=True))
    except psutil.NoSuchProcess:
        pass
    if os.name != "nt":
        # Children can retain this group after their parent has exited.
        for process in psutil.process_iter():
            try:
                if os.getpgid(process.pid) == identity.pid:
                    processes[process.pid] = process
            except (ProcessLookupError, psutil.NoSuchProcess):
                continue
    return list(processes.values())


def live_processes(processes: list[psutil.Process]) -> list[psutil.Process]:
    """Check retained process identities without reaping asyncio's direct child."""
    live = []
    for process in processes:
        try:
            if process.is_running() and process.status() != psutil.STATUS_ZOMBIE:
                live.append(process)
        except psutil.NoSuchProcess:
            pass
    return live


def terminate_processes(processes: list[psutil.Process], *, force: bool = False) -> None:
    """psutil checks PID reuse before signalling each captured process."""
    for process in processes:
        try:
            if force:
                process.kill()
            else:
                process.terminate()
        except psutil.NoSuchProcess:
            pass


def resolve_artifact(workspace: str, file_path: str) -> Path:
    """Resolve a regular file within the session workspace."""
    root = Path(workspace).resolve(strict=True)
    candidate = Path(file_path)
    path = (candidate if candidate.is_absolute() else root / candidate).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise PermissionError("产物不在当前会话工作目录内。")
    return path


def read_artifact(path: Path) -> tuple[bytes, str, str]:
    """Read bounded artifact bytes and determine an inert media type."""
    with path.open("rb") as file:
        content = file.read(MAX_ARTIFACT_BYTES + 1)
    if len(content) > MAX_ARTIFACT_BYTES:
        raise ValueError("文件超过 16 MiB，请在工作目录中查看。")
    images = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
              ".gif": "image/gif", ".webp": "image/webp"}
    media_type = images.get(path.suffix.lower(), "application/octet-stream")
    if media_type == "application/octet-stream":
        try:
            content.decode("utf-8")
            if b"\0" not in content:
                media_type = "text/plain"
        except UnicodeError:
            pass
    return content, media_type, path.name


class ReplayCapacityError(ValueError):
    """The retained connection must stop before dropping authoritative output."""


def replay_request(message: dict) -> dict:
    """Retain attachment labels in replay without buffering the attachment bytes."""
    if message.get("method") != "session/prompt":
        return message
    params = message.get("params")
    blocks = params.get("prompt") if isinstance(params, dict) else None
    if not isinstance(blocks, list):
        return message
    labels = []
    for block in blocks:
        if isinstance(block, dict) and block.get("type") in {"image", "audio", "resource"}:
            resource = block.get("resource") if isinstance(block.get("resource"), dict) else block
            labels.append({
                "type": block["type"],
                "uri": resource.get("uri"),
                "mimeType": resource.get("mimeType"),
            })
        else:
            labels.append(block)
    return {**message, "params": {**params, "prompt": labels}}


@dataclass
class AgentConnection:
    """An ACP channel retained independently of its WebSocket subscribers."""

    process: asyncio.subprocess.Process
    channel: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None
    instance_id: str = field(default_factory=lambda: str(uuid4()))
    frames: list[dict] = field(default_factory=list)
    request_fingerprints: dict[str | int, bytes] = field(default_factory=dict)
    subscribers: set[asyncio.Queue] = field(default_factory=set)
    tasks: list[asyncio.Task] = field(default_factory=list)
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    replay_bytes: int = 0
    state: str = "running"
    error: str | None = None
    stop_message: str | None = None
    process_identity: psutil.Process | None = field(init=False, default=None, repr=False)
    cleanup_task: asyncio.Task | None = field(init=False, default=None, repr=False)

    def __post_init__(self) -> None:
        if self.channel is not None:
            return
        try:
            self.process_identity = psutil.Process(self.process.pid)
        except psutil.NoSuchProcess:
            pass

    @property
    def reader(self) -> asyncio.StreamReader:
        return self.channel[0] if self.channel is not None else self.process.stdout

    @property
    def writer(self) -> asyncio.StreamWriter:
        return self.channel[1] if self.channel is not None else self.process.stdin

    def publish(self, event: dict) -> None:
        for queue in tuple(self.subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # Disconnect a slow view, retaining the process and replay.
                self.subscribers.discard(queue)
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait({"type": "host/error", "message": "输出订阅落后，请重新连接。"})

    def record(self, direction: str, message: dict) -> None:
        size = len(json.dumps(message, ensure_ascii=False).encode())
        if self.replay_bytes + size > MAX_REPLAY_BYTES:
            raise ReplayCapacityError("当前会话输出超过恢复容量，请重新加载已保存会话。")
        self.replay_bytes += size
        frame = {"sequence": len(self.frames) + 1, "direction": direction, "message": message}
        if direction == "client" and message.get("method") in {"session/new", "session/prompt"}:
            frame["recordedAt"] = time_ns() // 1_000_000
        self.frames.append(frame)
        self.publish({"type": "host/frame", "frame": frame})


class BrowserAcpHost:
    """Own the web ACP worker and its client channels in the page server loop."""

    def __init__(self, *, command: tuple[str, ...] | None = None,
                 workspace: Path | None = None) -> None:
        self.command = command
        if workspace is None:
            workspace = get_default_code_workspace()
        self.workspace = workspace.resolve()
        self.owners: set[str] = set()
        self.connections: dict[tuple[str, str], AgentConnection] = {}
        self.lock = asyncio.Lock()
        self.closed = False
        self._worker: AgentConnection | None = None
        self._worker_endpoint: tuple[int, bytes] | None = None

    async def _spawn(self, command: tuple[str, ...]) -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            *command, cwd=self.workspace,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=MAX_AGENT_MESSAGE_BYTES + 1,
            start_new_session=os.name != "nt",
        )

    async def _shared_connection(self) -> AgentConnection:
        # The caller holds the host lock across worker and channel creation.
        worker = self._worker
        if worker is None or worker.process.returncode is not None:
            if worker is not None:
                await self._stop(worker)
            worker = AgentConnection(await self._spawn((sys.executable, "-m", "siada.acp_server.web_worker")))
            worker.tasks = [asyncio.create_task(self._drain_stderr(worker))]
            try:
                async with asyncio.timeout(25):
                    info = json.loads(await worker.reader.readline())
                if not isinstance(info, dict):
                    raise ValueError("ACP worker returned invalid startup data.")
                port, token = info.get("port"), info.get("token")
                if (type(port) is not int or not 0 < port <= 65535 or not isinstance(token, str)
                        or len(token) != 64 or any(c not in "0123456789abcdef" for c in token)):
                    raise ValueError("ACP worker returned invalid startup data.")
                self._worker = worker
                self._worker_endpoint = (port, token.encode("ascii"))
            except BaseException:
                await self._stop(worker)
                raise
        assert self._worker_endpoint is not None
        port, token = self._worker_endpoint
        writer = None
        try:
            async with asyncio.timeout(5):
                reader, writer = await asyncio.open_connection(
                    "127.0.0.1", port, limit=MAX_AGENT_MESSAGE_BYTES + 1,
                )
                writer.write(token)
                await writer.drain()
                if await reader.readline() != b"ready\n":
                    raise ValueError("ACP worker did not accept the channel.")
            return AgentConnection(worker.process, channel=(reader, writer))
        except BaseException:
            if writer is not None:
                writer.close()
            raise

    async def connection(self, owner: str, client_id: str) -> AgentConnection:
        async with self.lock:
            if self.closed:
                raise ValueError("客户端宿主已停止。")
            key = (owner, client_id)
            existing = self.connections.get(key)
            if existing and existing.state == "running":
                return existing
            if existing:
                await self._stop(existing)
                del self.connections[key]
            if self.command is None:
                connection = await self._shared_connection()
            else:
                if len(self.connections) >= MAX_CLIENTS:
                    raise ValueError("已达到客户端数量上限。")
                connection = AgentConnection(await self._spawn(self.command))
            self.connections[key] = connection
            connection.tasks = [asyncio.create_task(self._read(connection))]
            if connection.channel is None:
                connection.tasks += [
                    asyncio.create_task(self._drain_stderr(connection)),
                    asyncio.create_task(self._wait(connection)),
                ]
            return connection

    async def _read(self, connection: AgentConnection) -> None:
        try:
            while line := await connection.reader.readline():
                message = json.loads(line)
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    raise ValueError("Agent 返回了无效的 ACP 消息。")
                connection.record("agent", message)
        except (ValueError, UnicodeError, OSError) as exc:
            connection.error = str(exc) if isinstance(exc, ReplayCapacityError) else "Agent 输出协议无效。"
            connection.publish({"type": "host/error", "message": connection.error})
            self._start_cleanup(connection)
        finally:
            if connection.channel is not None:
                self._start_cleanup(connection)

    async def _drain_stderr(self, connection: AgentConnection) -> None:
        # ACP stdout carries protocol only; drain stderr without exposing
        # provider diagnostics or credentials to page clients.
        while await connection.process.stderr.read(8192):
            pass

    async def _wait(self, connection: AgentConnection) -> None:
        # Process.wait() can wait for inherited stdout/stderr even after exit.
        # Observe the parent independently so surviving group members get cleaned.
        while connection.process.returncode is None:
            await asyncio.sleep(0.01)
        if connection.cleanup_task is None:
            # Retain final protocol frames without waiting forever for pipe EOF.
            await asyncio.wait({connection.tasks[0]}, timeout=GRACEFUL_STOP_TIMEOUT)
            self._start_cleanup(connection)

    def _start_cleanup(self, connection: AgentConnection) -> asyncio.Task:
        if connection.cleanup_task is None:
            connection.state = "stopping"
            connection.cleanup_task = asyncio.create_task(self._cleanup(connection))
            connection.cleanup_task.add_done_callback(self._cleanup_finished)
        return connection.cleanup_task

    @staticmethod
    def _cleanup_finished(task: asyncio.Task) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("ACP process cleanup failed", exc_info=(type(error), error, error.__traceback__))

    async def _cleanup(self, connection: AgentConnection) -> None:
        if connection.channel is None:
            await self._cleanup_process(connection)
        else:
            writer = connection.writer
            try:
                with suppress(OSError, RuntimeError):
                    writer.write_eof()
                    await asyncio.wait({connection.tasks[0]}, timeout=STOP_TIMEOUT)
            finally:
                writer.close()
                for task in connection.tasks:
                    task.cancel()
                await asyncio.gather(*connection.tasks, return_exceptions=True)
                with suppress(OSError, TimeoutError):
                    await asyncio.wait_for(writer.wait_closed(), KILL_TIMEOUT)
        connection.state = "exited"
        if connection.stop_message is None:
            connection.publish({
                "type": "host/status", "state": "exited",
                "message": connection.error or "Siada 连接已结束，可重新连接并加载已保存会话。",
            })

    async def _cleanup_process(self, connection: AgentConnection) -> None:
        process = connection.process
        try:
            # This is a stop-time snapshot, not a registry for arbitrary crashes.
            # Capture independent tool sessions while their ACP parent still lives.
            targets = await asyncio.to_thread(snapshot_processes, connection.process_identity)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + STOP_TIMEOUT
            if process.stdin is not None:
                # Do not acquire write_lock: a writer may be blocked in drain().
                process.stdin.close()
            grace_deadline = loop.time() + GRACEFUL_STOP_TIMEOUT
            while process.returncode is None and loop.time() < grace_deadline:
                await asyncio.sleep(0.01)
            await asyncio.to_thread(terminate_processes, targets)
            remaining = await asyncio.to_thread(live_processes, targets)
            while remaining and loop.time() < deadline:
                await asyncio.sleep(0.02)
                remaining = await asyncio.to_thread(live_processes, remaining)
            # Parent exit does not imply descendant exit; escalate survivors too.
            if remaining:
                await asyncio.to_thread(terminate_processes, remaining, force=True)
                kill_deadline = loop.time() + KILL_TIMEOUT
                while remaining and loop.time() < kill_deadline:
                    await asyncio.sleep(0.02)
                    remaining = await asyncio.to_thread(live_processes, remaining)
                if remaining:
                    raise RuntimeError("ACP descendants did not exit after forced cleanup")
        finally:
            for task in connection.tasks:
                task.cancel()
            await asyncio.gather(*connection.tasks, return_exceptions=True)
            # asyncio.Process has no public close for its read-pipe transports.
            # Explicitly close them even if an untracked background child holds EOF.
            process._transport.close()
            await asyncio.wait_for(process.wait(), KILL_TIMEOUT)

    async def _stop(self, connection: AgentConnection) -> None:
        # View/release cancellation must not interrupt shared process cleanup.
        await asyncio.shield(self._start_cleanup(connection))

    async def close(self) -> None:
        async with self.lock:
            self.closed = True
            for connection in self.connections.values():
                connection.stop_message = "产品服务已停止。"
            await asyncio.gather(*(self._stop(c) for c in self.connections.values()))
            for connection in self.connections.values():
                connection.publish({"type": "host/status", "state": "exited", "message": connection.stop_message})
            self.connections.clear()
            self.owners.clear()
            if self._worker is not None:
                await self._stop(self._worker)
                self._worker = None
                self._worker_endpoint = None

    def clients(self, owner: str) -> list[dict]:
        return [{"clientId": client_id, "state": connection.state,
                 "connected": bool(connection.subscribers)}
                for (identity, client_id), connection in self.connections.items() if identity == owner]

    async def release(self, owner: str, client_id: str) -> bool:
        # A disconnected HTTP caller must not interrupt removal or notification.
        return await asyncio.shield(self._release(owner, client_id))

    async def _release(self, owner: str, client_id: str) -> bool:
        async with self.lock:
            key = (owner, client_id)
            connection = self.connections.get(key)
            if connection is None:
                return False
            # Report a stopped client only after its child and tool processes exit.
            connection.stop_message = "客户端已停止，已保存会话可重新加载。"
            await self._stop(connection)
            del self.connections[key]
            connection.publish({"type": "host/status", "state": "exited", "message": connection.stop_message})
            return True

    @staticmethod
    def session_workspace(connection: AgentConnection, session_id: str) -> str | None:
        requests: dict = {}
        workspace = None
        for frame in connection.frames:
            message = frame["message"]
            if frame["direction"] == "client" and message.get("method") in {"session/new", "session/load"}:
                requests[message.get("id")] = message
            elif frame["direction"] == "agent" and "result" in message and not message.get("error"):
                request = requests.get(message.get("id"))
                if request:
                    params = request.get("params") or {}
                    restored_id = (message["result"] or {}).get("sessionId", params.get("sessionId"))
                    if restored_id == session_id:
                        workspace = params.get("cwd")
        return workspace if isinstance(workspace, str) else None

    def configure_routes(self, app: FastAPI, port: int) -> None:
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

        @app.get("/api/acp/host")
        async def host_info(request: Request):
            owner = request.cookies.get(COOKIE)
            if owner not in self.owners:
                if len(self.owners) >= 128:
                    return JSONResponse({"message": "客户端身份数量超过上限。"}, status_code=503)
                owner = secrets.token_urlsafe(32)
                self.owners.add(owner)
            response = JSONResponse({"workspace": str(self.workspace), "protocolVersion": 1,
                                     "clients": self.clients(owner)})
            response.set_cookie(COOKIE, owner, httponly=True, samesite="strict", path="/api/acp")
            return response

        @app.get("/api/acp/clients")
        async def list_clients(request: Request):
            owner = request.cookies.get(COOKIE)
            if owner not in self.owners:
                return JSONResponse({"message": "客户端身份无效，请重新连接。"}, status_code=403)
            return {"clients": self.clients(owner)}

        @app.get("/api/acp/sessions")
        async def list_sessions(request: Request):
            if request.cookies.get(COOKIE) not in self.owners:
                return JSONResponse({"message": "客户端身份无效，请重新连接。"}, status_code=403)
            from siada.services.session_management import list_acp_sessions

            sessions = await asyncio.to_thread(list_acp_sessions)
            return {"sessions": [
                {
                    "sessionId": entry["session_id"], "cwd": entry["cwd"], "title": entry["title"],
                    "updatedAt": entry["updated_at"], "_meta": entry["meta"],
                }
                for entry in sessions
            ]}

        @app.delete("/api/acp/clients/{client_id}")
        async def stop_client(client_id: str, request: Request):
            owner = request.cookies.get(COOKIE)
            if owner not in self.owners:
                return JSONResponse({"message": "客户端身份无效，请重新连接。"}, status_code=403)
            if not await self.release(owner, client_id):
                return JSONResponse({"message": "客户端不存在。"}, status_code=404)
            return {"clients": self.clients(owner)}

        @app.get("/api/acp/mentions")
        async def mention_files(
            request: Request, client_id: str = Query(alias="clientId"),
            session_id: str = Query(alias="sessionId"), query: str = Query(default="", max_length=256),
        ):
            owner = request.cookies.get(COOKIE)
            connection = self.connections.get((owner, client_id)) if owner in self.owners else None
            workspace = self.session_workspace(connection, session_id) if connection else None
            if not workspace:
                return JSONResponse({"message": "请先连接并加载对应会话。"}, status_code=404)
            from siada.services.composer_mentions import file_candidates

            return {"items": await file_candidates(workspace, query)}

        @app.get("/api/acp/files")
        @app.get(ARTIFACT_PREVIEW_PATH)
        @app.get("/api/acp/file-location")
        async def artifact_file(
            request: Request, path: str, client_id: str = Query(alias="clientId"),
            session_id: str = Query(alias="sessionId"), download: bool = False,
        ):
            preview = request.url.path == ARTIFACT_PREVIEW_PATH and not download

            def unavailable(message: str, status: int) -> Response:
                if preview:
                    return PlainTextResponse(message, status_code=status)
                return JSONResponse({"message": message}, status_code=status)

            owner = request.cookies.get(COOKIE)
            if owner not in self.owners:
                return unavailable("客户端身份无效。", 403)
            connection = self.connections.get((owner, client_id))
            workspace = self.session_workspace(connection, session_id) if connection else None
            if workspace is None:
                return unavailable("请先连接并加载对应会话。", 404)
            try:
                target = await asyncio.to_thread(resolve_artifact, workspace, path)
                if request.url.path == "/api/acp/file-location":
                    return JSONResponse({"path": str(target)})
                content, media_type, name = await asyncio.to_thread(read_artifact, target)
            except PermissionError:
                return unavailable("文件不在当前会话工作目录内或不可读取。", 403)
            except (OSError, ValueError):
                return unavailable("文件不存在、不可读取或超过 16 MiB。", 404)
            if preview:
                if media_type == "text/plain" and Path(name).suffix.lower() in {".html", ".htm"}:
                    media_type = "text/html"
                if media_type == "application/octet-stream":
                    return unavailable("此文件格式无法预览，可下载后打开。", 415)
            disposition = "attachment" if download or media_type == "application/octet-stream" else "inline"
            return Response(content, media_type=media_type,
                            headers={"Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(name, safe='')}"})

        @app.websocket("/api/acp")
        async def browser(socket: WebSocket):
            host = socket.headers.get("host")
            owner = socket.cookies.get(COOKIE)
            client_id = socket.query_params.get("clientId", "")
            if (host not in hosts or socket.headers.get("origin") != f"http://{host}"
                    or owner not in self.owners or len(client_id) > 64
                    or not client_id or not all(c.isalnum() or c == "-" for c in client_id)):
                await socket.close(code=1008)
                return
            await socket.accept()
            try:
                connection = await self.connection(owner, client_id)
            except (ValueError, OSError):
                await socket.send_json({"type": "host/error", "message": "无法启动 ACP 客户端进程，请检查安装或连接数量。"})
                await socket.close(code=1011)
                return
            queue: asyncio.Queue = asyncio.Queue(maxsize=256)
            connection.subscribers.add(queue)
            snapshot = {"type": "host/snapshot", "instanceId": connection.instance_id,
                        "state": connection.state, "frames": list(connection.frames)}

            async def send() -> None:
                await socket.send_json(snapshot)
                while True:
                    event = await queue.get()
                    await socket.send_json(event)
                    if event["type"] in {"host/error", "host/status"}:
                        await socket.close(code=1011)
                        return

            async def receive() -> None:
                while True:
                    text = await socket.receive_text()
                    if len(text.encode()) >= STDIO_FRAME_LIMIT:
                        raise ValueError("ACP 请求超过大小限制。")
                    message = json.loads(text)
                    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                        raise ValueError("无效的 ACP 消息。")
                    async with connection.write_lock:
                        if connection.state != "running":
                            raise ValueError("客户端已停止。")
                        # The original request identity is kept across reconnects.
                        # A duplicate send must not execute a prompt twice.
                        if "method" in message and "id" in message:
                            request_id = message["id"]
                            if type(request_id) not in {str, int}:
                                raise ValueError("无效的 ACP 请求身份。")
                            fingerprint = sha256(json.dumps(
                                message, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                            ).encode()).digest()
                            previous = connection.request_fingerprints.get(request_id)
                            if previous is not None:
                                if previous != fingerprint:
                                    raise ValueError("ACP 请求身份重复。")
                                continue
                            connection.record("client", replay_request(message))
                            connection.request_fingerprints[request_id] = fingerprint
                        else:
                            connection.record("client", message)
                        # Forward the original frame, including attachment contents.
                        connection.writer.write((text + "\n").encode())
                        await connection.writer.drain()

            sender = asyncio.create_task(send())
            receiver = asyncio.create_task(receive())
            try:
                done, _ = await asyncio.wait({sender, receiver}, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    await task
            except asyncio.CancelledError:
                # Cancelling an ASGI view must not cancel its retained agent.
                pass
            except ReplayCapacityError as exc:
                connection.error = str(exc)
                self._start_cleanup(connection)
                await socket.send_json({"type": "host/error", "message": connection.error})
                await socket.close(code=1011)
            except (WebSocketDisconnect, RuntimeError, OSError, ValueError):
                if socket.client_state.name == "CONNECTED":
                    try:
                        await socket.close(code=1008)
                    except RuntimeError:
                        pass
            finally:
                connection.subscribers.discard(queue)
                sender.cancel()
                receiver.cancel()
                with anyio.CancelScope(shield=True):
                    await asyncio.gather(sender, receiver, return_exceptions=True)