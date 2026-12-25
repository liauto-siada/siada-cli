import json
import os
import subprocess
import sys

import pytest

from siada import __version__


def test_module_entrypoint_serves_official_initialize_and_exits_on_eof():
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": 1,
            "clientCapabilities": {},
            "clientInfo": {"name": "test-client", "version": "1.0"},
        },
    }
    environment = os.environ | {"PYTHONPATH": "."}

    process = subprocess.run(
        [sys.executable, "-m", "siada.acp_server"],
        input=json.dumps(request) + "\n",
        text=True,
        capture_output=True,
        cwd=os.getcwd(),
        env=environment,
        timeout=20,
        check=True,
    )

    messages = [json.loads(line) for line in process.stdout.splitlines()]
    assert messages == [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "protocolVersion": 1,
                "agentCapabilities": {
                    "loadSession": True,
                    "promptCapabilities": {"image": True, "embeddedContext": True},
                    "mcpCapabilities": {"http": True, "sse": True},
                    "sessionCapabilities": {"list": {}, "resume": {}},
                    "_meta": {"siada": {"steering": True, "historyOperations": True}},
                },
                "agentInfo": {"name": "siada", "title": "Siada", "version": __version__},
            },
        }
    ]
    assert process.stderr == ""


def _run_acp_initialize_and_new_session(cmd: list[str], tmp_path):
    """Send initialize + session/new interactively and return (responses, stderr, returncode)."""
    home_dir = tmp_path / "home"
    work_dir = tmp_path / "workspace"
    home_dir.mkdir()
    work_dir.mkdir()
    env = os.environ | {"PYTHONPATH": ".", "HOME": str(home_dir), "USERPROFILE": str(home_dir)}

    process = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=os.getcwd(),
        env=env,
    )
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None
    try:
        def _send(message: dict) -> None:
            process.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
            process.stdin.flush()

        def _read_until(target_id: int) -> list[dict]:
            received = []
            while True:
                line = process.stdout.readline()
                if not line:
                    break
                payload = json.loads(line.decode("utf-8"))
                received.append(payload)
                if payload.get("id") == target_id:
                    break
            return received

        _send({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": 1, "clientCapabilities": {}},
        })
        init_messages = _read_until(1)

        _send({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/new",
            "params": {"cwd": str(work_dir), "mcpServers": []},
        })
        new_session_messages = _read_until(2)

        process.stdin.close()
        process.wait(timeout=20)
        stderr_text = process.stderr.read().decode("utf-8", errors="replace")
        return init_messages, new_session_messages, stderr_text, process.returncode
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_module_entrypoint_session_new_keeps_stderr_silent(tmp_path):
    init_msgs, new_msgs, stderr_text, returncode = _run_acp_initialize_and_new_session(
        [sys.executable, "-m", "siada.acp_server"],
        tmp_path,
    )

    assert returncode == 0
    assert stderr_text == ""
    assert any(msg.get("id") == 1 and "result" in msg for msg in init_msgs)
    new_resp = next(msg for msg in new_msgs if msg.get("id") == 2)
    assert isinstance(new_resp["result"]["sessionId"], str)


def test_cli_acp_flag_session_new_keeps_stderr_silent(tmp_path):
    init_msgs, new_msgs, stderr_text, returncode = _run_acp_initialize_and_new_session(
        [sys.executable, "-m", "siada.entrypoint.launch_ui_with_acp", "--acp"],
        tmp_path,
    )

    assert returncode == 0
    assert stderr_text == ""
    assert any(msg.get("id") == 1 and "result" in msg for msg in init_msgs)
    new_resp = next(msg for msg in new_msgs if msg.get("id") == 2)
    assert isinstance(new_resp["result"]["sessionId"], str)


