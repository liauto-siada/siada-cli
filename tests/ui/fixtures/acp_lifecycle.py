"""Synthetic ACP processes exercising real subprocess shutdown boundaries."""

import json
import os
import signal
import subprocess
import sys
import time


def ready(pid: int) -> None:
    print(json.dumps({"jsonrpc": "2.0", "id": "ready", "result": {"pid": pid}}), flush=True)


mode = sys.argv[1]

if mode == "command":
    from siada.tools.coder.cmd_runner import _run_subprocess_core

    ready(os.getpid())
    _run_subprocess_core(
        popen_args=[sys.executable, "-c", "import time; time.sleep(120)"],
        shell=False, cwd=None, timeout=120, encoding="utf-8", verbose=False,
    )
elif mode == "completed-background":
    # The launcher finishes; the deliberately detached grandchild is no longer
    # an active descendant of the ACP process at stop time.
    launcher = subprocess.Popen(
        [sys.executable, "-c",
         "import subprocess,sys; "
         "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(120)'],"
         "start_new_session=True,stdin=subprocess.DEVNULL,"
         "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); print(p.pid)"],
        stdout=subprocess.PIPE, text=True,
    )
    pid = int(launcher.communicate()[0])
    ready(pid)
    for _ in sys.stdin:
        pass
elif mode == "graceful":
    ready(os.getpid())
    for _ in sys.stdin:
        pass
    print(json.dumps({"jsonrpc": "2.0", "id": "closed", "result": {"clean": True}}), flush=True)
else:
    if mode == "protocol-error":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child_code = (
        "import json,os,signal,time; "
        "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
        "print(json.dumps({'jsonrpc':'2.0','id':'ready','result':{'pid':os.getpid()}}),flush=True); "
        "time.sleep(120)"
    )
    subprocess.Popen(
        [sys.executable, "-c", child_code],
        start_new_session=mode in {"independent", "protocol-error"},
        stdin=subprocess.DEVNULL,
    )
    for raw in sys.stdin:
        message = json.loads(raw)
        if message.get("method") == "exit":
            os._exit(3)
        if message.get("method") == "invalid":
            print("invalid protocol", flush=True)
        if message.get("method") == "output":
            print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": "overflow"}), flush=True)
    if mode == "protocol-error":
        # Ignore both stdin EOF and SIGTERM, requiring forced termination.
        while True:
            time.sleep(1)