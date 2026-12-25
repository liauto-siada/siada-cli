"""Android Phone / Tablet real-time ADB executor (`AndroidExecutor`) and fast `screencap` capture.

Supports USB and wireless ADB (`adb connect <ip>:5555`) with zero mobile app installation required:
  - Fast raw pipe screen capture (`adb exec-out screencap -p`) with automatic portrait/landscape tracking
  - Subpixel coordinate mapping from Vision-LLM frame pixels (or 0..1000 normalized) to physical touch pixels
  - Tap, double-tap, long-press, swipe/drag, natural touchscreen scroll, and smooth multi-point stroke drawing
  - Unicode / CJK text input via ADBKeyboard (`ADB_INPUT_B64`) or Android 10+ shell clipboard paste fallback
  - Hardware/navigation keys (`back`, `home`, `recent`, `enter`, `volume_up/down`, copy/paste/select-all)
  - Direct app launch by Chinese/English name or package ID (`open_app "微信"`, `open_url "https://..."`)
"""
from __future__ import annotations

import asyncio
import base64
import io
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from PIL import Image

from ..types import ActionCommand, ActionResult, ScreenFrame

ANDROID_APP_PACKAGES: dict[str, str] = {
    "微信": "com.tencent.mm",
    "wechat": "com.tencent.mm",
    "weixin": "com.tencent.mm",
    "qq": "com.tencent.mobileqq",
    "支付宝": "com.eg.android.AlipayGphone",
    "alipay": "com.eg.android.AlipayGphone",
    "淘宝": "com.taobao.taobao",
    "taobao": "com.taobao.taobao",
    "京东": "com.jingdong.app.mall",
    "jd": "com.jingdong.app.mall",
    "拼多多": "com.xunmeng.pinduoduo",
    "pinduoduo": "com.xunmeng.pinduoduo",
    "美团": "com.sankuai.meituan",
    "meituan": "com.sankuai.meituan",
    "大众点评": "com.dianping.v1",
    "饿了么": "me.ele",
    "小红书": "com.xingin.xhs",
    "xhs": "com.xingin.xhs",
    "rednote": "com.xingin.xhs",
    "抖音": "com.ss.android.ugc.aweme",
    "douyin": "com.ss.android.ugc.aweme",
    "tiktok": "com.zhiliaoapp.musically",
    "快手": "com.smile.gifmaker",
    "bilibili": "tv.danmaku.bili",
    "b站": "tv.danmaku.bili",
    "哔哩哔哩": "tv.danmaku.bili",
    "知乎": "com.zhihu.android",
    "微博": "com.sina.weibo",
    "weibo": "com.sina.weibo",
    "飞书": "com.ss.android.lark",
    "feishu": "com.ss.android.lark",
    "lark": "com.ss.android.lark",
    "钉钉": "com.alibaba.android.rimet",
    "dingtalk": "com.alibaba.android.rimet",
    "企业微信": "com.tencent.wework",
    "网易云音乐": "com.netease.cloudmusic",
    "netease music": "com.netease.cloudmusic",
    "qq音乐": "com.tencent.qqmusic",
    "高德地图": "com.autonavi.minimap",
    "高德": "com.autonavi.minimap",
    "amap": "com.autonavi.minimap",
    "百度地图": "com.baidu.BaiduMap",
    "滴滴": "com.sdu.didi.psnger",
    "携程": "ctrip.android.view",
    "12306": "com.MobileTicket",
    "设置": "com.android.settings",
    "settings": "com.android.settings",
    "系统设置": "com.android.settings",
    "浏览器": "com.android.chrome",
    "chrome": "com.android.chrome",
    "google chrome": "com.android.chrome",
    "youtube": "com.google.android.youtube",
    "gmail": "com.google.android.gm",
    "maps": "com.google.android.apps.maps",
    "google maps": "com.google.android.apps.maps",
    "play store": "com.android.vending",
    "相机": "com.android.camera",
    "camera": "com.android.camera",
    "相册": "com.google.android.apps.photos",
    "photos": "com.google.android.apps.photos",
    "电话": "com.android.dialer",
    "phone": "com.android.dialer",
    "短信": "com.google.android.apps.messaging",
    "messages": "com.google.android.apps.messaging",
    "计算器": "com.google.android.calculator",
    "calculator": "com.google.android.calculator",
    "日历": "com.android.calendar",
    "calendar": "com.android.calendar",
    "时钟": "com.android.deskclock",
    "clock": "com.android.deskclock",
    "文件": "com.android.documentsui",
    "files": "com.android.documentsui",
}

