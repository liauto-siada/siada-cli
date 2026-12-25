"""Unit and end-to-end integration tests for Android Phone (ADB), Windows (Win32), and Live Web Console."""
from __future__ import annotations

import asyncio
import base64
import ctypes
import io
import json
from types import SimpleNamespace
from typing import Any, AsyncIterator

from PIL import Image
from starlette.testclient import TestClient

from skydive_agent.actions.android_executor import (
    AndroidExecutor,
    _DEVICE_DIMENSIONS,
    _normalize_screencap_png,
    capture_android_screen,
)
from skydive_agent.actions.executor import make_platform_executor, normalize_device_target
from skydive_agent.actions.parser import parse_action_line
from skydive_agent.actions.windows_executor import (
    KEYEVENTF_KEYUP,
    KEYEVENTF_UNICODE,
    WindowsExecutor,
    _INPUT,
    map_windows_coords,
    normalize_to_win32_absolute,
    resolve_windows_vk,
)
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.server import create_app
from skydive_agent.api.skydive_session import MEDIA_HEADER
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ScreenFrame


def _png_bytes(w: int, h: int, color: tuple[int, int, int] = (30, 140, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def _jpg_bytes(w: int, h: int, color: tuple[int, int, int] = (10, 10, 10)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def test_normalize_device_target_and_factory():
    assert normalize_device_target("phone") == "android"
    assert normalize_device_target("ANDROID") == "android"
    assert normalize_device_target("mobile") == "android"
    assert normalize_device_target("windows") == "windows"
    assert normalize_device_target("win32") == "windows"
    assert normalize_device_target("auto", platform_override="win32") == "windows"
    assert normalize_device_target("auto", platform_override="darwin") == "macos"

    assert type(make_platform_executor(target="phone")).__name__ == "AndroidExecutor"
    assert type(make_platform_executor(target="windows")).__name__ == "WindowsExecutor"
    assert type(make_platform_executor(target="phone", dry_run=True)).__name__ == "DryRunExecutor"


def test_android_capture_downscale_and_crlf_repair(monkeypatch):
    raw_png = _png_bytes(1080, 2400, (40, 200, 120))
    corrupted_crlf = raw_png.replace(b"\n", b"\r\n")
    assert _normalize_screencap_png(corrupted_crlf) == raw_png

    monkeypatch.setattr("skydive_agent.actions.android_executor.resolve_adb_binary", lambda _p="adb": "/usr/bin/adb")
    monkeypatch.setattr("skydive_agent.actions.android_executor.pick_android_serial", lambda s="", _a="adb": s or "emu-5554")
    monkeypatch.setattr(
        "subprocess.run",
        lambda cmd, **kw: SimpleNamespace(returncode=0, stdout=raw_png, stderr=b""),
    )

    frame = capture_android_screen(max_edge=1280, jpeg_quality=70, seq=7, serial="emu-5554")
    assert (frame.width, frame.height, frame.seq) == (576, 1280, 7)
    assert _DEVICE_DIMENSIONS["emu-5554"] == (1080, 2400)


def test_android_executor_touch_scroll_cjk_and_apps(monkeypatch):
    _DEVICE_DIMENSIONS["phone-1"] = (1080, 2400)
    monkeypatch.setattr("skydive_agent.actions.android_executor.resolve_adb_binary", lambda _p="adb": "/usr/bin/adb")
    monkeypatch.setattr("skydive_agent.actions.android_executor.pick_android_serial", lambda s="", _a="adb": "phone-1")

    shell_calls: list[str] = []
    has_adb_ime = {"on": True}

    async def fake_adb_shell(self, adb: str, target: str, shell_cmd: str, *, timeout: float = 8.0):
        shell_calls.append(shell_cmd)
        if shell_cmd == "ime list -a -s":
            return (0, "com.android.adbkeyboard/.AdbIME" if has_adb_ime["on"] else "com.google.android.inputmethod.latin", "")
        return (0, "Events injected: 1", "")

    monkeypatch.setattr(AndroidExecutor, "_adb_shell", fake_adb_shell)

    ex = AndroidExecutor(serial="phone-1", coord_space="pixel", app_open_wait_ms=0)
    portrait_frame = ScreenFrame(jpeg_bytes=b"", width=576, height=1280, seq=1)

    async def run_all():
        # Center click on 576x1280 -> physical (540, 1200) on 1080x2400
        r1 = await ex.execute(parse_action_line("click 288 640"), portrait_frame)
        assert r1.ok and shell_calls[-1] == "input tap 540 1200"

        # Landscape rotation auto-detection: 1280x576 frame flips cached (1080, 2400) -> (2400, 1080)
        landscape_frame = ScreenFrame(jpeg_bytes=b"", width=1280, height=576, seq=2)
        r_rot = await ex.execute(parse_action_line("click 640 288"), landscape_frame)
        assert r_rot.ok and shell_calls[-1] == "input tap 1200 540"

        # Switch back to portrait and test natural touchscreen scroll (dy < 0 => swipe finger UP)
        _DEVICE_DIMENSIONS["phone-1"] = (1080, 2400)
        r_scr = await ex.execute(parse_action_line("scroll 288 640 0 -5"), portrait_frame)
        assert r_scr.ok
        parts = shell_calls[-1].split()
        # `input swipe sx sy ex ey 280` -> ey < sy (finger moves UP to scroll content down)
        assert parts[:2] == ["input", "swipe"] and int(parts[5]) < int(parts[3])

        # CJK text via ADBKeyboard base64 broadcast
        r_cjk = await ex.execute(parse_action_line('type "你好世界"'), portrait_frame)
        assert r_cjk.ok
        expected_b64 = base64.b64encode("你好世界".encode("utf-8")).decode("ascii")
        assert f"ADB_INPUT_B64 --es msg {expected_b64}" in shell_calls[-1]

        # CJK fallback via Android 10+ native `cmd clipboard` + KEYCODE_PASTE when ADBKeyboard is absent
        ex2 = AndroidExecutor(serial="phone-1", coord_space="pixel", app_open_wait_ms=0)
        has_adb_ime["on"] = False
        r_clip = await ex2.execute(parse_action_line('type "测试粘贴"'), portrait_frame)
        assert r_clip.ok and "cmd clipboard set text" in shell_calls[-1] and "279" in shell_calls[-1]

        # App launch & navigation keys
        r_app = await ex.execute(parse_action_line('open_app "微信"'), portrait_frame)
        assert r_app.ok and "com.tencent.mm" in shell_calls[-1]
        r_back = await ex.execute(parse_action_line("press esc"), portrait_frame)
        assert r_back.ok and shell_calls[-1] == "input keyevent 4"
        r_copy = await ex.execute(parse_action_line("hotkey cmd+c"), portrait_frame)
        assert r_copy.ok and shell_calls[-1] == "input keyevent 278"

    asyncio.run(run_all())


def test_windows_struct_sizing_coord_mapping_and_unicode_encoding():
    # On 64-bit Python, Win32 INPUT struct MUST be 40 bytes (or 28 bytes on 32-bit)
    expected_size = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
    assert ctypes.sizeof(_INPUT) == expected_size

    frame = ScreenFrame(jpeg_bytes=b"", width=1280, height=720, seq=1)
    px, py = map_windows_coords(640, 360, frame=frame, primary_bounds=(0, 0, 2560, 1440), coord_space="pixel")
    assert (px, py) == (1280, 720)

    # Multi-monitor virtual desktop (-1920, 0, 4480, 1440): primary origin (0, 0) maps to ~28086
    ax, ay = normalize_to_win32_absolute(0, 720, (-1920, 0, 4480, 1440))
    assert 28080 <= ax <= 28095 and 32750 <= ay <= 32790

    # Cross-platform shortcut normalization: `cmd` in combo -> VK_CONTROL (0x11); standalone `cmd` -> VK_LWIN (0x5B)
    assert resolve_windows_vk("cmd", in_combo=True) == 0x11
    assert resolve_windows_vk("cmd", in_combo=False) == 0x5B
    assert resolve_windows_vk("f5", in_combo=False) == 0x74

    # UTF-16LE surrogate-pair Unicode key events (CJK + 4-byte emoji + newline)
    wex = WindowsExecutor()
    evts = wex._unicode_inputs("中🪂\n")
    # '中' = 1 UTF-16 unit (2 events), '🪂' = 2 UTF-16 surrogate units (4 events), '\n' = VK_RETURN down+up (2 events)
    assert len(evts) == 8
    assert evts[0].u.ki.wScan == ord("中") and (evts[0].u.ki.dwFlags & KEYEVENTF_UNICODE)
    assert evts[1].u.ki.dwFlags == (KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)
    assert evts[6].u.ki.wVk == 0x0D and evts[7].u.ki.wVk == 0x0D


class _PhoneTapLLM:
    def __init__(self) -> None:
        self.last_usage: dict[str, Any] = {}
        self.last_ttft_ms = 2.0
        self.seen_images: list[tuple[int, int]] = []
        self.step = 0

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.step += 1
        content = messages[-1]["content"]
        if isinstance(content, list):
            for part in reversed(content):
                if isinstance(part, dict) and part.get("type") == "image_url":
                    b64 = str(part["image_url"]["url"]).split(",", 1)[1]
                    with Image.open(io.BytesIO(base64.b64decode(b64))) as im:
                        self.seen_images.append(im.size)
                    break
        if self.step == 1:
            yield "click 288 640\n"
        else:
            yield 'say "已点击手机屏幕"\ndone "tapped phone"\n'

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        return LLMCallResult(content=json.dumps({"task_completed": True, "should_continue": False, "next_action_plan": ""}))

    async def aclose(self) -> None:
        return None


def test_web_console_and_session_android_phone_e2e(tmp_path, monkeypatch):
    _DEVICE_DIMENSIONS["emu-phone"] = (1080, 2400)
    phone_png = _png_bytes(1080, 2400, (20, 160, 200))
    tapped: list[str] = []

    monkeypatch.setattr("skydive_agent.actions.android_executor.resolve_adb_binary", lambda _p="adb": "/usr/bin/adb")
    monkeypatch.setattr("skydive_agent.actions.android_executor.pick_android_serial", lambda s="", _a="adb": s or "emu-phone")
    monkeypatch.setattr(
        "skydive_agent.api.server.list_android_devices",
        lambda _p="adb": [{"serial": "emu-phone", "state": "device", "detail": "Pixel_8"}],
    )
    monkeypatch.setattr(
        "skydive_agent.actions.android_executor.list_android_devices",
        lambda _p="adb": [{"serial": "emu-phone", "state": "device", "detail": "Pixel_8"}],
    )
    monkeypatch.setattr(
        "subprocess.run",
        lambda cmd, **kw: SimpleNamespace(returncode=0, stdout=phone_png, stderr=b""),
    )

    async def fake_adb_shell(self, adb: str, target: str, shell_cmd: str, *, timeout: float = 8.0):
        tapped.append(f"{target}:{shell_cmd}")
        return (0, "ok", "")

    monkeypatch.setattr(AndroidExecutor, "_adb_shell", fake_adb_shell)

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(tmp_path)
    cfg.context.persistent_desktop_memory = False
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = False
    cfg.agent.watch_max_edge = 1280
    cfg.agent.post_action_settle_ms = 0
    llm = _PhoneTapLLM()
    rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR(), history=HistoryStore(tmp_path, session_id="phone-e2e"))
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        # 1. Verify `/console` & `/phone` HTML UI and `/v1/device` target switching
        assert client.get("/console").status_code == 200
        assert "MiniSkydive Console" in client.get("/phone").text

        r_set = client.post("/v1/device", json={"device_target": "phone", "adb_serial": "emu-phone"})
        assert r_set.status_code == 200
        dev_info = r_set.json()
        assert dev_info["resolved_target"] == "android"
        assert dev_info["adb_devices"][0]["serial"] == "emu-phone"

        r_shot = client.get("/v1/device/screenshot.jpg")
        assert r_shot.status_code == 200 and r_shot.headers["content-type"] == "image/jpeg"
        with Image.open(io.BytesIO(r_shot.content)) as shot_im:
            assert shot_im.size == (576, 1280)

        # 2. Connect `/v1/session`, send a host desktop frame (must be ignored in phone mode!), and execute phone tap
        with client.websocket_connect("/v1/session") as ws:
            ws.send_json({"type": "session.create", "data": {"mode": "drive", "drive_consent": True}})
            assert ws.receive_json()["type"] == "session.created"
            assert ws.receive_json()["type"] == "computer.label.updated"

            # Host desktop 1470x956 frame must NOT override the 576x1280 Android portrait phone screen
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.1, 1) + _jpg_bytes(1470, 956))
            ws.send_json({"type": "input.text.append", "data": {"text": "点一下手机屏幕中间"}})

            saw_ripple = False
            for _ in range(50):
                ev = ws.receive_json()
                if ev["type"] == "touch.ripple":
                    saw_ripple = True
                if ev["type"] == "task.updated" and ev["data"]["state"] == "done":
                    break

            assert saw_ripple
            assert llm.seen_images[0] == (576, 1280)
            assert "emu-phone:input tap 540 1200" in tapped


