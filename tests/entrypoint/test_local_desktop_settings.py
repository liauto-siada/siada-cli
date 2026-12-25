"""Exercise the local desktop CLI without a user profile or model credentials."""

import json
from pathlib import Path
import subprocess
import sys

import pytest

from siada.entrypoint import desktop_account


@pytest.mark.parametrize("action", ["status", "login", "logout", "settings-journal-preview", "settings-journal-import"])
def test_account_and_cloud_actions_are_not_registered(action, capsys):
    with pytest.raises(SystemExit) as error:
        desktop_account.main(["--desktop-account", action])
    assert error.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_desktop_settings_without_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    cli = Path(sys.executable).with_name("siada-cli.exe" if sys.platform == "win32" else "siada-cli")

    def call(action, data=None):
        result = subprocess.run(
            [cli, "--desktop-account", action], cwd=tmp_path, check=True,
            input=json.dumps(data), text=True, capture_output=True, timeout=20,
        )
        return json.loads(result.stdout)

    assert call("dictation-shortcut")["shortcut"]
    settings = call("settings-read")
    fields = {field["key"] for group in settings["groups"] for field in group["fields"]}
    assert {"llm_config.api_key", "llm_config.base_url", "client.enabled"} <= fields
    assert "client.enable_cloud" not in fields
    assert call("settings-save", {"ui.theme": "dark"}) == {"saved": True}
    assert call("settings-read")["values"]["ui.theme"] == "dark"