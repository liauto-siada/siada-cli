"""Check the packaged Electron notebook against the real local Journal service."""

import asyncio
from base64 import b64decode
from io import BytesIO
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from unittest.mock import AsyncMock
from uuid import uuid4
import wave

import httpx
import pytest

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.conf_store import read_conf_dict
from siada.config.config_loader import ClientConfig
from siada.services.proactive import production, production_references
from siada.services.proactive.interactive_pages import InteractivePages
from siada.services.proactive.models import NoteAttachment
from siada.services.proactive.tags import TagService
from siada_ui.acp_host import BrowserAcpHost


def _resolve_test_cli() -> str:
    scripts_dir = Path(sys.executable).parent
    candidates = ("siada-cli.exe", "siada-cli.cmd") if sys.platform == "win32" else ("siada-cli",)
    for name in candidates:
        candidate = scripts_dir / name
        if candidate.is_file():
            return str(candidate)
    return str(scripts_dir / candidates[0])


@pytest.mark.parametrize("verify", [
    "journal", "notch-note", "acp", "local", "settings",
    "settings-old-cli", "dictation-settings",
])
def test_desktop_journal(tmp_path, monkeypatch, verify):
    executable = os.environ.get("SIADA_DESKTOP_TEST_EXECUTABLE")
    if not executable:
        pytest.skip("Set SIADA_DESKTOP_TEST_EXECUTABLE to a packaged Siada executable")
    monkeypatch.setattr(production, "run_production_memory_agent", AsyncMock(return_value=""))
    monkeypatch.setattr(production_references, "memory_references", lambda: {})
    monkeypatch.setattr(InteractivePages, "start", lambda _worker: None)
    if verify in {"journal", "acp"}:
        monkeypatch.setattr("siada.provider.default.asr.DefaultRealtimeASRProvider.is_available", lambda *_: True)
    data = tmp_path / "data"
    services = ProactiveWebServices(data)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    fixture = Path(__file__).resolve().parents[2] / "siada_app" / "acp-fixture.py"
    host = BrowserAcpHost(command=(sys.executable, str(fixture)), workspace=workspace)
    monkeypatch.setattr("siada_ui.acp_host.BrowserAcpHost", lambda: host)
    monkeypatch.setattr("siada.services.session_management.list_acp_sessions", lambda: [])
    runtime = ProactiveWebRuntime(ClientConfig(True, 0), data, services=services)
    notch_defaults = f"io.github.oiloil.NotchNotes.fixture.{uuid4().hex}" if verify == "notch-note" else None

    async def model(stage, _messages, _current_time):
        return {"deciding": {"needsQuestion": False}, "time": {"occurred_time": None}}[stage]

    runtime.start()
    try:
        status = runtime.wait_for_listener()
        assert status["business_ready"], status

        async def configure():
            services.journal.model = model
            services.production.agent = AsyncMock(return_value={})
            storage = services.topics.storage
            storage.create("goals", {"title": "Desktop goal fixture"})
            topic = storage.create("topics", {"name": "Desktop theme fixture"})
            tags = TagService(storage)
            tag = tags.execute({"operation": "create", "name": "Desktop tag fixture"})["tag"]
            tags.execute({
                "operation": "link", "tag_id": tag["id"],
                "application_type": "topic", "application_id": topic["id"],
            })
            storage.publish_file(
                "topics", topic["id"], "content",
                "## 阅读笔记\n\n测试正文。\n\n> 测试引用。\n\n```\ncode example\n```",
            )
            voice = BytesIO()
            with wave.open(voice, "wb") as audio:
                audio.setparams((1, 2, 8000, 0, "NONE", ""))
                audio.writeframes(b"\0\0" * 4000)
            for kind, name, mime, data in (
                ("image", "bot-photo.png", "image/png", b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jf2sAAAAASUVORK5CYII="
                )),
                ("audio", "bot-voice.wav", "audio/wav", voice.getvalue()),
                ("file", "bot-document.txt", "text/plain", b"Original Feishu document"),
            ):
                entry_id = await services.journal.save_raw_note(
                    f"fixture-{kind}", name, NoteAttachment(kind=kind, name=name, media_type=mime, data=data),
                )
                if kind == "image":
                    storage.update("entries", entry_id, {"occurred_time": "2000-01-01 00:00:00"})

        if verify == "journal":
            asyncio.run_coroutine_threadsafe(configure(), runtime._loop).result(3)
        capture = Path(os.environ.get("SIADA_DESKTOP_JOURNAL_CAPTURE", tmp_path / "capture"))
        settings_config = capture / "settings-home" / ".siada-cli" / "conf.yaml"
        env = {**os.environ, "SIADA_APP_JOURNAL_FIXTURE_ORIGIN": status["url"],
               "SIADA_APP_JOURNAL_FIXTURE_ATTACHMENTS": "1"}
        if notch_defaults:
            env["NOTCHNOTES_DEFAULTS_SUITE"] = notch_defaults
        if verify == "settings":
            env.setdefault("SIADA_APP_ACP_COMMAND", _resolve_test_cli())
            settings_config.parent.mkdir(parents=True, exist_ok=True)
            settings_config.write_text(
                "# retain this comment\nui:\n  theme: dark\nclient:\n  port: 4173\n"
                "llm_config:\n  provider: default\n  model: old\n  api_key: fixture-secret\n"
                "fast_llm_config:\n  model: saved-custom-fast\n"
                "refresh_token: fixture-account\nmemory:\n  user_char_limit: 1500\n",
                encoding="utf-8",
            )
            settings_config.with_name("models-dev-cache.json").write_text(
                '{"openai":{"models":{"openai-fixture":{"tool_call":true}}},'
                '"deepseek":{"models":{"deepseek-fixture":{"tool_call":true}}}}',
                encoding="utf-8",
            )
        elif verify == "dictation-settings":
            env.setdefault("SIADA_APP_ACP_COMMAND", _resolve_test_cli())
            env.pop("SIADA_DICTATION_POLISH", None)
        elif verify == "settings-old-cli":
            if sys.platform == "win32":
                old_cli = tmp_path / "old-siada-cli.cmd"
                old_cli.write_text(
                    "@echo off\r\necho siada-cli: error: argument --desktop-account: invalid choice: '%~2' 1>&2\r\nexit /b 2\r\n",
                    encoding="utf-8",
                )
            else:
                old_cli = tmp_path / "old-siada-cli"
                old_cli.write_text(
                    "#!/bin/sh\nprintf '%s\\n' \"siada-cli: error: argument --desktop-account: invalid choice: '$2'\" >&2\n"
                    "exit 2\n",
                    encoding="utf-8",
                )
                old_cli.chmod(0o700)
            env["SIADA_APP_ACP_COMMAND"] = str(old_cli)
        result = subprocess.run(
            # Capture occluded test windows even when the GPU compositor is suspended.
            [executable, "--disable-gpu", "--disable-renderer-backgrounding",
             "--disable-backgrounding-occluded-windows", "--use-mock-keychain", f"--user-data-dir={tmp_path / 'profile'}",
             f"--capture-to={capture}", f"--verify-{verify}"],
            env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=100, check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        if verify == "local":
            assert "Local workspace verified" in result.stdout
            with sqlite3.connect(services.runtime.storage.path) as db:
                assert db.execute("SELECT count(*) FROM entries WHERE content = 'Local journal fixture'").fetchone() == (1,)
                assert db.execute("SELECT count(*) FROM goals WHERE title = 'Local goal fixture'").fetchone() == (1,)
        elif verify == "settings":
            assert "Desktop settings form verified" in result.stdout
            settings = read_conf_dict(settings_config)
            assert settings == {
                "ui": {"theme": "light"}, "client": {"enabled": True, "port": 0},
                "journal": {"followup_before_save": True},
                "llm_config": {"model": "desktop-fixture-model", "provider": "default",
                               "base_url": "https://api.openai.com/v1", "reasoning_effort": "high"},
                "fast_llm_config": {"model": "openai-fixture"},
                "decision_model_config": {"endpoint": "https://fixture.example/decisions"},
                "sub_agent": {"llm_config": {"model": "openai-fixture", "reasoning_effort": "medium"}},
                "memory": {"enabled": False, "user_char_limit": 1500},
                "refresh_token": "fixture-account",
            }
            assert "# retain this comment" in settings_config.read_text(encoding="utf-8")
        elif verify == "dictation-settings":
            assert "Desktop dictation polish settings verified" in result.stdout
        elif verify == "settings-old-cli":
            assert "Desktop settings CLI version error verified" in result.stdout
        elif verify == "acp":
            assert "ACP accepted local PNG, TXT and PDF attachments" in result.stdout
            assert "Restored the pending ACP permission after a renderer reload" in result.stdout
            assert "Recent conversations verified source filtering, sidebar collapse, and visit navigation" in result.stdout
            assert "Workspace picker and composer status verified" in result.stdout
            assert "Composer microphone, draft, stop, and FIFO queue verified" in result.stdout
        elif verify == "notch-note":
            assert "Embedded NotchNotes opened from the Siada bundle" in result.stdout
            assert "NotchNotes dictation requests reached the desktop bridge" in result.stdout
            assert "NotchNotes reopened the main Siada window" in result.stdout
            assert "NotchNotes saved to Journal" in result.stdout
            if sys.platform == "darwin":
                helper = Path(executable).parents[1] / "Helpers/NotchNotes.app/Contents/MacOS/NotchNotes"
                for _ in range(30):
                    processes = subprocess.check_output(["ps", "-ax", "-o", "comm="], text=True)
                    if str(helper.resolve()) not in processes.splitlines():
                        break
                    time.sleep(0.1)
                else:
                    pytest.fail("The embedded NotchNotes process survived Siada's exit")
            with httpx.Client(base_url=status["url"], trust_env=False) as client:
                response = client.get("/api/entries")
                response.raise_for_status()
            assert [row["entry"]["content"] for row in response.json()["items"]] == [
                "  NotchNotes fixture\n中文 🌿  ",
            ]
        else:
            assert "Main window Journal editor and attachment download verified" in result.stdout
            assert (capture / "bot-document.txt").read_bytes() == b"Original Feishu document"
            with httpx.Client(base_url=status["url"], trust_env=False) as client:
                entries = client.get("/api/entries").raise_for_status().json()["items"]
            assert sum(row["entry"]["content"] == "Shared Journal page fixture" for row in entries) == 1
    finally:
        runtime.stop()
        if notch_defaults and sys.platform == "darwin":
            subprocess.run(["/usr/bin/defaults", "delete", notch_defaults], capture_output=True, check=False)