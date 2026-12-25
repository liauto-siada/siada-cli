"""Zero-dependency MCP (Model Context Protocol) Stdio server for Skydive-Agent macOS computer-use.

Exposes Skydive-Agent's native macOS screen capture, Quartz mouse/keyboard/drawing
primitives, app/URL launching, and optional daemon task delegation over standard
JSON-RPC 2.0 stdio so Antigravity, Codex, Claude Code, and any MCP agent harness
can use macOS computer-use directly as an MCP toolset.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any

import httpx

from .actions.executor import (
    DryRunExecutor,
    MacOSExecutor,
    capture_macos_screen,
    capture_platform_screen,
    make_platform_executor,
    normalize_device_target,
)
from .actions.parser import parse_action_line
from .types import ScreenFrame

SERVER_NAME = "skydive-computer-use"
SERVER_VERSION = "0.1.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "computer_screenshot",
        "description": (
            "Capture the current screen (macOS desktop, Windows 10/11 desktop, or connected Android phone via ADB) "
            "as a JPEG image and return its exact pixel resolution (W x H). Use the returned W x H pixel coordinates "
            "directly with `computer_action`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_edge": {
                    "type": "integer",
                    "description": "Resize longest screen edge to at most this many pixels (default 1470).",
                    "default": 1470,
                },
                "jpeg_quality": {
                    "type": "integer",
                    "description": "JPEG quality 20..95 (default 65).",
                    "default": 65,
                },
                "save_path": {
                    "type": "string",
                    "description": "Optional absolute file path to also save the captured JPEG on disk.",
                },
                "target": {
                    "type": "string",
                    "description": "Optional target device override: 'auto' (default host OS), 'macos', 'windows', or 'android'/'phone'.",
                },
                "adb_serial": {
                    "type": "string",
                    "description": "Optional ADB device serial when `target` is 'android'/'phone'.",
                },
            },
        },
    },
    {
        "name": "computer_action",
        "description": (
            "Execute one or more GUI/touch commands on macOS, Windows 10/11, or Android Phone (ADB) in pixel coordinates "
            "matching the latest screenshot. "
            "Supported lines: `click X Y [left|right|middle]`, `double_click X Y`, `right_click X Y`, `move X Y`, "
            "`drag X1 Y1 X2 Y2`, `stroke X1 Y1 X2 Y2 ...`, `circle CX CY R`, `ellipse CX CY RX RY [ANGLE]`, "
            "`mouse_down X Y`, `mouse_up X Y`, `scroll X Y DX DY`, `type \"text\"`, `press KEY`, `hotkey KEY+KEY`, "
            "`open_app \"Name\"`, `open_url \"https://...\"`, `wait MS`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "commands": {
                    "oneOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"type": "string"}},
                    ],
                    "description": "Single command line, newline-separated block, or list of command lines.",
                },
                "return_screenshot": {
                    "type": "boolean",
                    "description": "Capture and return the updated screenshot after execution (default true).",
                    "default": True,
                },
                "settle_ms": {
                    "type": "integer",
                    "description": "Milliseconds to wait after GUI actions before capturing the updated screen (default 220).",
                    "default": 220,
                },
                "max_edge": {
                    "type": "integer",
                    "description": "Longest edge of the returned post-action screenshot (default 1470).",
                    "default": 1470,
                },
                "dry_run": {
                    "type": "boolean",
                    "description": "If true, validate & simulate commands without touching the real mouse/keyboard/phone.",
                    "default": False,
                },
                "target": {
                    "type": "string",
                    "description": "Optional target device override: 'auto', 'macos', 'windows', or 'android'/'phone'.",
                },
                "adb_serial": {
                    "type": "string",
                    "description": "Optional ADB device serial when `target` is 'android'/'phone'.",
                },
            },
            "required": ["commands"],
        },
    },
    {
        "name": "computer_open",
        "description": "Open an application by name/package or open a URL on macOS, Windows, or Android Phone.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app": {"type": "string", "description": "Application name or Android package, e.g. 'Google Chrome', '微信', 'Visual Studio Code'."},
                "url": {"type": "string", "description": "HTTP(S) URL to open directly."},
                "return_screenshot": {"type": "boolean", "default": True},
                "settle_ms": {"type": "integer", "default": 400},
                "target": {"type": "string", "description": "Optional target device override: 'auto', 'macos', 'windows', or 'android'/'phone'."},
                "adb_serial": {"type": "string", "description": "Optional ADB device serial when `target` is 'android'/'phone'."},
            },
        },
    },
    {
        "name": "computer_delegate",
        "description": (
            "Delegate a natural-language desktop goal to a running Skydive-Agent local daemon (default http://127.0.0.1:8790), "
            "or query daemon status when `goal` is omitted."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "Optional natural-language task to run autonomously via Skydive-Agent."},
                "brain_url": {"type": "string", "default": "http://127.0.0.1:8790"},
                "timeout_s": {"type": "number", "default": 60.0},
            },
        },
    },
]


class SkydiveMCPServer:
    """Stateful MCP tool executor sharing the latest screenshot coordinate space."""

    def __init__(self, *, dry_run: bool = False) -> None:
        self._dry_run = dry_run or os.environ.get("SKYDIVE_MCP_DRY_RUN", "").lower() in {"1", "true", "yes"}
        self._target = normalize_device_target(os.environ.get("SKYDIVE_TARGET", "auto"))
        self._adb_serial = os.environ.get("SKYDIVE_ADB_SERIAL", "") or os.environ.get("ANDROID_SERIAL", "")
        if self._dry_run:
            self._executor = DryRunExecutor()
        elif self._target == "macos":
            self._executor = MacOSExecutor(coord_space="pixel")
        else:
            self._executor = make_platform_executor(
                target=self._target,
                dry_run=False,
                coord_space="pixel",
                adb_serial=self._adb_serial,
            )
        self._latest_frame: ScreenFrame | None = None
        self._latest_target: str = self._target
        self._seq = 0
        self._executors: dict[tuple[str, str], Any] = {}

    def _resolve_call_target(self, args: dict[str, Any]) -> tuple[str, str]:
        raw_t = str(args.get("target") or "").strip()
        target = normalize_device_target(raw_t) if raw_t else self._target
        serial = str(args.get("adb_serial") or "").strip() or self._adb_serial
        return target, serial

    def _executor_for(self, target: str, serial: str):
        if self._dry_run:
            return DryRunExecutor()
        if target == self._target and serial == self._adb_serial:
            return self._executor
        key = (target, serial)
        ex = self._executors.get(key)
        if ex is None:
            ex = make_platform_executor(target=target, dry_run=False, coord_space="pixel", adb_serial=serial)
            self._executors[key] = ex
        return ex

    def _capture(
        self,
        max_edge: int = 1470,
        jpeg_quality: int = 65,
        *,
        target: str | None = None,
        adb_serial: str | None = None,
    ) -> ScreenFrame:
        self._seq += 1
        me = max(480, int(max_edge))
        jq = max(20, min(95, int(jpeg_quality)))
        eff_target = target or self._target
        eff_serial = self._adb_serial if adb_serial is None else adb_serial
        if eff_target == "macos":
            frame = capture_macos_screen(max_edge=me, jpeg_quality=jq, seq=self._seq)
        else:
            frame = capture_platform_screen(
                target=eff_target,
                max_edge=me,
                jpeg_quality=jq,
                seq=self._seq,
                adb_serial=eff_serial,
            )
        self._latest_frame = frame
        self._latest_target = eff_target
        return frame

    @staticmethod
    def _frame_content(frame: ScreenFrame, note: str = "") -> list[dict[str, Any]]:
        header = f"Screenshot seq={frame.seq} resolution={frame.width}x{frame.height} px (X in 0..{frame.width}, Y in 0..{frame.height})."
        if note:
            header = f"{note}\n{header}"
        return [
            {"type": "text", "text": header},
            {"type": "image", "data": base64.b64encode(frame.jpeg_bytes).decode("ascii"), "mimeType": frame.mime_type},
        ]

    async def handle_tool_call(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        args = arguments or {}
        try:
            if name == "computer_screenshot":
                eff_target, eff_serial = self._resolve_call_target(args)
                frame = self._capture(
                    max_edge=int(args.get("max_edge", 1470)),
                    jpeg_quality=int(args.get("jpeg_quality", 65)),
                    target=eff_target,
                    adb_serial=eff_serial,
                )
                note = ""
                if save_path := str(args.get("save_path") or "").strip():
                    p = Path(save_path).expanduser().resolve()
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(frame.jpeg_bytes)
                    note = f"Saved screenshot to {p}"
                return {"content": self._frame_content(frame, note), "isError": False}

            if name == "computer_action":
                eff_target, eff_serial = self._resolve_call_target(args)
                raw_cmds = args.get("commands")
                lines: list[str] = []
                if isinstance(raw_cmds, str):
                    lines = [ln for ln in raw_cmds.splitlines() if ln.strip()]
                elif isinstance(raw_cmds, list):
                    lines = [str(ln) for ln in raw_cmds if str(ln).strip()]
                if not lines:
                    return {"content": [{"type": "text", "text": "No commands provided."}], "isError": True}

                parsed = [c for ln in lines if (c := parse_action_line(ln)) is not None]
                if not parsed:
                    return {
                        "content": [{"type": "text", "text": f"Could not parse any valid command from: {lines!r}"}],
                        "isError": True,
                    }

                use_dry = bool(args.get("dry_run", False)) or self._dry_run
                exe = DryRunExecutor() if use_dry else self._executor_for(eff_target, eff_serial)
                if (self._latest_frame is None or self._latest_target != eff_target) and not use_dry:
                    try:
                        self._capture(max_edge=int(args.get("max_edge", 1470)), target=eff_target, adb_serial=eff_serial)
                    except Exception:
                        pass

                results_summary: list[str] = []
                all_ok = True
                for cmd in parsed:
                    res = await exe.execute(cmd, self._latest_frame)
                    if not res.ok:
                        all_ok = False
                    results_summary.append(f"{cmd.raw} -> {'OK' if res.ok else f'ERR({res.error})'} ({res.elapsed_ms:.0f}ms)")

                settle_ms = max(0, min(3000, int(args.get("settle_ms", 220))))
                if settle_ms > 0 and not use_dry:
                    await asyncio.sleep(settle_ms / 1000.0)

                summary_text = "\n".join(results_summary)
                if args.get("return_screenshot", True) and not use_dry:
                    frame = self._capture(max_edge=int(args.get("max_edge", 1470)), target=eff_target, adb_serial=eff_serial)
                    return {"content": self._frame_content(frame, summary_text), "isError": not all_ok}
                return {"content": [{"type": "text", "text": summary_text}], "isError": not all_ok}

            if name == "computer_open":
                app = str(args.get("app") or "").strip()
                url = str(args.get("url") or "").strip()
                cmds: list[str] = []
                if app:
                    cmds.append(f'open_app "{app}"')
                if url:
                    cmds.append(f'open_url "{url}"')
                if not cmds:
                    return {"content": [{"type": "text", "text": "Provide either `app` or `url`."}], "isError": True}
                fwd: dict[str, Any] = {
                    "commands": cmds,
                    "return_screenshot": bool(args.get("return_screenshot", True)),
                    "settle_ms": int(args.get("settle_ms", 400)),
                }
                if args.get("target"):
                    fwd["target"] = args["target"]
                if args.get("adb_serial"):
                    fwd["adb_serial"] = args["adb_serial"]
                return await self.handle_tool_call("computer_action", fwd)

            if name == "computer_delegate":
                base = str(args.get("brain_url") or "http://127.0.0.1:8790").rstrip("/")
                timeout_s = float(args.get("timeout_s", 60.0))
                goal = str(args.get("goal") or "").strip()
                async with httpx.AsyncClient(timeout=timeout_s) as client:
                    if not goal:
                        resp = await client.get(f"{base}/health")
                        return {"content": [{"type": "text", "text": resp.text}], "isError": resp.status_code >= 400}
                    resp = await client.post(f"{base}/v1/input/text", json={"text": goal, "wait": True})
                    return {"content": [{"type": "text", "text": resp.text}], "isError": resp.status_code >= 400}

            return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}
        except Exception as exc:
            return {"content": [{"type": "text", "text": f"Tool error ({name}): {exc}"}], "isError": True}

    async def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications carry no id and expect no reply
        if method and req_id is None:
            return None

        if method == "initialize":
            proto = str(params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
        if method == "tools/call":
            result = await self.handle_tool_call(str(params.get("name") or ""), params.get("arguments"))
            return {"jsonrpc": "2.0", "id": req_id, "result": result}

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


async def _serve_stdio() -> None:
    server = SkydiveMCPServer()
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=16 * 1024 * 1024)
    protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: protocol, sys.stdin)

    while True:
        raw = await reader.readline()
        if not raw:
            break
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        try:
            reply = await server.handle_message(msg)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            reply = {
                "jsonrpc": "2.0",
                "id": msg.get("id"),
                "error": {"code": -32603, "message": str(exc)},
            }
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()


def main() -> None:
    try:
        asyncio.run(_serve_stdio())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
