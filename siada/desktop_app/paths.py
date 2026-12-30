"""Filesystem paths and platform locations for Siada Desktop App."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys

APP_NAME = "Siada"
MACOS_BUNDLE_NAME = "Siada.app"
MACOS_VOICE_BUNDLE_NAME = "Siada Voice.app"
MACOS_BUNDLE_IDS = ("ai.siada.desktop", "ai.miniskydive.app")
MACOS_LOCAL_SIGN_CN = "Siada Local Code Signing"


def desktop_state_dir() -> Path:
    """Return the metadata directory storing desktop installation state."""
    override = os.environ.get("SIADA_DESKTOP_STATE_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".siada-cli" / "desktop_app"


def installed_manifest_path() -> Path:
    """Return the path to the local installed-version metadata JSON file."""
    return desktop_state_dir() / "installed.json"


def macos_app_support_dir() -> Path:
    """Return ~/Library/Application Support/Siada."""
    return Path.home() / "Library" / "Application Support" / APP_NAME


def macos_keychain_path() -> Path:
    """Return the user-owned keychain storing the local code-signing identity."""
    return macos_app_support_dir() / "codesign.keychain-db"


def macos_voice_app_path() -> Path:
    """Return the materialized standalone path for Siada Voice.app."""
    return macos_app_support_dir() / MACOS_VOICE_BUNDLE_NAME


def macos_install_dir() -> Path:
    """Choose /Applications when writable, otherwise fall back to ~/Applications."""
    override = os.environ.get("SIADA_APP_INSTALL_DIR")
    if override:
        return Path(override).expanduser()
    system_apps = Path("/Applications")
    if system_apps.is_dir() and os.access(system_apps, os.W_OK):
        return system_apps
    return Path.home() / "Applications"


def macos_install_target() -> Path:
    """Return the target Siada.app bundle path on macOS."""
    return macos_install_dir() / MACOS_BUNDLE_NAME


def macos_alternate_target(selected_target: Path) -> Path | None:
    """Return the other standard Applications location if different from selected_target."""
    system_target = Path("/Applications") / MACOS_BUNDLE_NAME
    user_target = Path.home() / "Applications" / MACOS_BUNDLE_NAME
    resolved = selected_target.resolve()
    if resolved == system_target.resolve():
        return user_target
    if resolved == user_target.resolve():
        return system_target
    return None


def windows_install_dir() -> Path:
    """Return %LOCALAPPDATA%\\Programs\\Siada (or override for testing)."""
    override = os.environ.get("SIADA_APP_INSTALL_DIR")
    if override:
        return Path(override).expanduser()
    local_app_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    return base / "Programs" / APP_NAME


def current_cli_executable() -> Path:
    """Locate the siada-cli executable paired with the active Python interpreter."""
    exe_name = "siada-cli.exe" if sys.platform.startswith("win") else "siada-cli"
    sibling = Path(sys.executable).resolve().parent / exe_name
    if sibling.is_file():
        return sibling
    # Check non-resolved sys.executable parent (important for virtualenv symlinks).
    venv_sibling = Path(sys.executable).parent / exe_name
    if venv_sibling.is_file():
        return venv_sibling
    found = shutil.which(exe_name) or shutil.which("siada-cli")
    if found:
        return Path(found)
    raise FileNotFoundError(
        "Could not locate siada-cli alongside the current Python environment."
    )