ANDROID_KEYCODES: dict[str, int] = {
    "home": 3,
    "back": 4,
    "esc": 4,
    "escape": 4,
    "call": 5,
    "endcall": 6,
    "up": 19,
    "arrowup": 19,
    "down": 20,
    "arrowdown": 20,
    "left": 21,
    "arrowleft": 21,
    "right": 22,
    "arrowright": 22,
    "center": 23,
    "volume_up": 24,
    "volumeup": 24,
    "vol_up": 24,
    "volume_down": 25,
    "volumedown": 25,
    "vol_down": 25,
    "power": 26,
    "camera": 27,
    "clear": 28,
    "tab": 61,
    "space": 62,
    "spacebar": 62,
    "enter": 66,
    "return": 66,
    "backspace": 67,
    "bksp": 67,
    "menu": 82,
    "search": 84,
    "play_pause": 85,
    "media_play_pause": 85,
    "pageup": 92,
    "pgup": 92,
    "pagedown": 93,
    "pgdn": 93,
    "delete": 112,
    "del": 112,
    "forward_del": 112,
    "move_home": 122,
    "move_end": 123,
    "mute": 164,
    "volume_mute": 164,
    "recent": 187,
    "recents": 187,
    "apps": 187,
    "app_switch": 187,
    "appswitch": 187,
    "sleep": 223,
    "wakeup": 224,
    "cut": 277,
    "copy": 278,
    "paste": 279,
    "screenshot": 120,
}

# Shared runtime cache of `(physical_width, physical_height)` per resolved serial so
# `capture_android_screen` and `AndroidExecutor` always stay synchronized on screen rotation.
_DEVICE_DIMENSIONS: dict[str, tuple[int, int]] = {}
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_WM_SIZE_RE = re.compile(r"(?:Override|Physical)\s+size:\s*(\d+)x(\d+)", re.IGNORECASE)


def resolve_adb_binary(adb_path: str = "adb") -> str | None:
    """Locate the `adb` executable across PATH and standard macOS/Windows/Linux SDK installs."""
    if adb_path and adb_path != "adb":
        p = Path(adb_path).expanduser()
        if p.is_file():
            return str(p)
    if found := shutil.which(adb_path or "adb"):
        return found

    home = Path.home()
    exe = "adb.exe" if sys.platform == "win32" else "adb"
    candidates = [
        home / "Library" / "Android" / "sdk" / "platform-tools" / exe,
        home / "Android" / "Sdk" / "platform-tools" / exe,
        Path(os.environ.get("ANDROID_HOME", "")) / "platform-tools" / exe,
        Path(os.environ.get("ANDROID_SDK_ROOT", "")) / "platform-tools" / exe,
        Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk" / "platform-tools" / exe,
        home / "scoop" / "shims" / exe,
        Path(os.environ.get("ProgramData", "")) / "chocolatey" / "bin" / exe,
        Path("C:/platform-tools") / exe,
        Path("/opt/homebrew/bin/adb"),
        Path("/usr/local/bin/adb"),
    ]
    for c in candidates:
        try:
            if str(c) != exe and c.is_file():
                return str(c)
        except OSError:
            continue
    return None


