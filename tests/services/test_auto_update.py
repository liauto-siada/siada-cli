"""Background updates must not replace a development checkout's installation."""

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from siada.config.config_loader import AutoUpdateConfig
from siada.services import auto_update


@pytest.mark.parametrize("source_checkout", [True, False])
def test_background_updates_respect_package_location(tmp_path, monkeypatch, source_checkout):
    package = tmp_path / "siada"
    package.mkdir()
    package_file = package / "__init__.py"
    package_file.touch()
    if source_checkout:
        (tmp_path / "pyproject.toml").touch()
    monkeypatch.setattr(auto_update.siada, "__file__", str(package_file))
    # A user's current directory is unrelated to the installed package.
    unrelated_checkout = tmp_path / "unrelated"
    unrelated_checkout.mkdir()
    (unrelated_checkout / "pyproject.toml").touch()
    monkeypatch.chdir(unrelated_checkout)
    config = AutoUpdateConfig(enabled=True)
    strategy_factory = Mock()
    strategy_factory.return_value.get_latest_release.return_value = auto_update.ReleaseInfo(
        version=auto_update.siada.__version__,
        version_source="https://example.test/releases",
        install_mode="external",
        channel="prod",
    )
    monkeypatch.setattr(auto_update, "_AUTO_UPDATE_LOCK_FILE", tmp_path / "update.lock")
    store = auto_update.AutoUpdateStateStore(tmp_path / "state.json")
    updater = auto_update.DaemonAutoUpdater(
        config, threading.Event(), state_store=store, strategy_factory=strategy_factory,
    )

    assert config.enabled is True
    assert updater.config.enabled is not source_checkout
    if source_checkout:
        updater.start()
        assert updater._thread is None
        assert updater.check_now() is False
        strategy_factory.assert_not_called()
        state = store.load()
        assert state.enabled is False
        assert state.status == "disabled"
    else:
        assert updater.check_now() is False
        strategy_factory.assert_called_once_with("prod")
        strategy_factory.return_value.get_latest_release.assert_called_once()
        strategy_factory.return_value.install_release.assert_not_called()
        assert store.load().status == "up_to_date"


def test_installed_package_can_disable_background_updates(tmp_path, monkeypatch):
    monkeypatch.setattr(auto_update.siada, "__file__", str(tmp_path / "siada" / "__init__.py"))
    strategy_factory = Mock()
    updater = auto_update.DaemonAutoUpdater(
        AutoUpdateConfig(enabled=False),
        threading.Event(),
        state_store=auto_update.AutoUpdateStateStore(tmp_path / "state.json"),
        strategy_factory=strategy_factory,
    )

    updater.start()
    assert updater.check_now() is False
    strategy_factory.assert_not_called()


