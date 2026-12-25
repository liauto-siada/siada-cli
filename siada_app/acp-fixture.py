"""Local stdio ACP fixture for Siada desktop tests."""

import base64
import json
import os
import sys
import threading
import uuid

session_id = str(uuid.uuid4())
session_workspace = os.getcwd()
cli_workspace = os.path.dirname(session_workspace)
active_prompt = None
turns = 0
used_sessions = set()
model = "fixture-standard"
lock = threading.RLock()
COMMANDS = [
    {"name": "help", "description": "Fixture help"},
    {"name": "compact", "description": "Fixture compact"},
    *[
        {"name": f"extra-{index:02d}", "description": "Fixture scrollbar row"}
        for index in range(12)
    ],
    {"name": "status", "description": "Fixture status"},
]

def model_options():
    return [{"type": "select", "category": "model", "id": "model", "currentValue": model,
             "options": [{"value": "fixture-standard", "name": "Fixture Standard"},
                         {"value": "fixture-fast", "name": "Fixture Fast", "description": "Local fast model"}]}]


def send(**message):
    wire = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode() + b"\n"
    with lock:
        # Deliberately split in the middle of the multibyte text when possible.
        index = wire.find("答".encode())
        split = index + 1 if index >= 0 else len(wire) // 2
        sys.stdout.buffer.write(wire[:split])
        sys.stdout.buffer.flush()
        sys.stdout.buffer.write(wire[split:])
        sys.stdout.buffer.flush()


def activity(kind, target=None, **fields):
    send(method="session/update", params={
        "sessionId": target or session_id,
        "update": {"sessionUpdate": kind, **fields},
    })


def chunk(text, target=None):
    activity("agent_message_chunk", target, content={"type": "text", "text": text})


def finish(text, request_id, large_details):
    global active_prompt
    with lock:
        if active_prompt != request_id:
            return
        for tool_id in (f"{request_id}-read", f"{request_id}-read-next", f"{request_id}-search", f"{request_id}-search-next"):
            result = [] if large_details and tool_id == f"{request_id}-read" else [
                {"type": "content", "content": {"type": "text", "text": "Fixture tool result"}},
            ]
            activity("tool_call_update", toolCallId=tool_id, status="completed",
                     content=result)
        chunk(text)
        send(id=request_id, result={"stopReason": "end_turn"})
        active_prompt = None


def continue_turn(text, request_id, number, selected_model):
    with lock:
        if active_prompt != request_id:
            return
        chunk(" response")
        activity("agent_thought_chunk", content={"type": "text", "text": "**Fixture "})
        activity("agent_thought_chunk", content={
            "type": "text", "text": "thought** with `inline code`\n\nMore *reasoning* details",
        })
        large_details = text.startswith("Home local question")
        if large_details:
            for part in ("\n\n" + "x" * 3000, "x" * 3000, "Hidden thought suffix"):
                activity("agent_thought_chunk", content={"type": "text", "text": part})
        activity("tool_call", toolCallId=f"{request_id}-read", title="Fixture read", status="in_progress",
                 rawInput={"path": "notes/today.md"})
        if large_details:
            activity("tool_call_update", toolCallId=f"{request_id}-read", status="in_progress", content=[
                {"type": "content", "content": {
                    "type": "text", "text": "Fixture tool result\n" + "y" * (270 * 1024) + "Hidden tool suffix",
                }},
            ])
        activity("tool_call", toolCallId=f"{request_id}-read-next", title="Fixture read", status="in_progress",
                 rawInput={"path": "notes/tomorrow.md"})
        activity("tool_call", toolCallId=f"{request_id}-search", title="Fixture search", status="in_progress",
                 rawInput={"query": "notes"})
        if text == "Fixture wait":
            return
        chunk("Fixture second response")
        activity("agent_thought_chunk", content={"type": "text", "text": "Fixture second thought"})
        activity("tool_call", toolCallId=f"{request_id}-search-next", title="Fixture search", status="in_progress",
                 rawInput={"query": "tomorrow"})
        chunk(f"答 {number}：")
        schedule(0.4, finish, f"{text} [{selected_model}]", request_id, large_details)


def schedule(delay, callback, *args):
    timer = threading.Timer(delay, callback, args)
    timer.daemon = True
    timer.start()