def list_android_devices(adb_path: str = "adb") -> list[dict[str, str]]:
    """Return connected ADB devices as `[{'serial': ..., 'state': ..., 'detail': ...}]`."""
    adb = resolve_adb_binary(adb_path)
    if not adb:
        return []
    try:
        res = subprocess.run(
            [adb, "devices", "-l"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except Exception:
        return []
    devices: list[dict[str, str]] = []
    for raw in (res.stdout or "").splitlines():
        line = raw.strip()
        if not line or line.lower().startswith("list of devices") or line.startswith("*"):
            continue
        parts = line.split(None, 2)
        if len(parts) >= 2:
            devices.append({
                "serial": parts[0],
                "state": parts[1],
                "detail": parts[2] if len(parts) > 2 else "",
            })
    return devices


def pick_android_serial(serial: str = "", adb_path: str = "adb") -> str | None:
    """Resolve an active (`state == 'device'`) ADB serial."""
    if serial.strip():
        return serial.strip()
    env_serial = os.environ.get("ANDROID_SERIAL", "").strip()
    if env_serial:
        return env_serial
    for d in list_android_devices(adb_path):
        if d["state"] == "device":
            return d["serial"]
    return None


def query_android_display_size(serial: str = "", adb_path: str = "adb") -> tuple[int, int] | None:
    """Query physical/override Android screen pixel size via `wm size`."""
    adb = resolve_adb_binary(adb_path)
    if not adb:
        return None
    target = pick_android_serial(serial, adb)
    cmd = [adb] + (["-s", target] if target else []) + ["shell", "wm", "size"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=4.0, check=False)
    except Exception:
        return None
    out = res.stdout or ""
    # Prefer `Override size` if active, otherwise `Physical size`
    override_m = re.search(r"Override\s+size:\s*(\d+)x(\d+)", out, re.IGNORECASE)
    if override_m:
        dims = (int(override_m.group(1)), int(override_m.group(2)))
        if target:
            _DEVICE_DIMENSIONS[target] = dims
        return dims
    phys_m = re.search(r"Physical\s+size:\s*(\d+)x(\d+)", out, re.IGNORECASE)
    if phys_m:
        dims = (int(phys_m.group(1)), int(phys_m.group(2)))
        if target:
            _DEVICE_DIMENSIONS[target] = dims
        return dims
    return None


def check_android_permissions(serial: str = "", adb_path: str = "adb") -> dict[str, Any]:
    """Inspect ADB availability, authorized phone status, and physical screen dimensions."""
    adb = resolve_adb_binary(adb_path)
    devices = list_android_devices(adb or adb_path) if adb else []
    ready_devices = [d for d in devices if d["state"] == "device"]
    chosen = serial.strip() or (ready_devices[0]["serial"] if ready_devices else None)
    dims = (_DEVICE_DIMENSIONS.get(chosen) if chosen else None) or (
        query_android_display_size(chosen or "", adb or adb_path) if chosen else None
    )
    return {
        "platform": "android",
        "adb_available": bool(adb),
        "adb_binary": adb,
        "devices": devices,
        "serial": chosen,
        "screen_recording": bool(chosen and ready_devices),
        "accessibility": bool(chosen and ready_devices),
        "logical_width": float(dims[0]) if dims else None,
        "logical_height": float(dims[1]) if dims else None,
    }


def _normalize_screencap_png(raw: bytes) -> bytes:
    idx = raw.find(b"PNG\r\n\x1a\n")
    if idx > 0 and raw[idx - 1 : idx + 7] == _PNG_MAGIC:
        return raw[idx - 1 :]
    # Legacy Windows `adb shell screencap -p` CRLF -> LF repair
    if raw.startswith(b"\x89PNG\r\r\n\x1a\r\n"):
        return raw.replace(b"\r\n", b"\n")
    return raw


def capture_android_screen(
    *,
    max_edge: int = 1280,
    jpeg_quality: int = 65,
    seq: int = 0,
    serial: str = "",
    adb_path: str = "adb",
) -> ScreenFrame:
    """Capture live Android screen over `adb exec-out screencap -p` and return a JPEG `ScreenFrame`."""
    adb = resolve_adb_binary(adb_path)
    if not adb:
        raise RuntimeError("`adb` not found in PATH or Android SDK platform-tools; install Android Platform-Tools.")
    target = pick_android_serial(serial, adb)
    if not target:
        seen = list_android_devices(adb)
        if any(d["state"] == "unauthorized" for d in seen):
            raise RuntimeError("Android phone is connected via ADB but unauthorized — tap 'Allow USB debugging' on the phone.")
        raise RuntimeError("No connected Android device found (`adb devices` is empty).")

    cmd = [adb, "-s", target, "exec-out", "screencap", "-p"]
    res = subprocess.run(cmd, capture_output=True, timeout=8.0, check=False)
    raw = _normalize_screencap_png(res.stdout or b"")
    if res.returncode != 0 or not raw.startswith(_PNG_MAGIC):
        # Fallback for legacy ADB / custom ROMs where `exec-out` omits binary stream
        res = subprocess.run([adb, "-s", target, "shell", "screencap", "-p"], capture_output=True, timeout=8.0, check=False)
        raw = _normalize_screencap_png(res.stdout or b"")
    if res.returncode != 0 or not raw.startswith(_PNG_MAGIC):
        err_msg = (res.stderr or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"adb screencap failed (rc={res.returncode}): {err_msg or 'invalid PNG stream'}")

    with Image.open(io.BytesIO(raw)) as im:
        rgb = im.convert("RGB")
        phys_w, phys_h = rgb.size
        if phys_w > 0 and phys_h > 0:
            _DEVICE_DIMENSIONS[target] = (phys_w, phys_h)
        longest = max(phys_w, phys_h)
        if max_edge > 0 and longest > max_edge:
            scale = max_edge / float(longest)
            out_w = max(2, int(round(phys_w * scale)))
            out_h = max(2, int(round(phys_h * scale)))
            rgb = rgb.resize((out_w, out_h), Image.Resampling.BILINEAR)
        else:
            out_w, out_h = phys_w, phys_h
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=max(20, min(95, int(jpeg_quality))), optimize=True)
    return ScreenFrame(jpeg_bytes=buf.getvalue(), width=out_w, height=out_h, seq=seq)


def _escape_adb_input_text(text: str) -> str:
    """Escape ASCII text for `adb shell input text` (` ` -> `%s`, shell specials escaped)."""
    out: list[str] = []
    for ch in text:
        if ch == " ":
            out.append("%s")
        elif ch in ('"', "'", "\\", "`", "$", "&", "|", ";", "(", ")", "<", ">", "*", "?", "~", "!"):
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


class AndroidExecutor:
    """Real-time Android touch/key/app executor over ADB."""

    def __init__(
        self,
        *,
        serial: str = "",
        adb_path: str = "adb",
        coord_space: str = "pixel",
        app_open_wait_ms: int = 350,
    ) -> None:
        self.serial = serial.strip()
        self.adb_path = adb_path
        self.coord_space = coord_space
        self.app_open_wait_ms = app_open_wait_ms
        self._last_xy: tuple[int, int] | None = None
        self._adb_keyboard_checked: dict[str, bool] = {}
        self._installed_packages_cache: dict[str, list[str]] = {}

    def _resolve_target(self) -> tuple[str, str]:
        adb = resolve_adb_binary(self.adb_path)
        if not adb:
            raise RuntimeError("`adb` not found; install Android SDK Platform-Tools or set `adb_path`.")
        target = pick_android_serial(self.serial, adb)
        if not target:
            raise RuntimeError("No authorized Android device connected over ADB.")
        return adb, target

    def _device_size(self, target: str, adb: str, frame: ScreenFrame | None) -> tuple[int, int]:
        cached = _DEVICE_DIMENSIONS.get(target)
        if cached is not None:
            # Handle spontaneous portrait <-> landscape flip when `frame` aspect disagrees with cached dims
            if frame and frame.width > 0 and frame.height > 0:
                frame_landscape = frame.width > frame.height
                cached_landscape = cached[0] > cached[1]
                if frame_landscape != cached_landscape:
                    flipped = (cached[1], cached[0])
                    _DEVICE_DIMENSIONS[target] = flipped
                    return flipped
            return cached
        queried = query_android_display_size(target, adb)
        if queried is not None:
            return queried
        if frame and frame.width > 0 and frame.height > 0:
            return (frame.width, frame.height)
        return (1080, 2400)

    def map_coords(
        self,
        x: int | float,
        y: int | float,
        *,
        frame: ScreenFrame | None,
        device_size: tuple[int, int],
    ) -> tuple[int, int]:
        """Map model coordinates (`0..frame.width` or `0..1000`) to physical Android touch pixels."""
        dw, dh = max(1, device_size[0]), max(1, device_size[1])
        if self.coord_space == "pixel" and frame is not None and frame.width > 0 and frame.height > 0:
            nx = max(0.0, min(1.0, float(x) / float(frame.width)))
            ny = max(0.0, min(1.0, float(y) / float(frame.height)))
        elif self.coord_space == "pixel":
            return (
                max(0, min(dw - 1, int(round(float(x))))),
                max(0, min(dh - 1, int(round(float(y))))),
            )
        else:
            nx = max(0.0, min(1.0, float(x) / 1000.0))
            ny = max(0.0, min(1.0, float(y) / 1000.0))
        return (
            max(0, min(dw - 1, int(round(nx * (dw - 1))))),
            max(0, min(dh - 1, int(round(ny * (dh - 1))))),
        )

    async def _adb_shell(self, adb: str, target: str, shell_cmd: str, *, timeout: float = 8.0) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            adb,
            "-s",
            target,
            "shell",
            shell_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            raise RuntimeError(f"ADB command timed out ({timeout}s): {shell_cmd[:80]}")
        return (
            proc.returncode or 0,
            (out_b or b"").decode("utf-8", errors="replace").strip(),
            (err_b or b"").decode("utf-8", errors="replace").strip(),
        )

    async def _has_adb_keyboard(self, adb: str, target: str) -> bool:
        if target in self._adb_keyboard_checked:
            return self._adb_keyboard_checked[target]
        rc, out, _ = await self._adb_shell(adb, target, "ime list -a -s")
        has_ime = rc == 0 and "com.android.adbkeyboard/.AdbIME" in out
        self._adb_keyboard_checked[target] = has_ime
        return has_ime

    async def _type_text(self, adb: str, target: str, text: str) -> None:
        if not text:
            return
        # Handle multi-line input cleanly segment by segment
        lines = text.split("\n")
        for idx, seg in enumerate(lines):
            if seg:
                is_pure_ascii = all(32 <= ord(ch) <= 126 for ch in seg)
                if is_pure_ascii:
                    escaped = _escape_adb_input_text(seg)
                    rc, _, err = await self._adb_shell(adb, target, f"input text {shlex.quote(escaped)}")
                    if rc != 0:
                        raise RuntimeError(f"ADB ASCII input failed: {err}")
                elif await self._has_adb_keyboard(adb, target):
                    await self._adb_shell(adb, target, "ime enable com.android.adbkeyboard/.AdbIME && ime set com.android.adbkeyboard/.AdbIME")
                    b64 = base64.b64encode(seg.encode("utf-8")).decode("ascii")
                    rc, _, err = await self._adb_shell(
                        adb,
                        target,
                        f"am broadcast -a ADB_INPUT_B64 --es msg {shlex.quote(b64)}",
                    )
                    if rc != 0:
                        raise RuntimeError(f"ADBKeyboard broadcast failed: {err}")
                else:
                    # Android 10+ native shell clipboard + KEYCODE_PASTE (zero APK needed on most modern ROMs)
                    rc, out, err = await self._adb_shell(
                        adb,
                        target,
                        f"cmd clipboard set text {shlex.quote(seg)} && input keyevent 279",
                    )
                    if rc != 0 or "Error" in out or "Exception" in err:
                        raise RuntimeError(
                            "CJK/Unicode input on this Android ROM requires ADBKeyboard "
                            "(install ADBKeyboard.apk or type via on-screen keyboard)."
                        )
            if idx < len(lines) - 1:
                await self._adb_shell(adb, target, "input keyevent 66")

    async def _press_keys(self, adb: str, target: str, raw_keys: list[str]) -> None:
        keys = [str(k).strip().lower() for k in raw_keys if str(k).strip()]
        if not keys:
            return
        combo = "+".join(keys)
        # Common cross-platform modifier shortcuts mapped cleanly to Android system intents/keyevents
        if combo in ("cmd+h", "win+d", "meta+h"):
            await self._adb_shell(adb, target, "input keyevent 3")
            return
        if combo in ("alt+tab", "cmd+tab"):
            await self._adb_shell(adb, target, "input keyevent 187")
            return
        if combo in ("ctrl+c", "cmd+c"):
            await self._adb_shell(adb, target, "input keyevent 278")
            return
        if combo in ("ctrl+v", "cmd+v"):
            await self._adb_shell(adb, target, "input keyevent 279")
            return
        if combo in ("ctrl+x", "cmd+x"):
            await self._adb_shell(adb, target, "input keyevent 277")
            return
        if combo in ("ctrl+a", "cmd+a"):
            rc, _, _ = await self._adb_shell(adb, target, "input keycombination 113 29")
            if rc != 0:
                await self._adb_shell(adb, target, "input keyevent --meta 4096 29")
            return

        if len(keys) == 1:
            k = keys[0]
            if k in ANDROID_KEYCODES:
                await self._adb_shell(adb, target, f"input keyevent {ANDROID_KEYCODES[k]}")
                return
            if len(k) == 1 and "a" <= k <= "z":
                await self._adb_shell(adb, target, f"input keyevent {29 + (ord(k) - ord('a'))}")
                return
            if len(k) == 1 and "0" <= k <= "9":
                await self._adb_shell(adb, target, f"input keyevent {7 + (ord(k) - ord('0'))}")
                return
            await self._type_text(adb, target, k)
            return

        # Generic modifier combination fallback (`ctrl` -> 113, `shift` -> 59, `alt` -> 57)
        mod_map = {"ctrl": 113, "control": 113, "cmd": 113, "meta": 117, "shift": 59, "alt": 57, "opt": 57}
        codes: list[int] = []
        for k in keys:
            if k in mod_map:
                codes.append(mod_map[k])
            elif k in ANDROID_KEYCODES:
                codes.append(ANDROID_KEYCODES[k])
            elif len(k) == 1 and "a" <= k <= "z":
                codes.append(29 + (ord(k) - ord("a")))
            elif len(k) == 1 and "0" <= k <= "9":
                codes.append(7 + (ord(k) - ord("0")))
        if len(codes) >= 2:
            joined = " ".join(str(c) for c in codes)
            await self._adb_shell(adb, target, f"input keycombination {joined}")

    async def _resolve_package(self, adb: str, target: str, app_query: str) -> str | None:
        q = app_query.strip().strip('"').strip("'")
        if not q:
            return None
        low = q.lower()
        if low in ANDROID_APP_PACKAGES:
            return ANDROID_APP_PACKAGES[low]
        if q in ANDROID_APP_PACKAGES:
            return ANDROID_APP_PACKAGES[q]
        if "." in q and " " not in q and re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+", q):
            return q
        #Substring match against alias table (e.g. "打开微信App" -> "微信")
        for alias, pkg in ANDROID_APP_PACKAGES.items():
            if len(alias) >= 2 and alias in low:
                return pkg
        # Dynamic fallback: query installed packages on device
        pkgs = self._installed_packages_cache.get(target)
        if pkgs is None:
            rc, out, _ = await self._adb_shell(adb, target, "pm list packages")
            if rc == 0:
                pkgs = [ln.removeprefix("package:").strip() for ln in out.splitlines() if ln.startswith("package:")]
                self._installed_packages_cache[target] = pkgs
            else:
                pkgs = []
        token = re.sub(r"[^a-z0-9]+", "", low)
        if token:
            for p in pkgs:
                if token in p.lower().replace(".", ""):
                    return p
        return None

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        t0 = time.perf_counter()
        verb = cmd.verb.lower()
        if verb in ("noop", "done", "say", "escalate", "pen", "marker", "label", "caption", "clear"):
            return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

        try:
            if verb == "wait":
                ms = max(0, min(3_000, int(cmd.args.get("ms", 250))))
                await asyncio.sleep(ms / 1000.0)
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

            adb, target = self._resolve_target()
            dev_size = self._device_size(target, adb, frame)
            dw, dh = dev_size

            if verb == "open_app":
                raw_name = str(cmd.args.get("text", ""))
                pkg = await self._resolve_package(adb, target, raw_name)
                if not pkg:
                    raise RuntimeError(f"Unknown Android app {raw_name!r}; pass package ID or tap its home-screen icon.")
                rc, out, err = await self._adb_shell(
                    adb,
                    target,
                    f"monkey -p {shlex.quote(pkg)} -c android.intent.category.LAUNCHER 1",
                )
                if rc != 0 or "No activities found" in out:
                    raise RuntimeError(f"Failed to launch {pkg}: {err or out}")
                if self.app_open_wait_ms > 0:
                    await asyncio.sleep(self.app_open_wait_ms / 1000.0)
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

            if verb == "open_url":
                url = str(cmd.args.get("text", "")).strip()
                if url and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
                    url = "https://" + url
                rc, _, err = await self._adb_shell(
                    adb,
                    target,
                    f"am start -a android.intent.action.VIEW -d {shlex.quote(url)}",
                )
                if rc != 0:
                    raise RuntimeError(f"Failed to open URL on Android: {err}")
                if self.app_open_wait_ms > 0:
                    await asyncio.sleep(self.app_open_wait_ms / 1000.0)
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

            if verb == "move":
                px, py = self.map_coords(cmd.args["x"], cmd.args["y"], frame=frame, device_size=dev_size)
                self._last_xy = (px, py)
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

            if verb == "click":
                px, py = self.map_coords(cmd.args["x"], cmd.args["y"], frame=frame, device_size=dev_size)
                self._last_xy = (px, py)
                btn = str(cmd.args.get("button", "left")).lower()
                if btn == "right":
                    await self._adb_shell(adb, target, f"input swipe {px} {py} {px} {py} 650")
                else:
                    await self._adb_shell(adb, target, f"input tap {px} {py}")
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

            if verb == "right_click":
                px, py = self.map_coords(cmd.args["x"], cmd.args["y"], frame=frame, device_size=dev_size)
                self._last_xy = (px, py)
                await self._adb_shell(adb, target, f"input swipe {px} {py} {px} {py} 650")
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

            if verb == "double_click":
                px, py = self.map_coords(cmd.args["x"], cmd.args["y"], frame=frame, device_size=dev_size)
                self._last_xy = (px, py)
                await self._adb_shell(adb, target, f"input tap {px} {py} && input tap {px} {py}")
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

            if verb == "drag":
                x1, y1 = self.map_coords(cmd.args["x1"], cmd.args["y1"], frame=frame, device_size=dev_size)
                x2, y2 = self.map_coords(cmd.args["x2"], cmd.args["y2"], frame=frame, device_size=dev_size)
                self._last_xy = (x2, y2)
                dist = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
                dur_ms = max(220, min(700, int(round(180 + dist * 0.25))))
                await self._adb_shell(adb, target, f"input swipe {x1} {y1} {x2} {y2} {dur_ms}")
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

            if verb == "scroll":
                px, py = self.map_coords(cmd.args["x"], cmd.args["y"], frame=frame, device_size=dev_size)
                dx = int(cmd.args.get("dx", 0))
                dy = int(cmd.args.get("dy", 0))
                # Keep swipe inside safe 12%..88% interior so we never trigger edge-back or status-bar pull
                sx = max(int(dw * 0.12), min(int(dw * 0.88), px))
                sy = max(int(dh * 0.15), min(int(dh * 0.85), py))
                # Desktop wheel convention: dy < 0 scrolls DOWN (finger swipes UP on touchscreen)
                step_y = int(max(1, min(10, abs(dy))) / 5.0 * (dh * 0.34)) if dy != 0 else 0
                step_x = int(max(1, min(10, abs(dx))) / 5.0 * (dw * 0.34)) if dx != 0 else 0
                ex = sx + (step_x if dx > 0 else -step_x)
                ey = sy + (step_y if dy > 0 else -step_y)
                ex = max(int(dw * 0.08), min(int(dw * 0.92), ex))
                ey = max(int(dh * 0.10), min(int(dh * 0.90), ey))
                await self._adb_shell(adb, target, f"input swipe {sx} {sy} {ex} {ey} 280")
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

            if verb in ("stroke", "circle", "ellipse"):
                import math

                pts: list[tuple[int, int]] = []
                if verb == "stroke":
                    pts = [self.map_coords(p[0], p[1], frame=frame, device_size=dev_size) for p in cmd.args.get("points", []) if len(p) >= 2]
                elif verb == "circle":
                    cx, cy = self.map_coords(cmd.args["cx"], cmd.args["cy"], frame=frame, device_size=dev_size)
                    rx_pt, _ = self.map_coords(float(cmd.args["cx"]) + float(cmd.args["r"]), cmd.args["cy"], frame=frame, device_size=dev_size)
                    r = max(4, abs(rx_pt - cx))
                    segs = 20
                    pts = [(int(round(cx + r * math.cos(2 * math.pi * i / segs))), int(round(cy + r * math.sin(2 * math.pi * i / segs)))) for i in range(segs + 1)]
                elif verb == "ellipse":
                    cx, cy = self.map_coords(cmd.args["cx"], cmd.args["cy"], frame=frame, device_size=dev_size)
                    rx_pt, _ = self.map_coords(float(cmd.args["cx"]) + float(cmd.args["rx"]), cmd.args["cy"], frame=frame, device_size=dev_size)
                    _, ry_pt = self.map_coords(cmd.args["cx"], float(cmd.args["cy"]) + float(cmd.args["ry"]), frame=frame, device_size=dev_size)
                    rx, ry = max(4, abs(rx_pt - cx)), max(4, abs(ry_pt - cy))
                    rad = math.radians(float(cmd.args.get("angle", 0.0)))
                    ca, sa = math.cos(rad), math.sin(rad)
                    segs = 20
                    for i in range(segs + 1):
                        th = 2 * math.pi * i / segs
                        lx, ly = rx * math.cos(th), ry * math.sin(th)
                        pts.append((int(round(cx + lx * ca - ly * sa)), int(round(cy + lx * sa + ly * ca))))
                if len(pts) >= 2:
                    parts = [f"input motionevent DOWN {pts[0][0]} {pts[0][1]}"]
                    for px, py in pts[1:]:
                        parts.append(f"input motionevent MOVE {px} {py}")
                    parts.append(f"input motionevent UP {pts[-1][0]} {pts[-1][1]}")
                    rc, _, _ = await self._adb_shell(adb, target, " && ".join(parts), timeout=12.0)
                    if rc != 0:
                        swipes = [f"input swipe {a[0]} {a[1]} {b[0]} {b[1]} 45" for a, b in zip(pts, pts[1:])]
                        await self._adb_shell(adb, target, " && ".join(swipes[:24]), timeout=12.0)
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

            if verb == "type":
                await self._type_text(adb, target, str(cmd.args.get("text", "")))
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

            if verb in ("press", "hotkey"):
                await self._press_keys(adb, target, list(cmd.args.get("keys", [])))
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

            return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)
        except Exception as exc:
            return ActionResult(
                command=cmd,
                ok=False,
                error=str(exc),
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )
