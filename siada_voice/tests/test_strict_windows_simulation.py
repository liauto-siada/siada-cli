"""Strict full-stack simulation & binary verification tests for Windows (.exe, Win32 GDI/SendInput/Esc, and live Floating Client)."""
from __future__ import annotations

import asyncio
import ctypes
import io
import json
import socket
import struct
import sys
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator

import pytest
import uvicorn
from PIL import Image

from skydive_agent.actions import esc_monitor as esc_mod
from skydive_agent.actions.esc_monitor import GlobalEscMonitor
from skydive_agent.actions.parser import parse_action_line
from skydive_agent.actions import windows_executor as win_mod
from skydive_agent.actions.windows_executor import (
    INPUT_KEYBOARD,
    INPUT_MOUSE,
    KEYEVENTF_KEYUP,
    KEYEVENTF_UNICODE,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_RIGHTDOWN,
    MOUSEEVENTF_RIGHTUP,
    MOUSEEVENTF_WHEEL,
    WindowsExecutor,
    _INPUT,
    capture_windows_screen,
)
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.server import create_app
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ScreenFrame

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "windows"))
import miniskydive_win  # noqa: E402


def _inspect_pe64(raw: bytes) -> dict[str, int]:
    """Parse DOS + COFF + OptionalHeader64 fields from a Windows PE32+ executable."""
    assert raw[:2] == b"MZ", "Missing DOS MZ header"
    pe_off = struct.unpack_from("<I", raw, 0x3C)[0]
    assert raw[pe_off : pe_off + 4] == b"PE\x00\x00", "Missing PE\\0\\0 signature"
    machine, num_sections = struct.unpack_from("<HH", raw, pe_off + 4)
    opt_off = pe_off + 24
    magic = struct.unpack_from("<H", raw, opt_off)[0]
    # In PE32+ (0x20B), Subsystem is at OptionalHeader + 68
    subsystem = struct.unpack_from("<H", raw, opt_off + 68)[0]
    return {
        "machine": machine,
        "sections": num_sections,
        "magic": magic,
        "subsystem": subsystem,
    }


def test_compiled_windows_exe_pe64_headers_and_zero_secrets():
    setup_exe = REPO_ROOT / "dist" / "MiniSkydive-Windows-x64-Setup.exe"
    win_zip = REPO_ROOT / "dist" / "MiniSkydive-Windows-x64.zip"
    assert setup_exe.is_file(), f"Missing {setup_exe}; run ./windows/package_windows.sh"
    assert win_zip.is_file(), f"Missing {win_zip}; run ./windows/package_windows.sh"

    setup_bytes = setup_exe.read_bytes()
    setup_pe = _inspect_pe64(setup_bytes)
    assert setup_pe["machine"] == 0x8664, "Setup.exe must be x86-64 (0x8664)"
    assert setup_pe["magic"] == 0x20B, "Setup.exe must be 64-bit PE32+ (0x20B)"
    assert setup_pe["subsystem"] == 3, "Setup.exe should use console subsystem (3) for install progress"
    env_local = REPO_ROOT / ".env.local"
    if env_local.is_file():
        for raw_ln in env_local.read_text(encoding="utf-8").splitlines():
            if "TOKEN=" in raw_ln or "KEY=" in raw_ln:
                secret_val = raw_ln.split("=", 1)[1].strip().strip('"').strip("'")
                if len(secret_val) >= 8:
                    assert secret_val.encode() not in setup_bytes, "Local secret leaked into Setup.exe!"

    with zipfile.ZipFile(win_zip, "r") as zf:
        names = set(zf.namelist())
        assert "MiniSkydive-Windows/MiniSkydive.exe" in names
        assert "MiniSkydive-Windows/windows/miniskydive_win.py" in names
        assert "MiniSkydive-Windows/assets/MiniSkydive.ico" in names
        assert "MiniSkydive-Windows/models/silero_vad.onnx" in names
        for n in names:
            assert not n.endswith(".env.local"), f"Secret file leaked into zip: {n}"

        launcher_bytes = zf.read("MiniSkydive-Windows/MiniSkydive.exe")
        launcher_pe = _inspect_pe64(launcher_bytes)
        assert launcher_pe["machine"] == 0x8664
        assert launcher_pe["magic"] == 0x20B
        assert launcher_pe["subsystem"] == 2, "MiniSkydive.exe MUST be WINDOWS_GUI subsystem (2) so no black console flashes!"


class _FakeWin32Env:
    """Stateful Win32 User32 + Gdi32 + Shcore simulator exercising real ctypes memory buffers."""

    def __init__(self, width: int = 640, height: int = 360) -> None:
        self.width = width
        self.height = height
        self.dib_buf = ctypes.create_string_buffer(width * height * 4)
        # Fill virtual screen with BGRA=(210, 130, 45, 255) => RGB=(45, 130, 210)
        pixel = bytes([210, 130, 45, 255]) * (width * height)
        ctypes.memmove(self.dib_buf, pixel, len(pixel))

        self.sent_inputs: list[dict[str, Any]] = []
        self.esc_down = False
        self.window_styles: dict[int, int] = {101: 0x00000008}
        self.dpi_aware = False

        env = self

        class User32:
            def SetProcessDpiAwarenessContext(self, _ctx: Any) -> int:
                env.dpi_aware = True
                return 1

            def SetProcessDPIAware(self) -> int:
                env.dpi_aware = True
                return 1

            def GetSystemMetrics(self, idx: int) -> int:
                if idx in (0, 78):
                    return env.width
                if idx in (1, 79):
                    return env.height
                return 0

            def GetDC(self, _hwnd: int) -> int:
                return 11

            def ReleaseDC(self, _hwnd: int, _hdc: int) -> int:
                return 1

            def SendInput(self, count: int, arr: Any, cb_size: int) -> int:
                assert cb_size == ctypes.sizeof(_INPUT)
                for i in range(count):
                    item = arr[i]
                    if item.type == INPUT_MOUSE:
                        env.sent_inputs.append({
                            "type": "mouse",
                            "dx": item.u.mi.dx,
                            "dy": item.u.mi.dy,
                            "data": item.u.mi.mouseData,
                            "flags": item.u.mi.dwFlags,
                            "tag": item.u.mi.dwExtraInfo,
                        })
                    elif item.type == INPUT_KEYBOARD:
                        env.sent_inputs.append({
                            "type": "key",
                            "vk": item.u.ki.wVk,
                            "scan": item.u.ki.wScan,
                            "flags": item.u.ki.dwFlags,
                            "tag": item.u.ki.dwExtraInfo,
                        })
                return count

            def GetAsyncKeyState(self, vk: int) -> int:
                if vk == 0x1B and env.esc_down:
                    return 0x8000
                return 0

            def GetParent(self, hwnd: int) -> int:
                return hwnd

            def GetWindowLongW(self, hwnd: int, _idx: int) -> int:
                return env.window_styles.get(hwnd, 0)

            def SetWindowLongW(self, hwnd: int, _idx: int, val: int) -> int:
                env.window_styles[hwnd] = val
                return val

        class Gdi32:
            def CreateCompatibleDC(self, _hdc: int) -> int:
                return 22

            def CreateDIBSection(self, _hdc: int, _bmi: Any, _usage: int, bits_ptr_ref: Any, _sec: Any, _off: int) -> int:
                ptr_obj = ctypes.cast(bits_ptr_ref, ctypes.POINTER(ctypes.c_void_p))
                ptr_obj[0] = ctypes.addressof(env.dib_buf)
                return 33

            def SelectObject(self, _hdc: int, obj: int) -> int:
                return obj

            def BitBlt(self, *_args: Any) -> int:
                return 1

            def DeleteObject(self, _obj: int) -> int:
                return 1

            def DeleteDC(self, _hdc: int) -> int:
                return 1

        class Shcore:
            def SetProcessDpiAwareness(self, _level: int) -> int:
                env.dpi_aware = True
                return 0

        self.windll = SimpleNamespace(user32=User32(), gdi32=Gdi32(), shcore=Shcore())


def test_strict_win32_gdi_capture_sendinput_and_esc_monitor(monkeypatch):
    fake = _FakeWin32Env(640, 360)
    monkeypatch.setattr(win_mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(esc_mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "windll", fake.windll, raising=False)
    win_mod._DPI_INITIALIZED = False
    # Force pure Win32 GDI BitBlt capture path by blocking optional `mss`
    monkeypatch.setitem(sys.modules, "mss", None)
    monkeypatch.setattr(win_mod.shutil, "which", lambda cmd: cmd if cmd == "notepad.exe" else None)

    # 1. Test real GDI CreateDIBSection + BitBlt + BGRA->RGB JPEG pipeline
    shot = capture_windows_screen(max_edge=320, jpeg_quality=90, seq=3)
    assert (shot.width, shot.height, shot.seq) == (320, 180, 3)
    assert fake.dpi_aware is True
    with Image.open(io.BytesIO(shot.jpeg_bytes)) as im:
        r, g, b = im.convert("RGB").getpixel((160, 90))
        assert abs(r - 45) <= 8 and abs(g - 130) <= 8 and abs(b - 210) <= 8, f"BGRA channel mismatch: got RGB=({r},{g},{b})"

    # 2. Test every WindowsExecutor action & balance of down/up input events
    started_files: list[str] = []
    monkeypatch.setattr("os.startfile", lambda p: started_files.append(str(p)), raising=False)

    ex = WindowsExecutor(app_open_wait_ms=0, coord_space="pixel")
    ref_frame = ScreenFrame(jpeg_bytes=shot.jpeg_bytes, width=320, height=180, seq=3)

    async def run_actions():
        for raw in (
            "click 160 90",
            "right_click 80 45",
            "double_click 240 135",
            "drag 40 40 280 140",
            "scroll 160 90 0 -5",
            "circle 160 90 30",
            'type "测试Win11🪂\\n"',
            "hotkey cmd+c",
            'open_app "记事本"',
            'open_url "miniskydive.github.io"',
        ):
            cmd = parse_action_line(raw)
            assert cmd is not None, raw
            res = await ex.execute(cmd, ref_frame)
            assert res.ok, f"{raw} failed: {res.error}"

    asyncio.run(run_actions())

    assert "notepad.exe" in started_files
    assert "https://miniskydive.github.io" in started_files

    # Verify balanced mouse buttons & modifiers (zero stuck keys!)
    left_downs = sum(1 for e in fake.sent_inputs if e["type"] == "mouse" and (e["flags"] & MOUSEEVENTF_LEFTDOWN))
    left_ups = sum(1 for e in fake.sent_inputs if e["type"] == "mouse" and (e["flags"] & MOUSEEVENTF_LEFTUP))
    right_downs = sum(1 for e in fake.sent_inputs if e["type"] == "mouse" and (e["flags"] & MOUSEEVENTF_RIGHTDOWN))
    right_ups = sum(1 for e in fake.sent_inputs if e["type"] == "mouse" and (e["flags"] & MOUSEEVENTF_RIGHTUP))
    assert left_downs == left_ups >= 5
    assert right_downs == right_ups == 1

    # Verify negative wheel scroll (-5 * 120 = -600 -> uint32 0xFFFFFDA8)
    wheels = [e for e in fake.sent_inputs if e["type"] == "mouse" and (e["flags"] & MOUSEEVENTF_WHEEL)]
    assert len(wheels) == 1 and wheels[0]["data"] == ((-600) & 0xFFFFFFFF)

    # Verify Ctrl down & up around 'C' for `hotkey cmd+c`
    ctrl_downs = [e for e in fake.sent_inputs if e["type"] == "key" and e["vk"] == 0x11 and not (e["flags"] & KEYEVENTF_KEYUP)]
    ctrl_ups = [e for e in fake.sent_inputs if e["type"] == "key" and e["vk"] == 0x11 and (e["flags"] & KEYEVENTF_KEYUP)]
    assert len(ctrl_downs) == len(ctrl_ups) == 1

    # 3. Test Windows GlobalEscMonitor: synthetic Esc ignored, physical single & double Esc detected!
    esc_events: list[bool] = []

    async def run_esc_test():
        mon = GlobalEscMonitor(asyncio.get_running_loop(), lambda is_dbl: esc_events.append(is_dbl))
        assert mon.start() is True
        try:
            # Synthetic `press esc` from WindowsExecutor sets `_LAST_SYNTHETIC_ESC_AT`
            await ex.execute(parse_action_line("press esc"), ref_frame)
            fake.esc_down = True
            await asyncio.sleep(0.06)
            fake.esc_down = False
            await asyncio.sleep(0.05)
            assert esc_events == [], f"Synthetic Esc should be ignored, got {esc_events}"

            # Wait past 200ms synthetic guard window, then press physical Esc twice!
            await asyncio.sleep(0.22)
            fake.esc_down = True
            await asyncio.sleep(0.06)
            fake.esc_down = False
            await asyncio.sleep(0.08)
            fake.esc_down = True
            await asyncio.sleep(0.06)
            fake.esc_down = False
            await asyncio.sleep(0.08)
            assert esc_events == [False, True], f"Expected [single, double] Esc, got {esc_events}"
        finally:
            mon.stop()

    asyncio.run(run_esc_test())


class _RecordingTk:
    """Headless Tkinter widget & canvas recorder exercising 100% of MiniSkydiveWindowsClient UI code."""

    def __init__(self) -> None:
        self.created_items: dict[int, dict[str, Any]] = {}
        self.deleted_ids: list[int] = []
        self._next_id = 1
        self.dialogs: list[Any] = []
        self.buttons_by_text: dict[str, Any] = {}
        self.entries: list[Any] = []
        self.radiobuttons: list[Any] = []

        recorder = self

        class Widget:
            def __init__(self, master: Any = None, **kw: Any) -> None:
                self.master = master
                self.kw = dict(kw)
                self._val = ""
                self.packed = False
                self.bindings: dict[str, Any] = {}
                if "text" in kw and "command" in kw:
                    recorder.buttons_by_text[str(kw["text"])] = self

            def pack(self, **_kw: Any) -> None:
                self.packed = True

            def pack_forget(self) -> None:
                self.packed = False

            def bind(self, seq: str, fn: Any) -> None:
                self.bindings[seq] = fn

            def configure(self, **kw: Any) -> None:
                self.kw.update(kw)
                if "text" in kw and "command" in self.kw:
                    recorder.buttons_by_text[str(kw["text"])] = self

            def title(self, _t: str) -> None: pass
            def overrideredirect(self, _b: bool) -> None: pass
            def attributes(self, *_a: Any) -> None: pass
            def wm_attributes(self, *_a: Any) -> None: pass
            def geometry(self, _g: str) -> None: pass
            def update_idletasks(self) -> None: pass
            def winfo_id(self) -> int: return 101
            def winfo_x(self) -> int: return 200
            def winfo_y(self) -> int: return 800

            def insert(self, _idx: Any, txt: str) -> None:
                self._val = txt

            def get(self) -> str:
                return self._val

            def delete(self, first: Any, _last: Any = None) -> None:
                if first == "all":
                    recorder.deleted_ids.extend(list(recorder.created_items.keys()))
                    recorder.created_items.clear()
                elif isinstance(first, int):
                    recorder.deleted_ids.append(first)
                    recorder.created_items.pop(first, None)
                else:
                    self._val = ""

            def _alloc(self, kind: str, args: Any, kw: Any) -> int:
                cid = recorder._next_id
                recorder._next_id += 1
                recorder.created_items[cid] = {"kind": kind, "args": args, "kw": kw}
                return cid

            def create_text(self, *a: Any, **kw: Any) -> int: return self._alloc("text", a, kw)
            def create_rectangle(self, *a: Any, **kw: Any) -> int: return self._alloc("rect", a, kw)
            def create_line(self, *a: Any, **kw: Any) -> int: return self._alloc("line", a, kw)
            def create_oval(self, *a: Any, **kw: Any) -> int: return self._alloc("oval", a, kw)
            def bbox(self, _cid: int) -> tuple[int, int, int, int]: return (100, 100, 240, 130)
            def tag_lower(self, *_a: Any) -> None: pass
            def destroy(self) -> None: pass

        class EntryWidget(Widget):
            def __init__(self, *a: Any, **kw: Any) -> None:
                super().__init__(*a, **kw)
                recorder.entries.append(self)

        class ToplevelWidget(Widget):
            def __init__(self, *a: Any, **kw: Any) -> None:
                super().__init__(*a, **kw)
                recorder.dialogs.append(self)

        class RadioWidget(Widget):
            def __init__(self, *a: Any, **kw: Any) -> None:
                super().__init__(*a, **kw)
                recorder.radiobuttons.append(self)

        class StringVar:
            def __init__(self, value: str = "") -> None:
                self._v = value

            def get(self) -> str:
                return self._v

            def set(self, v: str) -> None:
                self._v = v

        class TkRoot(Widget):
            def after(self, _ms: int, _fn: Any) -> None:
                pass

            def mainloop(self) -> None:
                pass

        self.Tk = TkRoot
        self.Toplevel = ToplevelWidget
        self.Frame = Widget
        self.Label = Widget
        self.Entry = EntryWidget
        self.Button = Widget
        self.Radiobutton = RadioWidget
        self.Canvas = Widget
        self.StringVar = StringVar


class _WinClientScriptedLLM:
    def __init__(self) -> None:
        self.last_usage: dict[str, Any] = {}
        self.last_ttft_ms = 2.0
        self.calls = 0

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.calls += 1
        if self.calls == 1:
            yield (
                "pen 80 60 240 140 color=coral width=6 ttl=2000\n"
                'label 250 145 "Win11 Verified" color=mint ttl=2000\n'
                "double_click 160 90\n"
                "right_click 100 70\n"
                'type "double check 中文"\n'
            )
        else:
            yield 'say "Windows 全链路验证通过"\ndone "verified"\n'

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        return LLMCallResult(content=json.dumps({"task_completed": True, "should_continue": False, "next_action_plan": ""}))

    async def aclose(self) -> None:
        return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_strict_miniskydive_windows_client_live_websocket_e2e(tmp_path, monkeypatch):
    fake_win = _FakeWin32Env(640, 360)
    monkeypatch.setattr(win_mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(esc_mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(miniskydive_win, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "windll", fake_win.windll, raising=False)
    monkeypatch.setitem(sys.modules, "mss", None)

    # Simulate sounddevice streaming 24kHz PCM16 mic chunks
    class FakeRawInputStream:
        def __init__(self, *, callback: Any, blocksize: int = 960, **_kw: Any) -> None:
            self.cb = callback
            self.blocksize = blocksize

        def __enter__(self) -> "FakeRawInputStream":
            self.cb(b"\x00\x00" * self.blocksize, self.blocksize, None, None)
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(RawInputStream=FakeRawInputStream))

    # Start real Uvicorn server on ephemeral port
    port = _free_port()
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(tmp_path)
    cfg.context.persistent_desktop_memory = False
    cfg.context.restore_recent_memory = False
    cfg.agent.device_target = "windows"
    cfg.agent.dry_run = False
    cfg.agent.post_action_settle_ms = 0
    llm = _WinClientScriptedLLM()
    rt = SkyDiveRuntime(cfg, llm=llm, asr=MockASR(), history=HistoryStore(tmp_path, session_id="win-live"))
    app = create_app(runtime=rt)

    uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(uv_cfg)
    srv_thread = threading.Thread(target=server.run, daemon=True)
    srv_thread.start()

    # Wait for Uvicorn server readiness
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.05)

    tk_rec = _RecordingTk()
    win_client = miniskydive_win.MiniSkydiveWindowsClient(
        f"ws://127.0.0.1:{port}/v1/session",
        max_edge=640,
        tk_module=tk_rec,
    )
    # 1. Verify overlay HWND received WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
    style = fake_win.window_styles[101]
    assert (style & 0x00080000) and (style & 0x00000020) and (style & 0x00000080) and (style & 0x08000000)

    net_thread = threading.Thread(target=lambda: asyncio.run(win_client._network_main()), daemon=True)
    net_thread.start()
    try:
        # Wait for initial screen frame to stream to live session
        t_wait = time.monotonic() + 4.0
        while time.monotonic() < t_wait:
            win_client._ui_tick()
            sessions = list(app.state.sessions._app_sessions.values())
            if sessions and sessions[0].latest_app_frame is not None:
                break
            time.sleep(0.05)

        sessions = list(app.state.sessions._app_sessions.values())
        assert sessions and sessions[0].latest_app_frame is not None
        assert sessions[0].live_on is True, "Windows client must auto-send live.start on connect so voice works immediately"
        assert "fresh_frame" in sessions[0].client_capabilities

        # 2. Submit task through the Windows Floating Bar entry widget!
        win_client.entry.insert(0, "执行Windows全链路测试")
        win_client._on_submit_text()

        # Pump UI ticks until task completes (`llm.calls >= 2` and status returns to LISTENING)
        saw_working_stop_btn = False
        t_done = time.monotonic() + 6.0
        while time.monotonic() < t_done:
            win_client._ui_tick()
            if win_client.stop_btn.packed:
                saw_working_stop_btn = True
            if llm.calls >= 2 and win_client.state_lbl.kw.get("text") == "LISTENING" and len(tk_rec.created_items) >= 4:
                break
            time.sleep(0.04)

        assert llm.calls == 2, "Expected Step 1 actions + fresh_frame confirmation + Step 2 done"
        assert saw_working_stop_btn or not win_client.stop_btn.packed

        # 3. Verify `type "double check 中文"` was NOT corrupted by `"double "` replacement!
        typed_chars = [
            chr(e["scan"])
            for e in fake_win.sent_inputs
            if e["type"] == "key" and (e["flags"] & KEYEVENTF_UNICODE) and not (e["flags"] & KEYEVENTF_KEYUP)
        ]
        typed_str = "".join(typed_chars)
        assert typed_str == "double check 中文", f"Corrupted typed string: {typed_str!r}"

        # Verify double_click (2 left clicks) + right_click (1 right click) executed on Win32
        r_downs = sum(1 for e in fake_win.sent_inputs if e["type"] == "mouse" and (e["flags"] & MOUSEEVENTF_RIGHTDOWN))
        l_downs = sum(1 for e in fake_win.sent_inputs if e["type"] == "mouse" and (e["flags"] & MOUSEEVENTF_LEFTDOWN))
        assert r_downs == 1 and l_downs == 2

        # Verify ink (`line`), `label` (`text`+`rect`), ripples (`oval`), and `say` caption were drawn on overlay
        kinds = {v["kind"] for v in tk_rec.created_items.values()}
        assert {"line", "text", "rect"}.issubset(kinds)

        # 4. Verify automatic TTL expiry cleans up all ink & captions
        win_client._ink_items = [(ids, time.monotonic() - 0.1) for ids, _ in win_client._ink_items]
        win_client._caption_expiry = time.monotonic() - 0.1
        win_client._ui_tick()
        assert len(tk_rec.created_items) == 0, f"Expired overlay items leaked: {tk_rec.created_items}"

        # 5. Test Settings Dialog (`⚙`) GET + Save & Apply POST round-trip against live server!
        win_client._open_settings_dialog()
        # Last 2 entries created in dialog are url_e, mod_e, key_e, asr_key_e => entries[1]=url, entries[2]=model
        tk_rec.entries[2].insert(0, "win11-verified-model")
        tk_rec.buttons_by_text["Save & Apply"].kw["command"]()
        assert rt.cfg.llm.model == "win11-verified-model"
    finally:
        win_client.stop_flag.set()
        server.should_exit = True
        srv_thread.join(timeout=3.0)


def test_windows_settings_persistence_ime_sanitize_and_diff_mask(tmp_path: Path, monkeypatch: Any) -> None:
    import importlib.util
    import numpy as np

    win_ui_path = Path(__file__).resolve().parents[1] / "windows" / "miniskydive_win.py"
    spec = importlib.util.spec_from_file_location("miniskydive_win_helpers", win_ui_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # 1. IME smart-dash & zero-width sanitization
    assert mod._clean_ascii_field("my–vision—model\u200b") == "my-vision-model"
    assert mod._clean_ascii_field("https：//api.example.com／v1") == "https://api.example.com/v1"

    # 2. Settings persistence across restarts
    fake_settings = tmp_path / "settings.json"
    monkeypatch.setattr(mod, "_win_settings_path", lambda: fake_settings)
    mod._save_win_settings({"url": "https://api.example.com/v1", "model": "vlm-1", "token": "sk-test"})
    loaded = mod._load_saved_win_settings()
    assert loaded["url"] == "https://api.example.com/v1"
    assert loaded["model"] == "vlm-1"
    assert loaded["token"] == "sk-test"

    # 3. Taskbar & Floating Bar diff masking prevents self-triggering watch loops
    base = np.full((36, 64), 100, dtype=np.int16)
    only_bar_changed = base.copy()
    only_bar_changed[29:, 15:50] = 240  # floating bar + taskbar region
    assert mod._compute_masked_screen_diff(base, only_bar_changed) == 0.0

    content_changed = base.copy()
    content_changed[4:16, 10:35] = 220  # real desktop app window change
    assert mod._compute_masked_screen_diff(base, content_changed) > 0.10


def test_ascii_token_position42_sanitization_and_windows_hidpi_layout(monkeypatch: Any) -> None:
    from skydive_agent.config import LLMConfig, sanitize_api_token
    from skydive_agent.llm.client import UnifiedDualModeLLM

    # 1. Exact reproduction of `'ascii' codec can't encode character '\xdf' in position 42`:
    #    "Bearer " (7 chars) + "sk-" + 32 hex chars (35 chars) => index 42 is trailing '\xdf' ('ß' from Option+S)!
    dirty_key = "sk-" + ("a" * 32) + "\xdf\xa0"
    assert sanitize_api_token(dirty_key) == "sk-" + ("a" * 32)
    assert miniskydive_win._clean_ascii_field(dirty_key) == "sk-" + ("a" * 32)

    cfg = LLMConfig(base_url="https://api.example.com/v1\xdf", model="vlm-fast\xdf", api_key_value=dirty_key)
    client = UnifiedDualModeLLM(cfg, session_id="sess_1\xdf")
    hdrs = client._headers()
    for k, v in hdrs.items():
        k.encode("ascii")
        v.encode("ascii")
    assert hdrs["Authorization"] == "Bearer sk-" + ("a" * 32)
    assert client._endpoint() == "https://api.example.com/v1/chat/completions"
    asyncio.run(client.aclose())

    # 2. High-DPI (175% = 168 DPI on 2560x1600 laptop) Floating Bar & Settings Dialog unclipped layout + button order
    monkeypatch.setattr(miniskydive_win, "get_windows_primary_bounds", lambda: (0, 0, 2560, 1600))
    right_packed_order: list[str] = []
    geometries: dict[str, str] = {}

    class HiDpiTk(_RecordingTk):
        def __init__(self) -> None:
            super().__init__()
            orig_tk = self.Tk
            orig_top = self.Toplevel
            orig_frame = self.Frame
            orig_btn = self.Button

            class Root(orig_tk):  # type: ignore[valid-type,misc]
                def winfo_fpixels(self, _spec: str) -> float:
                    return 168.0  # 175% Windows scaling

                def geometry(self, g: str) -> None:
                    geometries["bar"] = g

            class BarFrame(orig_frame):  # type: ignore[valid-type,misc]
                def winfo_reqwidth(self) -> int:
                    return 620

                def winfo_reqheight(self) -> int:
                    return 74

            class Dlg(orig_top):  # type: ignore[valid-type,misc]
                def winfo_reqwidth(self) -> int:
                    return 860

                def winfo_reqheight(self) -> int:
                    return 690

                def geometry(self, g: str) -> None:
                    geometries["dlg"] = g

            class Btn(orig_btn):  # type: ignore[valid-type,misc]
                def pack(self, **kw: Any) -> None:
                    super().pack(**kw)
                    if kw.get("side") == "right" and "text" in self.kw:
                        right_packed_order.append(str(self.kw["text"]))

            self.Tk = Root
            self.Frame = BarFrame
            self.Toplevel = Dlg
            self.Button = Btn

    hidpi_tk = HiDpiTk()
    wc = miniskydive_win.MiniSkydiveWindowsClient("ws://127.0.0.1:8790/v1/session", tk_module=hidpi_tk)
    assert wc.dpi_scale == 1.75
    # Outside-in right-pack order MUST put '✕' at far right, then '⚙', then '🎙 Mic ON'
    assert right_packed_order[:3] == ["✕", "⚙", "🎙 Mic ON"]

    bar_wh = geometries["bar"].split("+")[0]
    bar_w, bar_h = (int(x) for x in bar_wh.split("x"))
    assert bar_w >= 1100 and bar_h >= 82, f"High-DPI floating bar still clipped: {geometries['bar']}"

    wc._open_settings_dialog()
    dlg_wh = geometries["dlg"].split("+")[0]
    dlg_w, dlg_h = (int(x) for x in dlg_wh.split("x"))
    assert dlg_w >= 880 and dlg_h >= 710, f"High-DPI settings dialog still clipped at 500x430: {geometries['dlg']}"