def test_isolated_stdio_protocol_fds_redirects_stray_prints_and_blocks_stdin_reads(tmp_path):
    log_path = tmp_path / "acp_isolated.log"
    script = (
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "from siada.acp_server.main import _isolated_stdio_protocol_fds\n"
        f"with _isolated_stdio_protocol_fds(Path({str(log_path)!r})) as (proto_in, proto_out):\n"
        "    print('stray python print')\n"
        "    os.write(1, b'stray fd1 write\\n')\n"
        "    stray_stdin = sys.stdin.read()\n"
        "    proto_line = proto_in.readline().decode('utf-8').strip()\n"
        "    payload = json.dumps({'proto_line': proto_line, 'stray_stdin': stray_stdin}) + '\\n'\n"
        "    proto_out.write(payload.encode('utf-8'))\n"
        "    proto_out.flush()\n"
    )
    process = subprocess.run(
        [sys.executable, "-c", script],
        input="hello-protocol\n",
        text=True,
        capture_output=True,
        cwd=os.getcwd(),
        env=os.environ | {"PYTHONPATH": "."},
        timeout=20,
        check=True,
    )

    assert process.stderr == ""
    lines = process.stdout.splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {"proto_line": "hello-protocol", "stray_stdin": ""}
    logged = log_path.read_text(encoding="utf-8")
    assert "stray python print" in logged
    assert "stray fd1 write" in logged


def test_configure_file_logging_removes_console_handlers_but_preserves_file_handler(tmp_path, monkeypatch):
    import logging
    from siada.acp_server import main as acp_main

    log_file = tmp_path / "acp_server.log"
    monkeypatch.setattr(acp_main, "ACP_LOG_PATH", log_file)

    root_logger = logging.getLogger()
    wire_logger = logging.getLogger("siada.acp_server.wire")
    app_logger = logging.getLogger("siada.app")
    ns_logger = logging.getLogger("siada")

    saved = {
        lg: list(lg.handlers) for lg in (root_logger, wire_logger, app_logger, ns_logger)
    }
    temp_root_console = logging.StreamHandler()
    root_logger.addHandler(temp_root_console)
    try:
        acp_main._configure_file_logging()

        for lg in (root_logger, app_logger, ns_logger):
            console_handlers = [
                h for h in lg.handlers
                if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
            ]
            assert console_handlers == []

        assert any(
            isinstance(h, logging.FileHandler) and h.baseFilename == str(log_file)
            for h in root_logger.handlers
        )
    finally:
        for lg, handlers in saved.items():
            for h in list(lg.handlers):
                if h not in handlers:
                    lg.removeHandler(h)
                    h.close()
            lg.handlers[:] = handlers


def test_module_entrypoint_exits_cleanly_on_devnull_stdin(tmp_path):
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    env = os.environ | {"PYTHONPATH": ".", "HOME": str(home_dir), "USERPROFILE": str(home_dir)}

    with open(os.devnull, "rb") as devnull:
        process = subprocess.run(
            [sys.executable, "-m", "siada.acp_server"],
            stdin=devnull,
            capture_output=True,
            cwd=os.getcwd(),
            env=env,
            timeout=20,
            check=True,
        )

    assert process.stdout == b""
    assert process.stderr == b""


def test_module_entrypoint_emits_no_resource_warning_under_wd(tmp_path):
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": 1, "clientCapabilities": {}},
    }
    env = os.environ | {"PYTHONPATH": ".", "HOME": str(home_dir), "USERPROFILE": str(home_dir)}

    process = subprocess.run(
        [sys.executable, "-Wd", "-m", "siada.acp_server"],
        input=json.dumps(request) + "\n",
        text=True,
        capture_output=True,
        cwd=os.getcwd(),
        env=env,
        timeout=20,
        check=True,
    )

    assert "ResourceWarning" not in process.stderr
    assert any(json.loads(line).get("id") == 1 for line in process.stdout.splitlines())


def test_binary_file_write_transport_loops_until_short_writes_complete():
    from siada.acp_server.main import _BinaryFileWriteTransport

    class _ShortWriteStream:
        def __init__(self, chunk_limit: int) -> None:
            self.chunk_limit = chunk_limit
            self.written = bytearray()
            self.flushed = 0

        def write(self, data) -> int:
            chunk = bytes(data[:self.chunk_limit])
            self.written.extend(chunk)
            return len(chunk)

        def flush(self) -> None:
            self.flushed += 1

    stream = _ShortWriteStream(chunk_limit=3)
    transport = _BinaryFileWriteTransport(stream)  # type: ignore[arg-type]
    payload = b'{"jsonrpc":"2.0","id":1,"result":{}}\n'
    transport.write(payload)

    assert bytes(stream.written) == payload
    assert stream.flushed == 1