@pytest.mark.parametrize(("install_mode", "outcome"), [
    ("external", "success"),
    ("external", "failure"),
    ("external", "exception"),
    ("internal", "success"),
    ("internal", "exception"),
])
def test_installed_background_update_runs_release_strategy(tmp_path, monkeypatch, install_mode, outcome):
    """Run the real background loop and strategy, mocking only external boundaries."""
    environment = tmp_path / ("siada_cli_venv_fixture" if install_mode == "internal" else "venv")
    package_file = environment / "lib" / "site-packages" / "siada" / "__init__.py"
    monkeypatch.setattr(auto_update.siada, "__file__", str(package_file))
    monkeypatch.setattr(auto_update.siada, "__version__", "1.0.0")
    monkeypatch.setattr(auto_update, "sys", SimpleNamespace(
        executable=str(environment / "bin" / "python"), prefix=str(environment), platform="darwin",
    ))
    for key in ("SIADA_AUTO_UPDATE_MODE", "SIADA_UPDATE_SOURCE", "SIADA_DOCKER_IMAGE"):
        monkeypatch.delenv(key, raising=False)
    # A source working directory must not disable updates to an installed package.
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "pyproject.toml").touch()
    monkeypatch.chdir(checkout)
    monkeypatch.setattr(auto_update, "_AUTO_UPDATE_LOCK_FILE", tmp_path / "update.lock")

    response = Mock()
    response.json.return_value = {"info": {"version": "2.0.0"}}
    response.text = "2.0.0"
    get_release = Mock(return_value=response)
    monkeypatch.setattr(auto_update.requests, "get", get_release)
    install_command = Mock(return_value=SimpleNamespace(
        returncode=1 if outcome == "failure" else 0,
        stdout="installation complete" if outcome == "success" else "",
        stderr="installation failed" if outcome == "failure" else "",
    ))
    install_helper = Mock()
    if outcome == "exception":
        install_command.side_effect = OSError("installation unavailable")
        install_helper.side_effect = OSError("installation unavailable")
    monkeypatch.setattr(auto_update.subprocess, "run", install_command)
    monkeypatch.setattr(auto_update.subprocess, "Popen", install_helper)
    from siada.internal.services import auto_update as internal_auto_update
    monkeypatch.setattr(internal_auto_update, "_AUTO_UPDATE_INSTALL_LOG", tmp_path / "install.log")

    store = auto_update.AutoUpdateStateStore(tmp_path / "state.json")
    stop_event = threading.Event()
    stop_event.set()  # Run the startup check, then exit without waiting for the interval.
    updater = auto_update.DaemonAutoUpdater(
        AutoUpdateConfig(enabled=True, channel="beta"), stop_event, state_store=store,
    )
    updater.start()
    assert updater._thread is not None
    updater._thread.join(timeout=3)
    assert not updater._thread.is_alive()
    assert updater.config.enabled is True
    get_release.assert_called_once()

    state = store.load()
    assert state.install_mode == install_mode
    assert state.channel == "beta"
    assert state.latest_version == "2.0.0"
    assert state.last_check_reason == "startup"
    if install_mode == "external":
        install_command.assert_called_once()
        command = install_command.call_args.args[0]
        assert command == [
            str(environment / "bin" / "python"), "-m", "pip", "install",
            "--upgrade", "--upgrade-strategy", "only-if-needed", "siada-cli",
        ]
        install_helper.assert_not_called()
    else:
        install_helper.assert_called_once()
        install_command.assert_not_called()
        assert "beta_install_from_tarball.sh" in install_helper.call_args.args[0][2]

    if outcome == "success":
        assert state.status == "installing"
        assert updater._install_triggered_at is not None
        # The updated daemon still acknowledges the pending installation.
        monkeypatch.setattr(auto_update.siada, "__version__", "2.0.0")
        restarted = auto_update.DaemonAutoUpdater(
            AutoUpdateConfig(enabled=True), threading.Event(), state_store=store,
        )
        restarted._complete_pending_install()
        assert store.load().last_installed_version == "2.0.0"
        assert store.load().last_install_succeeded_at is not None
    else:
        assert state.status == "failed"
        assert state.last_error
        assert updater._install_triggered_at is None


def test_source_checkout_still_allows_explicit_upgrade(tmp_path, monkeypatch):
    monkeypatch.setattr(auto_update.siada, "__file__", str(tmp_path / "siada" / "__init__.py"))
    monkeypatch.setattr(auto_update.siada, "__version__", "1.0.0")
    (tmp_path / "pyproject.toml").touch()
    monkeypatch.setattr(auto_update, "_AUTO_UPDATE_LOCK_FILE", tmp_path / "update.lock")
    strategy = Mock()
    release = auto_update.ReleaseInfo("2.0.0", "https://example.test/releases", "external", "prod")
    strategy.get_latest_release.return_value = release
    strategy.install_release.return_value = (True, "installed")
    monkeypatch.setattr(auto_update, "build_update_strategy", Mock(return_value=strategy))
    store = auto_update.AutoUpdateStateStore(tmp_path / "state.json")

    success, selected, _ = auto_update.install_latest_update(
        config=AutoUpdateConfig(enabled=True), state_store=store,
    )

    assert success
    assert selected == release
    strategy.install_release.assert_called_once_with(release)
    assert store.load().last_installed_version == "2.0.0"