"""Browser protocol commands bypass terminal startup and respect literal args."""

from types import SimpleNamespace

import pytest


@pytest.fixture
def launcher(monkeypatch, tmp_path):
    from siada.entrypoint import launch_ui_with_acp

    monkeypatch.setenv("SIADA_BROWSER_HOME", str(tmp_path / "browser"))
    monkeypatch.setattr(launch_ui_with_acp, "remove_console_handler", lambda: None)

    def unexpected_startup(*_args, **_kwargs):
        pytest.fail("Browser protocol commands must bypass ordinary startup")

    for name in (
        "_run_first_time_setup_if_needed",
        "_resolve_workspace",
        "_parse_args",
        "_launch_ui",
        "missing_launch_directory_error",
    ):
        monkeypatch.setattr(launch_ui_with_acp, name, unexpected_startup)
    return launch_ui_with_acp


@pytest.mark.parametrize(
    "arguments,reconfigure",
    [
        (["--browser-login"], False),
        (["--browser-login", "--reconfigure"], True),
        (["--browser-login", "--", "--reconfigure"], False),
    ],
)
def test_login_dispatches_before_terminal_startup(
    launcher, monkeypatch, arguments, reconfigure
):
    from siada.entrypoint import browser_login

    calls = []
    monkeypatch.setattr("sys.argv", ["siada-cli", *arguments])
    monkeypatch.setattr(
        browser_login, "main",
        lambda **kwargs: calls.append(kwargs) or 7,
    )

    assert launcher.main() == 7
    assert calls == [{"reconfigure": reconfigure}]


def test_readiness_check_dispatches_before_terminal_startup(launcher, monkeypatch):
    from siada.entrypoint import browser_check, browser_login

    monkeypatch.setattr("sys.argv", ["siada-cli", "--browser-check", "--", "--browser-login"])
    monkeypatch.setattr(browser_check, "main", lambda: 3)
    monkeypatch.setattr(browser_login, "main", lambda **_: pytest.fail("Literal login flag"))

    assert launcher.main() == 3


@pytest.mark.parametrize("literal", ["--browser-login", "--browser-check"])
def test_literal_browser_flags_follow_normal_ui_path(launcher, monkeypatch, literal):
    from siada.entrypoint import browser_check, browser_login

    monkeypatch.setattr("sys.argv", ["siada-cli", "--", literal])
    monkeypatch.setattr(browser_login, "main", lambda **_: pytest.fail("Literal login flag"))
    monkeypatch.setattr(browser_check, "main", lambda: pytest.fail("Literal check flag"))
    monkeypatch.setattr(launcher, "missing_launch_directory_error", lambda _: None)
    monkeypatch.setattr(launcher, "_run_first_time_setup_if_needed", lambda: None)
    monkeypatch.setattr(launcher, "_resolve_workspace", lambda: ("/synthetic", None))
    monkeypatch.setattr(launcher, "_parse_args", lambda _: SimpleNamespace())
    monkeypatch.setattr(launcher, "_check_resume_workspace", lambda *_: 0)
    monkeypatch.setattr(launcher, "_launch_ui", lambda *_: 11)

    assert launcher.main() == 11