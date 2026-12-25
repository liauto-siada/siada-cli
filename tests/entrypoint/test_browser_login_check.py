import os
import sys

import pytest

from siada.entrypoint.browser_check import browser_check


@pytest.mark.parametrize("config,status", [
    ({"provider": "default", "base_url": "https://example.test", "api_key": "synthetic"}, "ready"),
    ({}, "login_required"),
    ({"provider": "default", "base_url": "https://example.test"}, "login_required"),
])
def test_browser_login_check(monkeypatch, config, status):
    from siada.config import conf_store

    monkeypatch.setattr(conf_store, "get_conf_section", lambda _: config)
    monkeypatch.setitem(sys.modules, "siada.internal.services.idaas.auth_store", None)
    result = browser_check()
    assert result["auth"]["status"] == status
    assert "synthetic" not in str(result)


@pytest.mark.parametrize(("api_key", "status"), [
    ("synthetic-key", "ready"),
    (None, "login_required"),
])
def test_environment_backed_key_controls_startup_login(monkeypatch, tmp_path, api_key, status):
    from siada.config import conf_store
    from siada.entrypoint.login import login_prompt

    conf = tmp_path / "conf.yaml"
    conf.write_text(
        'llm_config:\n  provider: default\n  base_url: https://example.test/v1\n'
        '  api_key: "${SIADA_TEST_LOGIN_KEY}"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(conf_store, "get_conf_path", lambda: conf)
    monkeypatch.setattr(conf_store, "_warned_errors", set())
    monkeypatch.setattr(login_prompt, "_applied_api_key_config", None)
    monkeypatch.setitem(sys.modules, "siada.internal.services.idaas.auth_store", None)
    monkeypatch.setenv("API_KEY", "previous-key")
    monkeypatch.setenv("BASE_URL", "https://previous.example.test/v1")
    if api_key is None:
        monkeypatch.delenv("SIADA_TEST_LOGIN_KEY", raising=False)
    else:
        monkeypatch.setenv("SIADA_TEST_LOGIN_KEY", api_key)

    result = browser_check()
    assert result["auth"]["status"] == status
    assert "synthetic-key" not in str(result)

    login = login_prompt._check_stored_api_key_config()
    applied_config = login_prompt.get_applied_api_key_config()
    if api_key is None:
        assert login is None
        assert applied_config is None
        assert os.environ["API_KEY"] == "previous-key"
        assert os.environ["BASE_URL"] == "https://previous.example.test/v1"
    else:
        assert login == "api-key-configured"
        assert applied_config["api_key"] == os.environ["API_KEY"] == api_key
        assert os.environ["BASE_URL"] == "https://example.test/v1"


def test_invalid_config_reports_unknown(monkeypatch):
    from siada.config import conf_store

    monkeypatch.setattr(conf_store, "get_conf_section", lambda _: (_ for _ in ()).throw(ValueError("secret")))
    assert browser_check()["auth"]["status"] == "unknown"


@pytest.mark.parametrize("valid,status", [(True, "ready"), (False, "login_required")])
def test_account_login_checks_token_without_returning_credentials(monkeypatch, valid, status):
    from types import SimpleNamespace
    from siada.config import conf_store

    monkeypatch.setattr(conf_store, "get_conf_section", lambda _: {})
    monkeypatch.setitem(sys.modules, "siada.internal.services.idaas.auth_store", SimpleNamespace(
        get_stored_user_id=lambda: "synthetic-user",
        get_stored_access_token=lambda: "synthetic-token",
        is_token_valid=lambda _: valid,
    ))
    result = browser_check()
    assert result["auth"]["status"] == status
    assert "synthetic" not in str(result)