for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    request_id = request.get("id")
    params = request.get("params", {})
    with lock:
        if method == "initialize":
            assert params["protocolVersion"] == 1
            send(id=request_id, result={
                "protocolVersion": 1, "agentInfo": {"name": "fixture"},
                "agentCapabilities": {"promptCapabilities": {"image": True, "embeddedContext": True},
                                      "loadSession": True, "sessionCapabilities": {"list": {}},
                                      "_meta": {"siada": {"steering": True, "conversationStatus": True}}},
            })
        elif method == "session/new":
            assert isinstance(params["mcpServers"], list)
            if params["mcpServers"]:
                assert [server["name"] for server in params["mcpServers"]] == ["siada-desktop"]
            assert os.path.isdir(params["cwd"])
            session_id = str(uuid.uuid4())
            session_workspace = params["cwd"]
            activity("available_commands_update", availableCommands=COMMANDS)
            send(id=request_id, result={"sessionId": session_id, "configOptions": model_options()})
        elif method == "session/list":
            send(id=request_id, result={"sessions": [
                {"sessionId": session_id, "cwd": session_workspace, "title": "Current fixture",
                 "updatedAt": "2026-01-03T10:00:00Z",
                 "_meta": {"siada": {"sessionSource": "desktop", "empty": False}}},
                {"sessionId": "fixture-history", "cwd": session_workspace, "title": "Fixture history",
                 "updatedAt": "2026-01-02T10:00:00Z",
                 "_meta": {"siada": {"sessionSource": "desktop", "empty": False}}},
                *[
                    {"sessionId": f"fixture-scroll-{index:02d}", "cwd": session_workspace,
                     "title": f"Fixture scroll {index:02d}", "updatedAt": "2026-01-02T12:00:00Z",
                     "_meta": {"siada": {"sessionSource": "desktop", "empty": False}}}
                    for index in range(20)
                ],
                {"sessionId": "fixture-cli", "cwd": cli_workspace, "title": "Fixture CLI",
                 "updatedAt": "2026-01-04T10:00:00Z",
                 "_meta": {"siada": {"sessionSource": "cli", "empty": False}}},
                {"sessionId": "fixture-empty", "cwd": session_workspace, "title": "Fixture empty",
                 "_meta": {"siada": {"sessionSource": "desktop", "empty": True}}},
                {"sessionId": "fixture-lark", "cwd": session_workspace, "title": "Fixture Lark",
                 "_meta": {"siada": {"sessionSource": "lark", "empty": False}}},
            ]})
        elif method == "session/load":
            session_id = params["sessionId"]
            session_workspace = params["cwd"]
            model = "fixture-standard"
            activity("available_commands_update", availableCommands=COMMANDS)
            activity("user_message_chunk", content={"type": "text", "text": "Restored fixture question"})
            chunk("Restored fixture answer")
            send(id=request_id, result={"configOptions": model_options()})
        elif method == "_session/steer":
            send(id=request_id, result={"accepted": active_prompt is not None})
        elif method == "_session/status":
            used = params["sessionId"] in used_sessions
            send(id=request_id, result={
                "balance": "83.25%", "contextTokens": 8200 if used else None,
                "contextLimit": 188000, "contextCompactionThreshold": 128000,
                "tokensPerSecond": 42 if used else None, "ttftP90Seconds": 0.38 if used else None,
                "cacheHitPercent": 76 if used else None,
            })
        elif method == "_session/model_options":
            assert params["sessionId"] == session_id
            send(id=request_id, result={"configOptions": model_options()})
        elif method == "session/set_config_option":
            assert params["sessionId"] == session_id and params["configId"] == "model"
            assert params["value"] in ("fixture-standard", "fixture-fast")
            model = params["value"]
            send(id=request_id, result={"configOptions": model_options()})
        elif method == "session/prompt":
            assert params["sessionId"] == session_id
            turns += 1
            used_sessions.add(session_id)
            blocks = params["prompt"]
            journal_context = [block["text"] for block in blocks
                               if block.get("text", "").startswith("<siada-journal-context>")]
            prefixes = ("<siada-journal-context>", "<siada-journal-location>")
            blocks = [block for block in blocks if not block.get("text", "").startswith(prefixes)]
            text = next((block["text"] for block in blocks if block["type"] == "text"), "")
            if text == "Default ACP question":
                assert len(journal_context) == 1 and "siada-journal skill" in journal_context[0]
            if text == "Fixture file attachments":
                assert [block["type"] for block in blocks] == ["text", "image", "resource", "resource"]
                assert base64.b64decode(blocks[1]["data"]).startswith(b"\x89PNG")
                assert blocks[2]["resource"]["text"] == "Fixture document content"
                assert base64.b64decode(blocks[3]["resource"]["blob"]) == b"%PDF-fixture"
            elif text == "Fixture large attachment":
                assert len(base64.b64decode(blocks[1]["resource"]["blob"])) == 12 * 1024 * 1024
            else:
                assert [block["type"] for block in blocks] == ["text"]
            if text == "Fixture error":
                send(id=request_id, error={"code": -32000, "message": "Fixture error"})
                continue
            if text == "Fixture code copy":
                chunk("```bash\nopen -n \"$HOME/Downloads/Siada.app\"\n"
                      "  printf '%s\\n' '中文 <>&'\n```\n\n"
                      "```text\nsecond block\n```")
                send(id=request_id, result={"stopReason": "end_turn"})
                continue
            if text == "Fixture exit":
                sys.exit(3)
            active_prompt = request_id
            if text == "Fixture silence":
                continue
            if text == "Fixture consent":
                activity("plan", entries=[{"content": "Read fixture", "status": "in_progress", "priority": "high"}])
                send(id="fixture-consent", method="session/request_permission", params={
                    "sessionId": session_id, "toolCall": {"title": "Read fixture"},
                    "options": [{"optionId": "once", "name": "允许本次", "kind": "allow_once"}],
                })
                continue
            chunk("WRONG SESSION", "other-session")
            chunk("Fixture intermediate")
            send(id="fixture-permission", method="session/request_permission", params={"sessionId": session_id})
            schedule(0.65, continue_turn, text, request_id, turns, model)
        elif method == "session/cancel":
            assert params["sessionId"] == session_id
            if active_prompt is not None:
                chunk("LATE CHUNK")
                send(id=active_prompt, result={"stopReason": "cancelled"})
                active_prompt = None
        elif request_id == "fixture-consent":
            assert request["result"]["outcome"] == {"outcome": "selected", "optionId": "once"}
            chunk("Fixture consent confirmed")
            send(id=active_prompt, result={"stopReason": "end_turn"})
            active_prompt = None
        elif request_id == "fixture-permission":
            assert request["result"]["outcome"]["outcome"] == "cancelled"