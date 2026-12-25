"""Streaming computer-use action parser and pluggable executors."""
from .android_executor import AndroidExecutor, capture_android_screen, check_android_permissions, list_android_devices
from .executor import (
    ActionExecutor,
    CallbackExecutor,
    DryRunExecutor,
    MacOSExecutor,
    capture_macos_screen,
    capture_platform_screen,
    check_platform_permissions,
    make_platform_executor,
    normalize_device_target,
)
from .parser import LineActionParser, parse_action_line
from .windows_executor import WindowsExecutor, capture_windows_screen, check_windows_permissions

__all__ = [
    "ActionExecutor",
    "AndroidExecutor",
    "CallbackExecutor",
    "DryRunExecutor",
    "LineActionParser",
    "MacOSExecutor",
    "WindowsExecutor",
    "capture_android_screen",
    "capture_macos_screen",
    "capture_platform_screen",
    "capture_windows_screen",
    "check_android_permissions",
    "check_platform_permissions",
    "check_windows_permissions",
    "list_android_devices",
    "make_platform_executor",
    "normalize_device_target",
    "parse_action_line",
]
