"""Observable lifecycle, tree permissions and loop ownership."""

import asyncio
from io import BytesIO
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from siada.services.agent_control import AgentControl, AgentControlError, get_agent_control
from siada.services.managed_agent_session import ManagedAgentSession


@pytest.mark.asyncio
async def test_first_agent_control_after_resume_reads_saved_tree(tmp_path, monkeypatch):
    from siada.services.agent_control import close_agent_control
    from siada.services.agent_protocol import dispatch_agent_request
    from siada.services.file_session import FileSession
    from siada.services.siada_runner import SiadaRunner

    root_id = "cold-resumed-root"
    store = FileSession(root_id, tmp_path)
    session = SimpleNamespace(
        session_id=root_id, openai_session=store, state=SimpleNamespace(agent_context=None),
    )
    child_id = "sa_restored"
    writer = AgentControl(root_id)
    writer.sender = lambda *_: None
    writer.bind_root(SimpleNamespace(session=session))
    child = ManagedAgentSession(child_id, writer.storage_dir / f"{child_id}.json")
    child.meta.update(rootId=root_id, parentId=root_id)
    writer.register(child_id, root_id, AsyncMock(), session=child)
    child.note("message", "Saved child progress")
    await writer.close(child_id)
    await writer.shutdown()

    agent = SimpleNamespace(name="synthetic-agent")
    context = SimpleNamespace(session=None, root_session_id=root_id)
    monkeypatch.setattr(SiadaRunner, "_build_agent_context", AsyncMock(return_value=context))
    monkeypatch.setattr(SiadaRunner, "_context_cache", {})
    try:
        context = await SiadaRunner.get_context(agent, session, str(tmp_path))
        roster = await dispatch_agent_request(context, {"rootId": root_id, "action": "list"})
        restored = next(view for view in roster["agents"] if view["agent_id"] == child_id)
        assert restored["parentId"] == root_id
        assert restored["status"] == "closed"
        assert "entries" not in restored
        history = await dispatch_agent_request(
            context, {"rootId": root_id, "agentId": child_id, "action": "resume"},
        )
        assert [entry["text"] for entry in history["entries"]] == ["Saved child progress"]
    finally:
        await close_agent_control(root_id)


@pytest.mark.asyncio
async def test_agent_roster_fits_stdio_frame_with_large_combined_history():
    from siada.io.acp.message_builder import ACPMessage
    from siada.io.acp.transport.stdio import StdioTransport

    control = AgentControl("root")
    tool_output = "x" * (3 * 1024 * 1024)
    for index in range(3):
        child_id = f"child-{index}"
        session = ManagedAgentSession(child_id)
        session.note("tool_output", tool_output)
        await session.enqueue(f"input-{index}", "Queued message", "user")
        control.register(child_id, "root", AsyncMock(), session=session)

    result = await control.user_request("list", "root")
    output = BytesIO()
    transport = StdioTransport(stdout=SimpleNamespace(buffer=output))
    await transport.connect()
    try:
        await transport.send(ACPMessage(method="context/agentResponse", params={
            "rootId": "root", "requestId": "roster", "result": result,
        }))
    finally:
        await transport.disconnect()

    agents = json.loads(output.getvalue()[1:])["params"]["result"]["agents"]
    assert [agent["agent_id"] for agent in agents] == ["root", "child-0", "child-1", "child-2"]
    assert all({"entries", "pending", "result", "error"}.isdisjoint(agent) for agent in agents)
    assert [agent["pendingCount"] for agent in agents] == [0, 1, 1, 1]
    detail = await control.user_request("get", "child-0")
    assert detail["entries"][0]["text"] == tool_output