def test_mcp_server_dynamic_phone_target(monkeypatch):
    from skydive_agent.mcp_server import SkydiveMCPServer

    _DEVICE_DIMENSIONS["mcp-phone"] = (1080, 2400)
    phone_png = _png_bytes(1080, 2400, (35, 160, 220))
    adb_calls: list[str] = []

    monkeypatch.setattr("skydive_agent.actions.android_executor.resolve_adb_binary", lambda _p="adb": "/usr/bin/adb")
    monkeypatch.setattr("skydive_agent.actions.android_executor.pick_android_serial", lambda s="", _a="adb": s or "mcp-phone")
    monkeypatch.setattr(
        "subprocess.run",
        lambda cmd, **kw: SimpleNamespace(returncode=0, stdout=phone_png, stderr=b""),
    )

    async def fake_adb_shell(self, adb: str, target: str, shell_cmd: str, *, timeout: float = 8.0):
        adb_calls.append(f"{target}:{shell_cmd}")
        return (0, "ok", "")

    monkeypatch.setattr(AndroidExecutor, "_adb_shell", fake_adb_shell)

    async def run():
        srv = SkydiveMCPServer()
        tools = (await srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}))["result"]["tools"]
        assert "target" in tools[0]["inputSchema"]["properties"]

        r_shot = await srv.handle_tool_call("computer_screenshot", {"target": "phone", "adb_serial": "mcp-phone", "max_edge": 1280})
        assert not r_shot["isError"] and "576x1280" in r_shot["content"][0]["text"]

        r_act = await srv.handle_tool_call("computer_action", {
            "target": "phone",
            "adb_serial": "mcp-phone",
            "commands": "click 288 640",
            "settle_ms": 0,
        })
        assert not r_act["isError"]
        assert "mcp-phone:input tap 540 1200" in adb_calls

    asyncio.run(run())


