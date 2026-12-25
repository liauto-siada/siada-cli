import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


def publish(directory, name, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as stream:
        json.dump(value, stream, ensure_ascii=False)
    os.replace(stream.name, directory / name)


def run(directory, executable, test_port=None):
    task = (directory / "prompt.txt").read_text(encoding="utf-8")
    workspace = directory / "workspace"
    env = {**os.environ, "SIADA_TASK_RESULT_DIR": str(directory)}
    try:
        if executable == "--fixture":
            code = run_fixture(directory, workspace, task)
        else:
            args = ["--no-daemon", "--no-check-update", "--workspace", str(workspace)]
            if test_port is not None:
                env["BASE_URL"] = f"http://127.0.0.1:{int(test_port)}/v1"
                env["API_KEY"] = "siada-local-test"
                args.extend([
                    "--provider", "default", "--model", "gpt-4o-mini",
                ])
            code = subprocess.call(
                [executable, *args, "--", task], cwd=workspace, env=env,
            )
    except OSError:
        code = 127
    publish(directory, "exit.json", {"code": code})


def final_text(items):
    for message in reversed(items):
        if message.get("role") == "user" or message.get("type") in ("function_call", "function_call_output"):
            break
        if message.get("role") != "assistant":
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = "\n".join(
                part["text"] for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
                and part.get("type") in ("text", "output_text")
            )
        if isinstance(content, str) and content.strip():
            return content.strip()[:100_000]
    return ""


def apply_hook(directory, payload, sessions_root):
    event = payload.get("hook_event_name")
    if event == "SessionStart":
        session_id = payload.get("session_id", "")
        workspace = payload.get("workspace", "")
        if (re.fullmatch(r"[a-zA-Z0-9_-]+", session_id)
                and Path(workspace).resolve() == directory / "workspace"):
            publish(directory, "session.json", {"id": session_id, "workspace": workspace})
        return
    if event not in ("UserPromptSubmit", "PostTurn") or (directory / "result.json").exists():
        return
    session_file = directory / "session.json"
    if not session_file.exists():
        return
    session = json.loads(session_file.read_text())
    project = hashlib.sha256(session["workspace"].encode("utf-8")).hexdigest()
    history = sessions_root / project / "sessions" / session["id"] / "api_history.json"
    items = json.loads(history.read_text()).get("items", []) if history.is_file() else []
    turn_file = directory / "turn.json"
    if event == "UserPromptSubmit":
        task = (directory / "prompt.txt").read_text(encoding="utf-8").strip()
        prompt = payload.get("user_prompt")
        if isinstance(prompt, str) and prompt.strip() == task:
            publish(directory, "turn.json", {"sessionId": session["id"], "offset": len(items)})
        else:
            turn_file.unlink(missing_ok=True)
        return
    if not turn_file.is_file():
        return
    turn = json.loads(turn_file.read_text())
    if turn["sessionId"] != session["id"]:
        return
    result = final_text(items[turn["offset"]:])
    if result:
        publish(directory, "result.json", {
            "version": 2, "taskId": directory.name, "sessionId": session["id"], "text": result,
        })


def hook():
    location = os.environ.get("SIADA_TASK_RESULT_DIR")
    if not location:
        return
    directory = Path(location)
    if directory.is_absolute() and (directory / "prompt.txt").is_file():
        apply_hook(directory, json.load(sys.stdin), Path.home() / ".siada-cli/data/tmp")


def run_fixture(directory, workspace, task):
    sessions = directory / "fixture-sessions"
    session_id = "fixture"
    workspace = str(workspace)
    apply_hook(directory, {
        "hook_event_name": "SessionStart", "session_id": session_id, "workspace": workspace,
    }, sessions)
    apply_hook(directory, {"hook_event_name": "UserPromptSubmit", "user_prompt": task}, sessions)
    print(f"Siada fixture is running: {task}", flush=True)
    time.sleep(3)
    project = hashlib.sha256(workspace.encode("utf-8")).hexdigest()
    folder = sessions / project / "sessions" / session_id
    folder.mkdir(parents=True)
    publish(folder, "api_history.json", {"items": [
        {"role": "user", "content": task},
        {"role": "assistant", "content": f"Fixture result for {task}"},
    ]})
    apply_hook(directory, {"hook_event_name": "PostTurn"}, sessions)
    return 0


if __name__ == "__main__":
    if len(sys.argv) in (4, 5) and sys.argv[1] == "run":
        run(Path(sys.argv[2]), sys.argv[3], *sys.argv[4:])
    else:
        hook()