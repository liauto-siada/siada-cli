"""Source installer tests with disposable files and no network access."""

import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

if sys.platform == "win32":
    pytest.skip("The source installer uses POSIX file locks", allow_module_level=True)

from scripts import local_install as install
from scripts import start_desktop as desktop
from siada.agent_hub.proactive.instance_lock import owns_other_data_directory


@pytest.mark.skipif(
    sys.platform != "darwin" or os.getenv("SIADA_TEST_MACOS_INSTALL") != "1",
    reason="Set SIADA_TEST_MACOS_INSTALL=1 in a macOS desktop session to launch a temporary app",
)
def test_quit_observes_app_exit(tmp_path, monkeypatch):
    app = tmp_path.resolve() / "QuitProbe.app"
    monkeypatch.setattr(install, "APP", app)
    subprocess.run(["osacompile", "-s", "-o", app, "-e", "on idle\nreturn 30\nend idle"], check=True)
    with subprocess.Popen([app / "Contents/MacOS/applet"]) as probe:
        try:
            deadline = time.monotonic() + 10
            while install.output(
                "osascript", "-l", "JavaScript", "-e",
                "ObjC.import('AppKit'); const app = $.NSRunningApplication"
                f".runningApplicationWithProcessIdentifier({probe.pid}); app && app.finishedLaunching",
            ) != "true":
                assert probe.poll() is None and time.monotonic() < deadline
                time.sleep(0.1)
            install.quit_installed_app()
            assert probe.wait(timeout=3) == 0
            install.quit_installed_app()
        finally:
            if probe.poll() is None:
                probe.kill()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "HOME", tmp_path)
    monkeypatch.setattr(install, "STORE", tmp_path / "store")
    monkeypatch.setattr(install, "BIN", tmp_path / "bin")
    monkeypatch.setattr(install, "APP", tmp_path / "Applications/Siada.app")
    monkeypatch.setattr(install, "prepare_node", lambda: Path("/example/node"))
    monkeypatch.setattr(install, "output", lambda *args: "siada-cli synthetic")
    monkeypatch.setattr(install, "quit_installed_app", Mock())

    def build_cli(folder, node):
        env = folder / "venv"
        (env / "bin").mkdir(parents=True)
        for command in install.COMMANDS:
            path = env / "bin" / command
            path.write_text("new")
            path.chmod(0o700)
        return env

    def build_app(folder):
        app = folder / "Siada.app"
        app.mkdir()
        (app / "version").write_text("new")
        return app

    monkeypatch.setattr(install, "build_cli", Mock(side_effect=build_cli))
    monkeypatch.setattr(install, "build_app", Mock(side_effect=build_app))
    monkeypatch.setattr(install, "run", Mock())
    return tmp_path


@pytest.mark.parametrize("mode", ["", "--only-cli", "--only-app"])
def test_install_modes(home, monkeypatch, mode):
    monkeypatch.setattr(sys, "argv", ["local_install.sh"] + ([mode] if mode else []))
    install.BIN.mkdir()
    cli = install.BIN / "siada-cli"
    cli.write_text("old")
    cli.chmod(0o700)
    install.main()
    assert cli.read_text() == ("old" if mode == "--only-app" else "new")
    assert install.APP.exists() == (mode != "--only-cli")
    assert install.build_cli.called == (mode != "--only-app")
    assert install.build_app.called == (mode != "--only-cli")
    if mode == "--only-cli":
        install.run.assert_not_called()
    elif mode == "--only-app":
        assert install.run.call_args.args[0] == "open"
    else:
        assert install.run.call_args.args[0] == cli.resolve().with_name("python")
        assert install.run.call_args.args[3:5] == (cli, install.APP)
        assert next(install.STORE.glob("release-*/previous/siada-cli")).read_text() == "old"


def test_failure_restores_app_and_dangling_link(home, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["local_install.sh"])
    install.APP.mkdir(parents=True)
    (install.APP / "version").write_text("old")
    install.BIN.mkdir()
    cli = install.BIN / "siada-cli"
    cli.symlink_to("missing")
    install.run.side_effect = RuntimeError("launch failed")
    with pytest.raises(RuntimeError, match="launch failed"):
        install.main()
    assert cli.readlink() == Path("missing")
    assert (install.APP / "version").read_text() == "old"
    assert not (install.BIN / "siada-acp").exists()


def test_invalid_download_is_not_installed(home, monkeypatch):
    install.STORE.mkdir()
    monkeypatch.setattr(install, "run", lambda *args: args[-2].write_bytes(b"invalid"))
    with pytest.raises(RuntimeError, match="Checksum"):
        install.download("https://example.org/installer.zip", "0" * 64)
    assert not (install.STORE / "downloads/installer.zip").exists()


def test_config_rollback_preserves_user_settings(tmp_path, monkeypatch):
    conf = tmp_path / "conf.yaml"
    original = "# local\nclient:\n  port: 0\n  enabled: false\n"
    conf.write_text(original)
    backup = tmp_path / "previous"
    backup.mkdir()
    monkeypatch.setattr(desktop, "get_conf_path", lambda: conf)
    update = desktop.update_conf
    monkeypatch.setattr(desktop, "update_conf", lambda callback: update(callback, conf))
    monkeypatch.setattr(desktop, "current_daemon", lambda: None)
    child = Mock()
    child.poll.return_value = None
    monkeypatch.setattr(desktop, "launch", lambda _: child)

    def fail(*args):
        assert "enabled: true" in conf.read_text()
        assert "port: 0" in conf.read_text()
        raise RuntimeError("wrong service")

    monkeypatch.setattr(desktop, "verify_service", fail)
    with pytest.raises(RuntimeError, match="wrong service"):
        desktop.activate(tmp_path / "cli", tmp_path / "app", backup)
    child.terminate.assert_called_once()
    assert conf.read_text() == original


def test_service_must_belong_to_new_daemon(monkeypatch, tmp_path):
    child = Mock(pid=123)
    child.poll.return_value = None
    monkeypatch.setattr(desktop, "query_status", lambda: {"pid": 234, "business_ready": True})
    monkeypatch.setattr(desktop.time, "monotonic", Mock(side_effect=[0, 1, 61]))
    monkeypatch.setattr(desktop.time, "sleep", lambda _: None)
    with pytest.raises(TimeoutError):
        desktop.verify_service(child, tmp_path / "cli")


def test_daemon_lock_is_scoped_to_home(tmp_path, monkeypatch):
    from siada.foundation import constants
    monkeypatch.setattr(constants, "SIADA_HOME", tmp_path)
    files = []
    proc = SimpleNamespace(open_files=lambda: files)
    assert not owns_other_data_directory(proc)
    files.append(SimpleNamespace(path=str(tmp_path / "daemon.lock")))
    assert not owns_other_data_directory(proc)
    files[0].path = str(tmp_path / "other/daemon.lock")
    assert owns_other_data_directory(proc)


@pytest.mark.parametrize("args", [["--no-such-flag"], ["--only-app", "--only-cli"]])
def test_invalid_modes_exit_before_bootstrap(args):
    result = subprocess.run(["bash", install.ROOT / "scripts/local_install.sh", *args], capture_output=True)
    assert result.returncode == 2
    assert b"Usage" in result.stderr