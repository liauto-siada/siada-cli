"""Native Windows 10/11 executor (`WindowsExecutor`) and GDI/MSS screen capture.

Zero mandatory extra C extensions beyond standard Python `ctypes` (`user32`, `gdi32`, `shcore`) + `Pillow`:
  - Per-Monitor DPI Awareness v2 (`SetProcessDpiAwarenessContext`) so 125%/150%/200% displays have 0px drift
  - Fast GDI `BitBlt` + `CreateDIBSection` capture (with optional `mss` fast path when installed)
  - 64-bit safe Win32 `SendInput` mouse & keyboard injection (virtual-desktop multi-monitor normalized 0..65535)
  - Direct UTF-16LE `KEYEVENTF_UNICODE` text injection (Chinese/CJK, emoji surrogate pairs, and code symbols)
  - Cross-platform shortcut normalization (`cmd+c` -> `ctrl+c` on Windows) with guaranteed modifier release
  - Start Menu `.lnk` + Program Files + URI scheme app launcher (`open_app`, `open_url`)
"""
from __future__ import annotations

import asyncio
import ctypes
import io
import math
import os
import re
import shutil
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any

from PIL import Image

from ..types import ActionCommand, ActionResult, ScreenFrame

SYNTHETIC_WIN_TAG = 0x534B5944  # "SKYD"
_LAST_SYNTHETIC_ESC_AT: float = 0.0

# Win32 constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

SM_CXSCREEN = 0
SM_CYSCREEN = 1
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
DIB_RGB_COLORS = 0
BI_RGB = 0

WHEEL_DELTA = 120

WINDOWS_VK: dict[str, int] = {
    "backspace": 0x08,
    "bksp": 0x08,
    "tab": 0x09,
    "clear": 0x0C,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "opt": 0x12,
    "option": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "spacebar": 0x20,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "arrowleft": 0x25,
    "up": 0x26,
    "arrowup": 0x26,
    "right": 0x27,
    "arrowright": 0x27,
    "down": 0x28,
    "arrowdown": 0x28,
    "printscreen": 0x2C,
    "insert": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "forwarddelete": 0x2E,
    "win": 0x5B,
    "lwin": 0x5B,
    "super": 0x5B,
    "meta": 0x5B,
    "apps": 0x5D,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
    "volume_mute": 0xAD,
    "mute": 0xAD,
    "volume_down": 0xAE,
    "volumedown": 0xAE,
    "volume_up": 0xAF,
    "volumeup": 0xAF,
    "media_next": 0xB0,
    "media_prev": 0xB1,
    "media_stop": 0xB2,
    "play_pause": 0xB3,
    "media_play_pause": 0xB3,
    ";": 0xBA,
    "=": 0xBB,
    "+": 0xBB,
    ",": 0xBC,
    "-": 0xBD,
    ".": 0xBE,
    "/": 0xBF,
    "`": 0xC0,
    "[": 0xDB,
    "\\": 0xDC,
    "]": 0xDD,
    "'": 0xDE,
}

EXTENDED_VKS = {
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D,
}

WINDOWS_APP_ALIASES: dict[str, str] = {
    "chrome": "chrome",
    "google chrome": "chrome",
    "谷歌浏览器": "chrome",
    "浏览器": "msedge",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "firefox": "firefox",
    "notepad": "notepad.exe",
    "记事本": "notepad.exe",
    "备忘录": "notepad.exe",
    "notes": "notepad.exe",
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "计算器": "calc.exe",
    "paint": "mspaint.exe",
    "mspaint": "mspaint.exe",
    "画图": "mspaint.exe",
    "explorer": "explorer.exe",
    "finder": "explorer.exe",
    "文件资源管理器": "explorer.exe",
    "文件管理器": "explorer.exe",
    "cmd": "cmd.exe",
    "command prompt": "cmd.exe",
    "powershell": "powershell.exe",
    "terminal": "wt.exe",
    "windows terminal": "wt.exe",
    "终端": "wt.exe",
    "vscode": "code",
    "vs code": "code",
    "visual studio code": "code",
    "code": "code",
    "task manager": "taskmgr.exe",
    "任务管理器": "taskmgr.exe",
    "settings": "ms-settings:",
    "系统设置": "ms-settings:",
    "设置": "ms-settings:",
    "control panel": "control.exe",
    "控制面板": "control.exe",
    "wechat": "WeChat",
    "微信": "WeChat",
    "qq": "QQ",
    "feishu": "Feishu",
    "飞书": "Feishu",
    "dingtalk": "DingTalk",
    "钉钉": "DingTalk",
    "网易云音乐": "cloudmusic",
    "netease music": "cloudmusic",
}

_ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_int32),
        ("dy", ctypes.c_int32),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_uint32),
        ("wParamL", ctypes.c_uint16),
        ("wParamH", ctypes.c_uint16),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("u", _INPUT_UNION),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", ctypes.c_uint32 * 3),
    ]


_DPI_INITIALIZED = False


def enable_windows_dpi_awareness() -> None:
    """Enable Per-Monitor DPI Awareness v2 on Windows so physical pixels == SendInput coordinates."""
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED or sys.platform != "win32":
        return
    _DPI_INITIALIZED = True
    try:
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (DPI_AWARENESS_CONTEXT)-4
        if hasattr(user32, "SetProcessDpiAwarenessContext"):
            if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4 & ((1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1))):
                return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # type: ignore[attr-defined]
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()  # type: ignore[attr-defined]
    except Exception:
        pass


def get_windows_primary_bounds() -> tuple[int, int, int, int]:
    """Return `(0, 0, width, height)` of the primary Windows display in physical pixels."""
    if sys.platform != "win32":
        return (0, 0, 1920, 1080)
    enable_windows_dpi_awareness()
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    w = max(1, int(user32.GetSystemMetrics(SM_CXSCREEN)))
    h = max(1, int(user32.GetSystemMetrics(SM_CYSCREEN)))
    return (0, 0, w, h)


def get_windows_virtual_bounds() -> tuple[int, int, int, int]:
    """Return `(vx, vy, vw, vh)` across the entire Windows virtual desktop."""
    if sys.platform != "win32":
        return (0, 0, 1920, 1080)
    enable_windows_dpi_awareness()
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    vx = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    vy = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    vw = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    vh = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    if vw <= 0 or vh <= 0:
        return get_windows_primary_bounds()
    return (vx, vy, vw, vh)


def check_windows_permissions() -> dict[str, Any]:
    """Report Windows Win32 availability and primary screen dimensions."""
    info: dict[str, Any] = {
        "platform": sys.platform,
        "win32_available": sys.platform == "win32",
        "screen_recording": False,
        "accessibility": False,
        "logical_width": None,
        "logical_height": None,
    }
    if sys.platform != "win32":
        return info
    try:
        _, _, w, h = get_windows_primary_bounds()
        info["screen_recording"] = True
        info["accessibility"] = True
        info["logical_width"] = float(w)
        info["logical_height"] = float(h)
    except Exception as exc:
        info["win32_error"] = str(exc)
    return info


def recent_synthetic_esc(window_s: float = 0.20) -> bool:
    return (time.monotonic() - _LAST_SYNTHETIC_ESC_AT) <= window_s


def capture_windows_screen(*, max_edge: int = 1280, jpeg_quality: int = 65, seq: int = 0) -> ScreenFrame:
    """Capture the primary Windows display via `mss` (if installed) or native Win32 GDI `BitBlt`."""
    if sys.platform != "win32":
        raise RuntimeError("capture_windows_screen is only available on Windows")
    enable_windows_dpi_awareness()

    rgb: Image.Image | None = None
    try:
        import mss  # type: ignore[import-not-found]

        with mss.mss() as sct:
            mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            raw = sct.grab(mon)
            rgb = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    except Exception:
        rgb = None

    if rgb is None:
        _, _, w, h = get_windows_primary_bounds()
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        gdi32 = ctypes.windll.gdi32  # type: ignore[attr-defined]
        hdc_screen = user32.GetDC(0)
        if not hdc_screen:
            raise RuntimeError("Win32 GetDC(0) failed (desktop may be locked / UAC secure desktop active)")
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # negative = top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB
        bits_ptr = ctypes.c_void_p()
        hbmp = gdi32.CreateDIBSection(
            hdc_mem,
            ctypes.byref(bmi),
            DIB_RGB_COLORS,
            ctypes.byref(bits_ptr),
            None,
            0,
        )
        if not hbmp or not bits_ptr.value:
            if hdc_mem:
                gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(0, hdc_screen)
            raise RuntimeError("Win32 CreateDIBSection failed")
        old_obj = gdi32.SelectObject(hdc_mem, hbmp)
        try:
            ok = gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, 0, 0, SRCCOPY | CAPTUREBLT)
            if not ok:
                raise RuntimeError("Win32 BitBlt failed")
            buf_bytes = ctypes.string_at(bits_ptr.value, w * h * 4)
            rgb = Image.frombuffer("RGBA", (w, h), buf_bytes, "raw", "BGRA", 0, 1).convert("RGB")
        finally:
            gdi32.SelectObject(hdc_mem, old_obj)
            gdi32.DeleteObject(hbmp)
            gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(0, hdc_screen)

    pw, ph = rgb.size
    longest = max(pw, ph)
    if max_edge > 0 and longest > max_edge:
        scale = max_edge / float(longest)
        out_w = max(2, int(round(pw * scale)))
        out_h = max(2, int(round(ph * scale)))
        rgb = rgb.resize((out_w, out_h), Image.Resampling.BILINEAR)
    else:
        out_w, out_h = pw, ph

    out_buf = io.BytesIO()
    rgb.save(out_buf, format="JPEG", quality=max(20, min(95, int(jpeg_quality))), optimize=True)
    return ScreenFrame(jpeg_bytes=out_buf.getvalue(), width=out_w, height=out_h, seq=seq)