def test_android_screencap_shell_fallback_and_live_hotswitch_no_desktop_ink(tmp_path, monkeypatch):
    _DEVICE_DIMENSIONS["pixel-hot"] = (1080, 2400)
    crlf_png = _png_bytes(1080, 2400, (50, 180, 100)).replace(b"\n", b"\r\n")
    adb_log: list[str] = []

    monkeypatch.setattr("skydive_agent.actions.android_executor.resolve_adb_binary", lambda _p="adb": "/usr/bin/adb")
    monkeypatch.setattr("skydive_agent.actions.android_executor.pick_android_serial", lambda s="", _a="adb": s or "pixel-hot")

    def fake_run(cmd, **kw):
        if "devices" in cmd:
            return SimpleNamespace(returncode=0, stdout="List of devices attached\npixel-hot\tdevice model:Pixel\n", stderr="")
        if "size" in cmd:
            return SimpleNamespace(returncode=0, stdout="Physical size: 1080x2400\n", stderr="")
        if "exec-out" in cmd:
            return SimpleNamespace(returncode=1, stdout=b"", stderr=b"exec-out unsupported")
        return SimpleNamespace(returncode=0, stdout=crlf_png, stderr=b"")

    monkeypatch.setattr("subprocess.run", fake_run)

    # 1. Verify `exec-out` failure falls back cleanly to `adb shell screencap -p` with CRLF repair
    fr = capture_android_screen(max_edge=1280, serial="pixel-hot")
    assert (fr.width, fr.height) == (576, 1280)

    async def fake_adb_shell(self, adb: str, target: str, shell_cmd: str, *, timeout: float = 8.0):
        adb_log.append(shell_cmd)
        if shell_cmd == "ime list -a -s":
            return (0, "com.google.android.inputmethod.latin", "")
        return (0, "ok", "")

    monkeypatch.setattr(AndroidExecutor, "_adb_shell", fake_adb_shell)

    class _PhoneMatrixLLM:
        def __init__(self) -> None:
            self.last_usage: dict[str, Any] = {}
            self.last_ttft_ms = 2.0
            self.turn = 0

        async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
            self.turn += 1
            if self.turn == 1:
                yield 'open_app "微信"\nclick 288 640\ntype "你好MiniSkydive"\ncircle 288 640 60\npress back\n'
            else:
                yield 'done "ok"\n'

        async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
            return LLMCallResult(content=json.dumps({"task_completed": True, "should_continue": False, "next_action_plan": ""}))

        async def aclose(self) -> None:
            return None

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(tmp_path)
    cfg.context.persistent_desktop_memory = False
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = False
    cfg.agent.watch_max_edge = 1280
    cfg.agent.post_action_settle_ms = 0
    rt = SkyDiveRuntime(cfg, llm=_PhoneMatrixLLM(), asr=MockASR(), history=HistoryStore(tmp_path, session_id="hot"))
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        with client.websocket_connect("/v1/session") as ws:
            ws.send_json({"type": "session.create", "data": {"mode": "drive", "drive_consent": True}})
            assert ws.receive_json()["type"] == "session.created"
            assert ws.receive_json()["type"] == "computer.label.updated"

            ws.send_bytes(MEDIA_HEADER.pack(1, 0.1, 1) + _jpg_bytes(1470, 956))
            r_sw = client.post("/v1/device", json={"device_target": "phone", "adb_serial": "pixel-hot"})
            assert r_sw.status_code == 200 and r_sw.json()["resolved_target"] == "android"

            # Host desktop frames & meta while in phone mode must be ignored
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.2, 2) + _jpg_bytes(1470, 956))
            ws.send_json({"type": "media.frame.meta", "data": {"seq": 2, "width": 1470, "height": 956, "change_ratio": 0.6}})

            ws.send_json({"type": "input.text.append", "data": {"text": "在手机微信操作"}})
            desktop_ink_events = 0
            for _ in range(80):
                ev = ws.receive_json()
                if ev["type"] == "ink.draw":
                    desktop_ink_events += 1
                if ev["type"] == "task.updated" and ev["data"]["state"] == "done":
                    break

            assert desktop_ink_events == 0
            assert any("monkey -p com.tencent.mm" in c for c in adb_log)
            assert "input tap 540 1200" in adb_log
            assert any("cmd clipboard set text" in c and "你好MiniSkydive" in c for c in adb_log)
            assert any("input motionevent DOWN" in c for c in adb_log)
            assert "input keyevent 4" in adb_log

            r_mac = client.post("/v1/device", json={"device_target": "macos"})
            assert r_mac.status_code == 200 and r_mac.json()["resolved_target"] == "macos"
