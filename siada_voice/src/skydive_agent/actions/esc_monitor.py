"""macOS global physical-Esc monitor using Quartz listen-only CGEventTap.

Because the local Python brain already holds persistent macOS Accessibility permission
(unaffected by ad-hoc `.app` rebuilds), this monitor guarantees pressing physical `Esc`
always aborts a runaway task immediately (and double-Esc pauses 24/7 listening), while
ignoring synthetic `press esc` events posted by `MacOSExecutor`.
"""
from __future__ import annotations

import asyncio
import sys
import threading
import time
from typing import Callable

SYNTHETIC_EVENT_TAG = 0x534B5944  # "SKYD" (Python MacOSExecutor)
SWIFT_SYNTHETIC_EVENT_TAG = 0x05C7D1FE  # MiniSkydiveConstants.syntheticEventTag (Swift QuartzActionExecutor)
_SYNTHETIC_EVENT_TAGS = frozenset({SYNTHETIC_EVENT_TAG, SWIFT_SYNTHETIC_EVENT_TAG})
_ESC_KEYCODE = 53


class GlobalEscMonitor:
    """Listens globally for physical Escape presses on macOS without blocking OS input."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        on_esc: Callable[[bool], None],
        *,
        double_window_s: float = 0.65,
    ) -> None:
        self._loop = loop
        self._on_esc = on_esc
        self._double_window_s = double_window_s
        self._thread: threading.Thread | None = None
        self._runloop: object | None = None
        self._tap: object | None = None
        self._stop_flag = threading.Event()
        self._last_esc_ts: float = 0.0

    def start(self) -> bool:
        if self._thread is not None:
            return False
        if sys.platform == "win32":
            return self._start_windows()
        if sys.platform != "darwin":
            return False
        self._stop_flag.clear()
        ready = threading.Event()
        ok_box = [False]

        def _worker() -> None:
            try:
                import Quartz

                def _cb(proxy, ev_type, event, refcon):  # type: ignore[no-untyped-def]
                    try:
                        if ev_type in (
                            Quartz.kCGEventTapDisabledByTimeout,
                            Quartz.kCGEventTapDisabledByUserInput,
                        ):
                            if self._tap is not None:
                                Quartz.CGEventTapEnable(self._tap, True)
                            return event
                        if ev_type != Quartz.kCGEventKeyDown:
                            return event
                        keycode = int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode))
                        if keycode != _ESC_KEYCODE:
                            return event
                        tag = int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGEventSourceUserData))
                        if tag in _SYNTHETIC_EVENT_TAGS:
                            return event
                        now = time.monotonic()
                        is_double = (now - self._last_esc_ts) <= self._double_window_s
                        self._last_esc_ts = now
                        if not self._loop.is_closed():
                            self._loop.call_soon_threadsafe(self._on_esc, is_double)
                    except Exception:
                        pass
                    return event

                tap = Quartz.CGEventTapCreate(
                    Quartz.kCGSessionEventTap,
                    Quartz.kCGHeadInsertEventTap,
                    Quartz.kCGEventTapOptionListenOnly,
                    Quartz.CGEventMaskBit(Quartz.kCGEventKeyDown),
                    _cb,
                    None,
                )
                if tap is None:
                    ready.set()
                    return
                self._tap = tap
                src = Quartz.CFMachPortCreateRunLoopSource(None, tap, 0)
                rl = Quartz.CFRunLoopGetCurrent()
                self._runloop = rl
                Quartz.CFRunLoopAddSource(rl, src, Quartz.kCFRunLoopCommonModes)
                Quartz.CGEventTapEnable(tap, True)
                ok_box[0] = True
                ready.set()
                Quartz.CFRunLoopRun()
            except Exception:
                ready.set()
            finally:
                self._tap = None
                self._runloop = None

        self._thread = threading.Thread(target=_worker, name="skydive-esc-monitor", daemon=True)
        self._thread.start()
        ready.wait(timeout=1.0)
        return ok_box[0]

    def _start_windows(self) -> bool:
        """Poll Win32 `GetAsyncKeyState(VK_ESCAPE)` without installing a global low-level hook that can stall UI."""
        self._stop_flag.clear()
        try:
            import ctypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        except Exception:
            return False

        from .windows_executor import recent_synthetic_esc

        def _win_worker() -> None:
            was_down = bool(user32.GetAsyncKeyState(0x1B) & 0x8000)
            while not self._stop_flag.is_set():
                try:
                    is_down = bool(user32.GetAsyncKeyState(0x1B) & 0x8000)
                    if is_down and not was_down and not recent_synthetic_esc():
                        now = time.monotonic()
                        is_double = (now - self._last_esc_ts) <= self._double_window_s
                        self._last_esc_ts = now
                        if not self._loop.is_closed():
                            self._loop.call_soon_threadsafe(self._on_esc, is_double)
                    was_down = is_down
                except Exception:
                    pass
                self._stop_flag.wait(0.025)

        self._thread = threading.Thread(target=_win_worker, name="skydive-win-esc-monitor", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_flag.set()
        rl = self._runloop
        if rl is not None:
            try:
                import Quartz

                Quartz.CFRunLoopStop(rl)
            except Exception:
                pass
        t = self._thread
        self._thread = None
        if t is not None and t.is_alive():
            t.join(timeout=0.5)