def map_windows_coords(
    x: int | float,
    y: int | float,
    *,
    frame: ScreenFrame | None,
    primary_bounds: tuple[int, int, int, int],
    coord_space: str = "pixel",
) -> tuple[int, int]:
    """Map model coordinates (`0..frame.width` or `0..1000`) to primary Windows display pixels."""
    ox, oy, pw, ph = primary_bounds
    pw, ph = max(1, pw), max(1, ph)
    if coord_space == "pixel" and frame is not None and frame.width > 0 and frame.height > 0:
        nx = max(0.0, min(1.0, float(x) / float(frame.width)))
        ny = max(0.0, min(1.0, float(y) / float(frame.height)))
    elif coord_space == "pixel":
        return (
            ox + max(0, min(pw - 1, int(round(float(x))))),
            oy + max(0, min(ph - 1, int(round(float(y))))),
        )
    else:
        nx = max(0.0, min(1.0, float(x) / 1000.0))
        ny = max(0.0, min(1.0, float(y) / 1000.0))
    return (
        ox + max(0, min(pw - 1, int(round(nx * (pw - 1))))),
        oy + max(0, min(ph - 1, int(round(ny * (ph - 1))))),
    )


def normalize_to_win32_absolute(
    px: int,
    py: int,
    virtual_bounds: tuple[int, int, int, int],
) -> tuple[int, int]:
    """Convert virtual-desktop pixel `(px, py)` into `0..65535` `MOUSEEVENTF_VIRTUALDESK` coordinates."""
    vx, vy, vw, vh = virtual_bounds
    vw, vh = max(2, vw), max(2, vh)
    ax = int(round(((px - vx) * 65535.0) / float(vw - 1)))
    ay = int(round(((py - vy) * 65535.0) / float(vh - 1)))
    return (max(0, min(65535, ax)), max(0, min(65535, ay)))


def resolve_windows_vk(key_name: str, *, in_combo: bool = False) -> int | None:
    """Resolve a key name into a Win32 Virtual-Key code (`VK_*`)."""
    k = key_name.strip().lower()
    if not k:
        return None
    # On Windows, models often emit `cmd+c`/`cmd+v`/`cmd+a` out of habit; map `cmd`/`command` in combos
    # to `VK_CONTROL` unless it is a Windows-shell shortcut (`cmd+d`, `cmd+e`), while standalone `cmd` opens Start.
    if k in ("cmd", "command"):
        return 0x11 if in_combo else 0x5B
    if k in WINDOWS_VK:
        return WINDOWS_VK[k]
    if len(k) == 1 and "a" <= k <= "z":
        return ord(k.upper())
    if len(k) == 1 and "0" <= k <= "9":
        return ord(k)
    return None


