"""Synthetic tasks behind Siada's real ACP SDK adapter for transport tests."""

import asyncio
import json
import os
from pathlib import Path

from acp import run_agent
from acp.helpers import start_tool_call, update_tool_call, update_agent_message_text, update_agent_thought_text
from acp.schema import AgentMessageChunk, ResourceContentBlock, EmbeddedResourceContentBlock, TextResourceContents

from siada.acp_server.acp_agent import SiadaAcpAgent
from siada.services.background_task_state import ActiveSessionError
from siada.support.message_classifier import strip_desktop_prompt_context

root = Path.cwd()
sessions = {}
steering = {}
agent = None
test_journal_context = os.environ.get("SIADA_TEST_JOURNAL_CONTEXT") == "1"


def create_session(session_id, cwd, *_):
    sessions[session_id] = {"cwd": cwd, "messages": []}
    steering[session_id] = []


def steer(session_id, text, request_id=None):
    steering.setdefault(session_id, []).append(text)


def restore_session(session_id, cwd, *_):
    if (root / f"{session_id}.active").exists():
        raise ActiveSessionError("This session is active in another Siada process.")
    sessions[session_id] = json.loads((root / f"{session_id}.json").read_text())


def listing(cwd=None):
    entries = {**{p.stem: json.loads(p.read_text()) for p in root.glob("*.json")}, **sessions}
    return [{"session_id": key, "cwd": value["cwd"],
             "title": (value["messages"][0]["content"][:80]
                       if test_journal_context and value["messages"] else "Synthetic conversation")}
            for key, value in entries.items() if not cwd or value["cwd"] == cwd]


async def turn(session_id, prompt):
    saved_prompt = prompt
    # Opt-in browser tests retain the merged model input for history replay,
    # while synthetic task dispatch/answers use only the literal task.
    if test_journal_context:
        prompt = strip_desktop_prompt_context(prompt)
    if prompt == "fail":
        raise RuntimeError("Synthetic task failure")
    if prompt == "crash":
        os._exit(3)
    current = sessions[session_id]
    current["messages"].append({"role": "user", "content": saved_prompt})
    (root / f"{session_id}.json").write_text(json.dumps(current))
    if prompt == "wait":
        yield update_agent_thought_text("Synthetic reasoning")
        yield update_agent_message_text("正在等待")
        while not (root / "release").exists():
            for addition in steering.setdefault(session_id, []):
                current["messages"].append({"role": "user", "content": addition})
                yield update_agent_message_text("已应用追加指令：" + addition)
            steering[session_id].clear()
            await asyncio.sleep(0.01)
    if prompt == "permission":
        permission = await agent._conn.request_permission(
            session_id,
            options=[{"optionId": "allow", "name": "允许", "kind": "allow_once"}],
            tool_call={"toolCallId": "approval", "title": "Synthetic approval", "status": "pending"},
        )
        if permission.outcome.outcome != "selected":
            yield update_agent_message_text("已拒绝")
            return
    if prompt == "tool":
        yield start_tool_call(tool_call_id="write", title="Synthetic file write", status="in_progress")
        (Path(current["cwd"]) / "proof.txt").write_text("Synthetic tool output")
        yield update_tool_call(tool_call_id="write", status="completed",
                               raw_output="Synthetic tool output")
    if prompt == "artifacts":
        path = Path(current["cwd"]) / "plan.md"
        path.write_text("# Synthetic plan\n\nA reviewable result.")
        (path.parent / "interactive page.html").write_text(
            """<!doctype html><meta charset=utf-8><h1>Interactive preview</h1>
            <p id="result"></p><script>
            try {
              parent.document.title = 'Compromised';
            } catch {
              document.querySelector('#result').textContent = 'Isolated script ran';
            }
            </script>""",
            encoding="utf-8",
        )
        yield update_agent_message_text(f"[查看方案]({path}) [外部产物](https://example.invalid/result)")
        yield update_agent_message_text(
            " [交互页](interactive%20page.html) [缺失文件](missing.html)",
        )
        yield AgentMessageChunk(session_update="agent_message_chunk", content=ResourceContentBlock(
            type="resource_link", uri=path.as_uri(), name="本地方案",
        ))
        yield AgentMessageChunk(session_update="agent_message_chunk", content=EmbeddedResourceContentBlock(
            type="resource", resource=TextResourceContents(uri="memory:///embedded.md", text="# Embedded result"),
        ))
    result = "完成：" + prompt
    current["messages"].append({"role": "assistant", "content": result})
    (root / f"{session_id}.json").write_text(json.dumps(current))
    yield update_agent_message_text(result)


async def main():
    global agent
    agent = SiadaAcpAgent(
        turn, create_session, session_lister=listing, session_restorer=restore_session,
        history_lister=lambda session_id: sessions[session_id]["messages"],
        saved_history_lister=lambda session_id, cwd: json.loads(
            (root / f"{session_id}.json").read_text()
        )["messages"],
        model_lister=lambda: ["synthetic-a", "synthetic-b"],
        model_getter=lambda _: "synthetic-a", model_setter=lambda *_: None,
        steerer=steer,
    )
    await run_agent(agent, use_unstable_protocol=True)


if __name__ == "__main__":
    asyncio.run(main())