@pytest.mark.asyncio
async def test_resume_pages_single_agent_history_with_bounded_stdio_frames():
    from siada.io.acp.message_builder import ACPMessage
    from siada.io.acp.transport.stdio import StdioTransport

    control = AgentControl("root")
    session = ManagedAgentSession("child")
    for index in range(48):
        session.note("message", f"{index}:" + "x" * (180 * 1024))
    oversized = "\x00" * (300 * 1024)
    session.note("message", oversized, entry_id="large")
    session.note("tool_output", "hidden tool output")
    control.register("child", "root", AsyncMock(), session=session)

    output = BytesIO()
    transport = StdioTransport(stdout=SimpleNamespace(buffer=output))
    await transport.connect()
    try:
        page = await control.user_request("resume", "child")
        assert page["historyBefore"] == 48
        assert page["entries"][0]["text"].endswith("[truncated for display]")
        assert page["entries"][1]["text"] == ""
        assert session.entries[48]["text"] == oversized
        session.note("message", "Appended while paging")
        indexes = []
        while True:
            await transport.send(ACPMessage(method="context/agentResponse", params={
                "rootId": "root", "requestId": "page", "result": page,
            }))
            indexes[0:0] = [entry["historyIndex"] for entry in page["entries"]]
            before = page["historyBefore"]
            if before is None:
                break
            page = await control.user_request("history", "child", before=before)
        assert indexes == list(range(50))
        assert max(map(len, output.getvalue().split(b"\n"))) < 300 * 1024
        for index in range(70):
            session.note("message", f"Short message {index}")
        recent = await control.user_request("resume", "child")
        assert recent["historyBefore"] == 57
        assert len(recent["entries"]) == 64
        with pytest.raises(AgentControlError, match="Invalid agent history cursor"):
            await control.user_request("history", "child", before=True)
    finally:
        await transport.disconnect()


@pytest.mark.asyncio
async def test_cold_resume_cannot_overwrite_live_resume_event(tmp_path):
    from siada.services.background_task_state import ActiveSessionError, stage_resume
    from siada.services.file_session import FileSession
    from siada.services.session_runtime_state import empty_state, load_state

    store = FileSession("active-root", tmp_path)
    saved, _ = stage_resume(store, empty_state(store.session_id))
    control = AgentControl(store.session_id)
    control.bind_root(SimpleNamespace(session=SimpleNamespace(openai_session=store)))
    try:
        with pytest.raises(ActiveSessionError, match="active in another Siada process"):
            stage_resume(store, saved)
        assert load_state(store.session_folder, store.session_id) == saved
    finally:
        await control.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["get", "resume"])
async def test_view_running_agent_does_not_wait_for_context_save(action, tmp_path, monkeypatch):
    control = AgentControl("root")
    control.sender = lambda *_: None
    started = asyncio.Event()
    release = asyncio.Event()
    session = ManagedAgentSession("child", tmp_path / "child.json")
    session.note("message", "Received progress")

    async def execute(_):
        started.set()
        await release.wait()
        return "done"

    control.register("child", "root", execute, session=session)
    task = control.start("child", "work")
    await started.wait()
    try:
        with monkeypatch.context() as patch:
            # Persistence can be blocked by an unrelated write; viewing is read-only.
            save = AsyncMock(side_effect=release.wait)
            patch.setattr(session, "save", save)
            snapshot = await asyncio.wait_for(control.user_request(action, "child"), timeout=0.5)
            assert snapshot["status"] == "running"
            assert snapshot["entries"][0]["text"] == "Received progress"
            assert not task.done()
            save.assert_not_called()
    finally:
        release.set()
        await task
        await control.shutdown()


@pytest.mark.asyncio
async def test_turn_cleanup_disposes_admissions_after_an_in_flight_write(tmp_path, monkeypatch):
    control = AgentControl("root")
    control.sender = lambda *_: None
    session = ManagedAgentSession("child", tmp_path / "child.json")
    write_started = asyncio.Event()
    release_write = asyncio.Event()
    cleanup_started = asyncio.Event()
    finish_admissions = session.finish_input_admissions
    items = [{"role": "user", "content": "Original task"}]
    writer = None

    async def blocked_save():
        write_started.set()
        await release_write.wait()

    async def finish():
        cleanup_started.set()
        await finish_admissions()

    async def execute(_):
        nonlocal writer
        writer = asyncio.create_task(session.admit_input("sdk-attempt", items))
        await write_started.wait()
        return "done"

    monkeypatch.setattr(session, "save", blocked_save)
    monkeypatch.setattr(session, "finish_input_admissions", finish)
    control.register("child", "root", execute, session=session)
    task = control.start("child", "Original task")
    try:
        await asyncio.wait_for(cleanup_started.wait(), timeout=5)
        assert session._admitted_inputs == {"sdk-attempt": items}
        with pytest.raises(AgentControlError, match="busy"):
            control.start("child", "Next task")
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
    finally:
        release_write.set()
        if writer is not None:
            await writer
    with pytest.raises(asyncio.CancelledError):
        await task
    assert control.snapshot("child").status == "cancelled"
    assert not session._admitted_inputs
    assert session._pending_input_admission_id is None
    assert await session.get_items() == items
    await control.shutdown()