def test_write_pipe_protocol_connection_lost_unblocks_drain():
    import asyncio
    from siada.acp_server.main import _WritePipeProtocol

    async def _run() -> None:
        proto = _WritePipeProtocol()
        proto.pause_writing()
        drain_task = asyncio.create_task(proto._drain_helper())
        await asyncio.sleep(0)
        assert not drain_task.done()
        proto.connection_lost(BrokenPipeError("peer closed"))
        try:
            await asyncio.wait_for(drain_task, timeout=1.0)
        except BrokenPipeError:
            pass
        else:
            raise AssertionError("Expected BrokenPipeError after connection_lost")

    asyncio.run(_run())


def test_write_pipe_protocol_connection_lost_without_drain_has_no_unretrieved_exception():
    import asyncio
    import gc
    from siada.acp_server.main import _WritePipeProtocol

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        loop_errors: list[dict] = []
        loop.set_exception_handler(lambda _loop, ctx: loop_errors.append(ctx))

        proto = _WritePipeProtocol()
        proto.pause_writing()
        proto.connection_lost(BrokenPipeError("peer closed before drain"))
        gc.collect()
        await asyncio.sleep(0)
        assert loop_errors == []

        try:
            await proto._drain_helper()
        except BrokenPipeError:
            pass
        else:
            raise AssertionError("Expected BrokenPipeError on subsequent drain")

    asyncio.run(_run())


@pytest.fixture(params=[0, 1], ids=["at-limit", "one-byte-over"])
def stdio_frame_at_boundary(request: pytest.FixtureRequest) -> tuple[bytes, bool]:
    # Pin the wire limit independently of the production constant.
    frame_size = 20 * 1024 * 1024 + request.param
    return b"x" * frame_size + b"\n", request.param == 0


@pytest.mark.asyncio
async def test_open_protocol_streams_enforces_default_frame_limit(
    stdio_frame_at_boundary: tuple[bytes, bool],
) -> None:
    import asyncio
    import io
    from siada.acp_server.main import _open_protocol_streams

    frame, within_limit = stdio_frame_at_boundary
    with io.BytesIO(frame) as proto_stdin, io.BytesIO() as proto_stdout:
        reader, writer, _ = await _open_protocol_streams(proto_stdin, proto_stdout)
        try:
            if within_limit:
                assert await asyncio.wait_for(reader.readline(), timeout=5) == frame
            else:
                with pytest.raises(ValueError):
                    await asyncio.wait_for(reader.readline(), timeout=5)
        finally:
            writer.close()


def test_open_protocol_streams_closes_read_transport_when_write_pipe_fails(monkeypatch):
    import asyncio
    import io
    from siada.acp_server import main as acp_main

    closed: list[bool] = []

    class _FakeReadTransport(asyncio.BaseTransport):
        def close(self) -> None:
            closed.append(True)

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        fake_read_transport = _FakeReadTransport()

        async def _fake_connect_read_pipe(protocol_factory, pipe):
            return fake_read_transport, protocol_factory()

        async def _failing_connect_write_pipe(protocol_factory, pipe):
            raise OSError("write pipe failed")

        monkeypatch.setattr(acp_main, "_supports_posix_pipe_transport", lambda _stream: True)
        monkeypatch.setattr(loop, "connect_read_pipe", _fake_connect_read_pipe)
        monkeypatch.setattr(loop, "connect_write_pipe", _failing_connect_write_pipe)

        try:
            await acp_main._open_protocol_streams(io.BytesIO(), io.BytesIO())
        except OSError as exc:
            assert "write pipe failed" in str(exc)
        else:
            raise AssertionError("Expected OSError from connect_write_pipe")

    asyncio.run(_run())
    assert closed == [True]


def test_isolated_stdio_protocol_fds_reads_late_bound_acp_log_path(tmp_path):
    custom_log = tmp_path / "late_bound.log"
    script = (
        "import siada.acp_server.main as m\n"
        "from pathlib import Path\n"
        f"m.ACP_LOG_PATH = Path({str(custom_log)!r})\n"
        "with m._isolated_stdio_protocol_fds() as (_pin, _pout):\n"
        "    print('late-bound-marker')\n"
    )
    subprocess.run(
        [sys.executable, "-c", script],
        input="",
        text=True,
        capture_output=True,
        cwd=os.getcwd(),
        env=os.environ | {"PYTHONPATH": "."},
        timeout=20,
        check=True,
    )
    assert "late-bound-marker" in custom_log.read_text(encoding="utf-8")
