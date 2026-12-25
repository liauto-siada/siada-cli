"""Serve local desktop settings without starting the terminal UI."""

import argparse
import json
import sys

from siada.config.conf_store import get_conf_path, read_conf_dict


def main(args: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--desktop-account", required=True, choices=(
        "settings", "settings-read", "settings-save", "dictation-shortcut",
    ))
    action = parser.parse_args(args).desktop_account
    if action in {"settings-read", "settings-save"}:
        from siada.config.desktop_settings import SettingsError, read_settings, save_settings

        try:
            if action == "settings-read":
                result = read_settings()
            else:
                save_settings(json.loads(sys.stdin.read(262_145)))
                result = {"saved": True}
        except SettingsError as exc:
            result = {"error": str(exc)}
        except (ValueError, OSError):
            result = {"error": "无法处理设置，请重试。"}
    elif action == "dictation-shortcut":
        errors: list[str] = []
        config = read_conf_dict(on_error=errors.append)
        if errors:
            print("Unable to read Siada settings.", file=sys.stderr)
            return 1
        default_shortcut = "Alt+Shift+Space" if sys.platform == "win32" else "Fn"
        section = config.get("dictation")
        shortcut = section.get("shortcut", default_shortcut) if isinstance(section, dict) else default_shortcut
        if (
            not isinstance(shortcut, str)
            or (sys.platform == "win32" and (shortcut == "Fn" or "Command+" in shortcut))
        ):
            shortcut = default_shortcut
        result = {"shortcut": shortcut}
    else:
        result = {"path": str(get_conf_path())}
    print(json.dumps(result, allow_nan=False))
    return 0