@pytest.mark.asyncio
async def test_followup_busy_timeout_interrupt_and_close():
    control = AgentControl("root")
    started = asyncio.Event()
    release = asyncio.Event()
    seen = []

    async def execute(instruction):
        seen.append(instruction)
        started.set()
        await release.wait()
        return instruction.upper()

    control.register("child", "root", execute)
    first = control.start("child", "one")
    assert control.snapshot("child").status == "running"
    with pytest.raises(AgentControlError, match="busy"):
        control.start("child", "lost")
    await started.wait()
    assert (await control.wait("child", 0)).status == "running"
    assert not first.cancelled()
    await control.interrupt("child")
    assert first.cancelled()
    assert control.snapshot("child").status == "cancelled"
    release.set()
    assert await control.start("child", "two") == "TWO"
    assert seen == ["one", "two"]
    assert control.snapshot("child").turn_id == 2
    assert (await control.close("child")).status == "closed"
    with pytest.raises(AgentControlError, match="closed"):
        control.start("child", "three")


@pytest.mark.asyncio
async def test_waiter_cancellation_leaves_agent_running():
    control = AgentControl("root")
    release = asyncio.Event()
    control.register("child", "root", lambda _: release.wait())
    task = control.start("child", "work")
    waiter = asyncio.create_task(control.wait("child", 100))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert not task.done()
    await control.close("root")
    assert task.cancelled()


@pytest.mark.asyncio
async def test_tree_permissions_and_recursive_close():
    control = AgentControl("root")
    release = asyncio.Event()
    for agent_id, parent in [("a", "root"), ("b", "root"), ("grandchild", "a")]:
        control.register(agent_id, parent, lambda _: release.wait())
    for caller, target in [("a", "root"), ("a", "b"), ("a", "a"), ("grandchild", "a")]:
        with pytest.raises(AgentControlError, match="descendant"):
            control.authorize(caller, target)
    control.authorize("root", "grandchild")
    control.authorize("a", "grandchild")
    assert {a["agent_id"] for a in control.list_agents("a")} == {"a", "grandchild"}
    child = control.start("grandchild", "work")
    await asyncio.sleep(0)
    await control.close("a")
    assert child.cancelled()
    assert control.snapshot("grandchild").status == "closed"
    assert control.snapshot("b").status == "idle"


@pytest.mark.asyncio
async def test_failure_releases_turn_and_can_continue():
    control = AgentControl("root")

    async def execute(instruction):
        if instruction == "fail":
            raise RuntimeError("synthetic failure")
        return "ok"

    control.register("child", "root", execute)
    with pytest.raises(RuntimeError):
        await control.start("child", "fail")
    state = control.snapshot("child")
    assert state.status == "failed"
    assert "synthetic failure" in state.error
    assert await control.start("child", "retry") == "ok"
    assert control.snapshot("child").error == ""


@pytest.mark.asyncio
async def test_cancellation_before_first_instruction_and_capacity():
    control = AgentControl("root", max_agents=3)
    control.register("a", "root", lambda _: asyncio.sleep(100))
    control.register("b", "root", lambda _: asyncio.sleep(100))
    with pytest.raises(AgentControlError, match="capacity"):
        control.register("c", "root", lambda _: asyncio.sleep(100))
    task = control.start("a", "work")
    await control.interrupt("a")
    assert task.cancelled()
    assert control.snapshot("a").status == "cancelled"
    await control.close("b")
    control.register("c", "root", lambda _: asyncio.sleep(0))


@pytest.mark.asyncio
async def test_root_shares_lifecycle_and_runtime_isolation():
    root = get_agent_control("root")
    other = get_agent_control("other")
    assert root is get_agent_control("root")
    assert root is not other
    async with root.turn("root"):
        assert root.snapshot("root").status == "running"
        with pytest.raises(AgentControlError, match="running"):
            async with root.turn("root"):
                pass
    assert root.snapshot("root").status == "completed"

    def foreign_loop():
        async def check():
            assert get_agent_control("root") is not root
            with pytest.raises(AgentControlError, match="event loop"):
                root.snapshot("root")
        asyncio.run(check())

    await asyncio.to_thread(foreign_loop)


@pytest.mark.asyncio
async def test_running_capacity_root_interrupt_and_explicit_tree_close():
    control = AgentControl("root")
    started = asyncio.Event()
    tasks = []

    async def root_turn():
        async with control.turn("root"):
            for index in range(11):
                agent_id = f"child-{index}"
                parent = "root" if index < 10 else "child-0"
                control.register(agent_id, parent, lambda _: asyncio.sleep(100))
                tasks.append(control.start(agent_id, "work"))
            control.register("overflow", "root", lambda _: asyncio.sleep(100))
            with pytest.raises(AgentControlError, match="concurrent"):
                control.start("overflow", "work")
            started.set()
            await asyncio.sleep(100)

    root = asyncio.create_task(root_turn())
    await started.wait()
    root.cancel()
    with pytest.raises(asyncio.CancelledError):
        await root
    assert all(not task.done() for task in tasks)
    await control.close("root")
    assert all(task.cancelled() for task in tasks)


@pytest.mark.asyncio
async def test_close_blocks_new_descendants_during_cancellation_cleanup():
    control = AgentControl("root")
    started = asyncio.Event()

    async def execute(_):
        started.set()
        try:
            await asyncio.sleep(100)
        finally:
            with pytest.raises(AgentControlError, match="closed"):
                control.register("escaped", "child", lambda _: asyncio.sleep(100))

    control.register("child", "root", execute)
    task = control.start("child", "work")
    await started.wait()
    await control.close("child")
    assert task.cancelled()
    assert all(item["agent_id"] != "escaped" for item in control.list_agents())


@pytest.mark.asyncio
async def test_turn_cancellation_during_command_scope_cleanup_releases_running_status():
    import threading

    control = AgentControl("root")
    control.sender = lambda *_: None
    in_turn = asyncio.Event()
    in_cancel = threading.Event()
    release_cancel = threading.Event()

    async def root_turn():
        async with control.turn("root") as agent:
            original_cancel = agent.command_scope.cancel

            def slow_cancel():
                in_cancel.set()
                release_cancel.wait(timeout=2)
                original_cancel()

            agent.command_scope.cancel = slow_cancel
            in_turn.set()
            await asyncio.sleep(10)

    task = asyncio.create_task(root_turn())
    await in_turn.wait()
    task.cancel()
    while not in_cancel.is_set():
        await asyncio.sleep(0.01)
    # While command_scope.cancel() is still running, the turn remains reserved.
    assert control.snapshot("root").status == "running"
    with pytest.raises(AgentControlError, match="running"):
        async with control.turn("root"):
            pass
    # A second cancellation arrives while command_scope.cancel() is running.
    task.cancel()
    release_cancel.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert control.snapshot("root").status == "cancelled"
    # Subsequent turns must not fail with "Agent is running".
    async with control.turn("root"):
        assert control.snapshot("root").status == "running"
    assert control.snapshot("root").status == "completed"


@pytest.mark.asyncio
async def test_turn_publish_failure_does_not_leave_agent_stuck_running():
    control = AgentControl("root")
    fail_once = {"remaining": 1}

    def flaky_sender(_method, _params):
        if fail_once["remaining"] > 0:
            fail_once["remaining"] -= 1
            raise RuntimeError("publish boom")

    control.sender = flaky_sender
    with pytest.raises(RuntimeError, match="publish boom"):
        async with control.turn("root"):
            pass

    assert control.snapshot("root").status == "failed"
    async with control.turn("root"):
        assert control.snapshot("root").status == "running"
    assert control.snapshot("root").status == "completed"