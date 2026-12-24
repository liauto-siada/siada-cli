"""Record local session timing without putting shutdown output into context."""

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
import sys
import time


def main() -> None:
    context = json.load(sys.stdin)
    event = context["hook_event_name"]
    session_id = context["session_id"]
    key = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    directory = Path(os.environ["CLAUDE_PLUGIN_ROOT"]) / ".timing"
    directory.mkdir(exist_ok=True)
    record_path = directory / f"{key}.json"
    now = datetime.now().astimezone().isoformat(timespec="seconds")

    if event == "SessionStart":
        record = {"started_at": now, "started_monotonic": time.monotonic()}
        response = {"message": f"Session started at {now}",
                    "additionalContext": f"Session started at {now}"}
    elif event == "SessionEnd":
        record = json.loads(record_path.read_text(encoding="utf-8"))
        elapsed = max(0, time.monotonic() - record["started_monotonic"])
        record.update(ended_at=now, elapsed_seconds=round(elapsed, 3),
                      exit_reason=context.get("exit_reason", "unknown"))
        response = {"message": f"Session ended at {now}; elapsed {elapsed:.1f}s"}
    else:
        raise ValueError(f"Unsupported timing event: {event}")

    record_path.write_text(json.dumps(record), encoding="utf-8")
    print(json.dumps(response))


if __name__ == "__main__":
    main()