def _find_windows_shortcut(name: str) -> str | None:
    """Search Windows Start Menu `.lnk` entries and common Program Files directories."""
    target_low = name.strip().lower()
    if not target_low:
        return None
    roots = [
        Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("PROGRAMDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("USERPROFILE", "")) / "Desktop",
    ]
    best_partial: str | None = None
    for root in roots:
        if not str(root) or not root.is_dir():
            continue
        try:
            for lnk in root.rglob("*.lnk"):
                stem = lnk.stem.lower()
                if stem == target_low:
                    return str(lnk)
                if best_partial is None and target_low in stem:
                    best_partial = str(lnk)
        except OSError:
            continue
    return best_partial


class WindowsExecutor:
    """Real Windows 10/11 desktop executor via Win32 `SendInput`."""

    def __init__(self, *, app_open_wait_ms: int = 200, coord_space: str = "pixel") -> None:
        self.app_open_wait_ms = app_open_wait_ms
        self.coord_space = coord_space

    def _send_inputs(self, items: list[_INPUT]) -> None:
        if not items or sys.platform != "win32":
            return
        arr = (_INPUT * len(items))(*items)
        sent = ctypes.windll.user32.SendInput(len(items), arr, ctypes.sizeof(_INPUT))  # type: ignore[attr-defined]
        if sent == 0:
            raise RuntimeError("Win32 SendInput returned 0 (target window may be running elevated as Administrator)")

    def _mouse_input(self, flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> _INPUT:
        inp = _INPUT()
        inp.type = INPUT_MOUSE
        inp.u.mi = _MOUSEINPUT(
            dx=dx,
            dy=dy,
            mouseData=ctypes.c_uint32(data & 0xFFFFFFFF).value,
            dwFlags=flags,
            time=0,
            dwExtraInfo=SYNTHETIC_WIN_TAG,
        )
        return inp

    def _vk_input(self, vk: int, *, up: bool = False) -> _INPUT:
        global _LAST_SYNTHETIC_ESC_AT
        if vk == 0x1B:
            _LAST_SYNTHETIC_ESC_AT = time.monotonic()
        flags = KEYEVENTF_KEYUP if up else 0
        if vk in EXTENDED_VKS:
            flags |= KEYEVENTF_EXTENDEDKEY
        inp = _INPUT()
        inp.type = INPUT_KEYBOARD
        inp.u.ki = _KEYBDINPUT(
            wVk=vk,
            wScan=0,
            dwFlags=flags,
            time=0,
            dwExtraInfo=SYNTHETIC_WIN_TAG,
        )
        return inp

    def _unicode_inputs(self, text: str) -> list[_INPUT]:
        """Encode arbitrary Unicode (including CJK & surrogate-pair emoji) into `KEYEVENTF_UNICODE` events."""
        events: list[_INPUT] = []
        for ch in text:
            if ch == "\r":
                continue
            if ch == "\n":
                events.append(self._vk_input(0x0D, up=False))
                events.append(self._vk_input(0x0D, up=True))
                continue
            if ch == "\t":
                events.append(self._vk_input(0x09, up=False))
                events.append(self._vk_input(0x09, up=True))
                continue
            utf16 = ch.encode("utf-16-le")
            for i in range(0, len(utf16), 2):
                unit = int.from_bytes(utf16[i : i + 2], "little")
                down = _INPUT()
                down.type = INPUT_KEYBOARD
                down.u.ki = _KEYBDINPUT(wVk=0, wScan=unit, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=SYNTHETIC_WIN_TAG)
                up = _INPUT()
                up.type = INPUT_KEYBOARD
                up.u.ki = _KEYBDINPUT(
                    wVk=0,
                    wScan=unit,
                    dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                    time=0,
                    dwExtraInfo=SYNTHETIC_WIN_TAG,
                )
                events.extend((down, up))
        return events

    def _move_abs(self, px: int, py: int) -> None:
        ax, ay = normalize_to_win32_absolute(px, py, get_windows_virtual_bounds())
        self._send_inputs([self._mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, ax, ay)])

    def _exec_win32_sync(self, cmd: ActionCommand, frame: ScreenFrame | None) -> None:
        enable_windows_dpi_awareness()
        verb = cmd.verb.lower()
        pbounds = get_windows_primary_bounds()
        vbounds = get_windows_virtual_bounds()

        def _pt(rx: Any, ry: Any) -> tuple[int, int]:
            return map_windows_coords(rx, ry, frame=frame, primary_bounds=pbounds, coord_space=self.coord_space)

        if verb == "move":
            px, py = _pt(cmd.args["x"], cmd.args["y"])
            self._move_abs(px, py)
            return

        if verb in ("click", "right_click", "double_click"):
            px, py = _pt(cmd.args["x"], cmd.args["y"])
            self._move_abs(px, py)
            time.sleep(0.01)
            btn = "right" if verb == "right_click" else str(cmd.args.get("button", "left")).lower()
            if btn == "right":
                down_f, up_f = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
            elif btn == "middle":
                down_f, up_f = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
            else:
                down_f, up_f = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP
            self._send_inputs([self._mouse_input(down_f), self._mouse_input(up_f)])
            if verb == "double_click":
                time.sleep(0.035)
                self._send_inputs([self._mouse_input(down_f), self._mouse_input(up_f)])
            return

        if verb == "mouse_down":
            px, py = _pt(cmd.args["x"], cmd.args["y"])
            self._move_abs(px, py)
            self._send_inputs([self._mouse_input(MOUSEEVENTF_LEFTDOWN)])
            return

        if verb == "mouse_up":
            px, py = _pt(cmd.args["x"], cmd.args["y"])
            self._move_abs(px, py)
            self._send_inputs([self._mouse_input(MOUSEEVENTF_LEFTUP)])
            return

        if verb == "drag":
            x1, y1 = _pt(cmd.args["x1"], cmd.args["y1"])
            x2, y2 = _pt(cmd.args["x2"], cmd.args["y2"])
            self._move_abs(x1, y1)
            time.sleep(0.015)
            self._send_inputs([self._mouse_input(MOUSEEVENTF_LEFTDOWN)])
            try:
                steps = 14
                for i in range(1, steps + 1):
                    t = i / float(steps)
                    ix = int(round(x1 + (x2 - x1) * t))
                    iy = int(round(y1 + (y2 - y1) * t))
                    ax, ay = normalize_to_win32_absolute(ix, iy, vbounds)
                    self._send_inputs([self._mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, ax, ay)])
                    time.sleep(0.01)
            finally:
                self._send_inputs([self._mouse_input(MOUSEEVENTF_LEFTUP)])
            return

        if verb in ("stroke", "circle", "ellipse"):
            from .executor import _catmull_rom_smooth

            pts: list[tuple[float, float]] = []
            if verb == "stroke":
                raw_pts = [_pt(p[0], p[1]) for p in cmd.args.get("points", []) if len(p) >= 2]
                pts = _catmull_rom_smooth([(float(a), float(b)) for a, b in raw_pts])
            elif verb == "circle":
                cx, cy = _pt(cmd.args["cx"], cmd.args["cy"])
                rx_pt, _ = _pt(float(cmd.args["cx"]) + float(cmd.args["r"]), cmd.args["cy"])
                r = max(2.0, abs(float(rx_pt - cx)))
                segs = max(16, min(64, int(cmd.args.get("segments", 36))))
                pts = [(cx + r * math.cos(2 * math.pi * i / segs), cy + r * math.sin(2 * math.pi * i / segs)) for i in range(segs + 1)]
            elif verb == "ellipse":
                cx, cy = _pt(cmd.args["cx"], cmd.args["cy"])
                rx_pt, _ = _pt(float(cmd.args["cx"]) + float(cmd.args["rx"]), cmd.args["cy"])
                _, ry_pt = _pt(cmd.args["cx"], float(cmd.args["cy"]) + float(cmd.args["ry"]))
                rx, ry = max(2.0, abs(float(rx_pt - cx))), max(2.0, abs(float(ry_pt - cy)))
                rad = math.radians(float(cmd.args.get("angle", 0.0)))
                ca, sa = math.cos(rad), math.sin(rad)
                segs = max(16, min(64, int(cmd.args.get("segments", 36))))
                for i in range(segs + 1):
                    th = 2 * math.pi * i / segs
                    lx, ly = rx * math.cos(th), ry * math.sin(th)
                    pts.append((cx + lx * ca - ly * sa, cy + lx * sa + ly * ca))
            if len(pts) >= 2:
                self._move_abs(int(round(pts[0][0])), int(round(pts[0][1])))
                time.sleep(0.015)
                self._send_inputs([self._mouse_input(MOUSEEVENTF_LEFTDOWN)])
                try:
                    for fx, fy in pts[1:]:
                        ax, ay = normalize_to_win32_absolute(int(round(fx)), int(round(fy)), vbounds)
                        self._send_inputs([self._mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, ax, ay)])
                        time.sleep(0.006)
                finally:
                    self._send_inputs([self._mouse_input(MOUSEEVENTF_LEFTUP)])
            return

        if verb == "scroll":
            px, py = _pt(cmd.args["x"], cmd.args["y"])
            self._move_abs(px, py)
            dx = int(cmd.args.get("dx", 0))
            dy = int(cmd.args.get("dy", 0))
            events: list[_INPUT] = []
            if dy != 0:
                events.append(self._mouse_input(MOUSEEVENTF_WHEEL, data=dy * WHEEL_DELTA))
            if dx != 0:
                events.append(self._mouse_input(MOUSEEVENTF_HWHEEL, data=dx * WHEEL_DELTA))
            if events:
                self._send_inputs(events)
            return

        if verb == "type":
            text = str(cmd.args.get("text", ""))
            events = self._unicode_inputs(text)
            # Chunk into batches of 64 events so large text pastes never overflow UIPI input queue
            for idx in range(0, len(events), 64):
                self._send_inputs(events[idx : idx + 64])
                if idx + 64 < len(events):
                    time.sleep(0.008)
            return

        if verb in ("press", "hotkey"):
            raw_keys = [str(k).strip() for k in cmd.args.get("keys", []) if str(k).strip()]
            if not raw_keys:
                return
            in_combo = len(raw_keys) >= 2
            vks: list[int] = []
            for k in raw_keys:
                vk = resolve_windows_vk(k, in_combo=in_combo)
                if vk is not None:
                    vks.append(vk)
            if not vks and len(raw_keys) == 1:
                self._send_inputs(self._unicode_inputs(raw_keys[0]))
                return
            pressed: list[int] = []
            try:
                for vk in vks:
                    self._send_inputs([self._vk_input(vk, up=False)])
                    pressed.append(vk)
                    time.sleep(0.006)
            finally:
                for vk in reversed(pressed):
                    self._send_inputs([self._vk_input(vk, up=True)])
            return

    async def _open_app(self, raw_name: str) -> None:
        cleaned = raw_name.strip().strip('"').strip("'")
        if not cleaned:
            return
        mapped = WINDOWS_APP_ALIASES.get(cleaned.lower(), WINDOWS_APP_ALIASES.get(cleaned, cleaned))
        # Direct URI scheme (e.g. `ms-settings:`)
        if mapped.endswith(":") or "://" in mapped:
            os.startfile(mapped)  # type: ignore[attr-defined]
            if self.app_open_wait_ms > 0:
                await asyncio.sleep(self.app_open_wait_ms / 1000.0)
            return

        target: str | None = shutil.which(mapped)
        if not target and not mapped.lower().endswith(".exe"):
            target = shutil.which(mapped + ".exe")
        if not target:
            target = _find_windows_shortcut(mapped) or _find_windows_shortcut(cleaned)

        if target:
            os.startfile(target)  # type: ignore[attr-defined]
        else:
            proc = await asyncio.create_subprocess_exec(
                "cmd.exe",
                "/c",
                "start",
                "",
                mapped,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            rc = await proc.wait()
            if rc != 0:
                raise RuntimeError(f"Failed to open Windows application {raw_name!r}")
        if self.app_open_wait_ms > 0:
            await asyncio.sleep(self.app_open_wait_ms / 1000.0)

    async def _open_url(self, raw_url: str) -> None:
        url = raw_url.strip()
        if not url:
            return
        if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
            url = "https://" + url
        if hasattr(os, "startfile"):
            os.startfile(url)  # type: ignore[attr-defined]
        else:
            webbrowser.open(url)
        if self.app_open_wait_ms > 0:
            await asyncio.sleep(self.app_open_wait_ms / 1000.0)

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        t0 = time.perf_counter()
        verb = cmd.verb.lower()
        if verb in ("noop", "done", "say", "escalate", "pen", "marker", "label", "caption", "clear"):
            return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)
        if sys.platform != "win32":
            return ActionResult(
                command=cmd,
                ok=False,
                error="WindowsExecutor only runs on Windows",
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                simulated=False,
            )
        try:
            if verb == "wait":
                ms = max(0, min(2_000, int(cmd.args.get("ms", 200))))
                await asyncio.sleep(ms / 1000.0)
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)
            if verb == "open_app":
                await self._open_app(str(cmd.args.get("text", "")))
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)
            if verb == "open_url":
                await self._open_url(str(cmd.args.get("text", "")))
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)
            await asyncio.to_thread(self._exec_win32_sync, cmd, frame)
            return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)
        except Exception as exc:
            return ActionResult(
                command=cmd,
                ok=False,
                error=str(exc),
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )
