"""Regression tests for process-level default-provider request headers."""

from dataclasses import FrozenInstanceError
from unittest.mock import Mock

import pytest
import yaml

from siada.config import conf_store, config_loader
from siada.config.config_loader import Config, LLMConfig, initialize_process_request_config, load_conf
from siada.provider.request_config import (
    configure_default_provider_request_config,
    default_credentials_scope,
    get_default_provider_request_config,
    normalize_extra_headers,
    reset_default_provider_request_config,
    resolve_default_extra_headers,
)


@pytest.fixture(autouse=True)
def _reset_process_request_config():
    reset_default_provider_request_config()
    yield
    reset_default_provider_request_config()


def _write_conf(path, extra_headers):
    path.write_text(
        yaml.safe_dump({
            "llm_config": {
                "provider": "default",
                "base_url": "https://gw.example.test:8443/v1",
                "api_key": "synthetic-key",
                "extra_headers": extra_headers,
            },
        }),
        encoding="utf-8",
    )


def _patch_load_conf_dependencies(monkeypatch):
    monkeypatch.setattr(config_loader.MCPConfigLoader, "load_config", lambda: None)
    monkeypatch.setattr(config_loader, "load_user_model_config", lambda: None)
    monkeypatch.setattr(config_loader, "_load_sub_agent_registry_config", lambda: None)
    monkeypatch.setattr(conf_store, "_warned_errors", set())


def test_normalize_extra_headers_stringifies_yaml_scalars_and_filters_invalid_values():
    headers = normalize_extra_headers({
        "X-Sticky-Key": 1,
        "X-Enabled": True,
        "X-Float": 1.5,
        "X-Text": "value",
        "X-Null": None,
        "X-Object": {"nested": "ignored"},
        "X-Newline": "bad\nvalue",
        "Bad Header": "value",
        "x-text": "later-wins",
    })

    assert headers == {
        "X-Sticky-Key": "1",
        "X-Enabled": "true",
        "X-Float": "1.5",
        "x-text": "later-wins",
    }


def test_normalize_extra_headers_ignores_non_mapping_values():
    assert normalize_extra_headers(None) == {}
    assert normalize_extra_headers(["X-Sticky-Key", "1"]) == {}


def test_configured_header_names_use_sdk_canonical_casing():
    headers = normalize_extra_headers({
        "authorization": "Bearer configured",
        "user-agent": "custom-agent",
        "x-api-key": "custom-key",
    })

    assert headers == {
        "Authorization": "Bearer configured",
        "User-Agent": "custom-agent",
        "X-Api-Key": "custom-key",
    }


def test_process_request_config_is_immutable():
    config = configure_default_provider_request_config(
        extra_headers={"X-Sticky-Key": 1},
        base_url="https://gw.example.test/v1",
    )

    assert config.extra_headers == {"X-Sticky-Key": "1"}
    with pytest.raises(FrozenInstanceError):
        config.base_url = "https://other.example.test/v1"
    with pytest.raises(TypeError):
        config.extra_headers["X-Sticky-Key"] = "2"
    assert get_default_provider_request_config() is config


def test_configure_warns_for_invalid_headers_without_logging_values(monkeypatch):
    from siada.provider import request_config

    warning = Mock()
    monkeypatch.setattr(request_config.logger, "warning", warning)
    config = configure_default_provider_request_config(extra_headers={
        "X-Sticky-Key": 1,
        "X-Enabled": True,
        "Bad Header": "secret-value-1",
        "X-Newline": "secret-value-2\nbad",
        "X-Nested": {"secret": "secret-value-3"},
    }, base_url="https://gw.example.test:8443/v1")

    assert config.extra_headers == {"X-Sticky-Key": "1", "X-Enabled": "true"}
    assert warning.call_count == 3
    messages = "\n".join(str(call.args) for call in warning.call_args_list)
    assert "Bad Header" in messages
    assert "X-Newline" in messages
    assert "X-Nested" in messages
    for secret in ("secret-value-1", "secret-value-2", "secret-value-3"):
        assert secret not in messages


def test_endpoint_matching_preserves_port_and_gateway_path():
    configure_default_provider_request_config(
        extra_headers={"X-Sticky-Key": "1"},
        base_url="https://gw.example.test:8443/prefix/v1",
    )

    assert resolve_default_extra_headers("https://gw.example.test:8443/prefix/v1/") == {"X-Sticky-Key": "1"}
    assert resolve_default_extra_headers("https://gw.example.test/prefix/v1") == {}
    assert resolve_default_extra_headers("https://gw.example.test:8443/other/v1") == {}
    assert resolve_default_extra_headers("http://gw.example.test:8443/prefix/v1") == {}


def test_headers_only_config_applies_to_normal_endpoint_but_not_request_scope():
    configure_default_provider_request_config(extra_headers={"X-Sticky-Key": "1"})

    assert resolve_default_extra_headers("https://api.example.test/v1") == {"X-Sticky-Key": "1"}
    with default_credentials_scope(base_url="https://other.example.test/v1", api_key="other-key"):
        assert resolve_default_extra_headers("https://other.example.test/v1") == {}
    assert resolve_default_extra_headers("https://api.example.test/v1") == {"X-Sticky-Key": "1"}


def test_initialize_process_request_config_uses_parsed_llm_config():
    config = Config(llm_config=LLMConfig(
        provider="default",
        base_url="https://gw.example.test:8443/v1",
        extra_headers={"X-Sticky-Key": 1, "X-Enabled": False},
    ))

    initialize_process_request_config(config)

    snapshot = get_default_provider_request_config()
    assert snapshot.base_url == "https://gw.example.test:8443/v1"
    assert snapshot.extra_headers == {"X-Sticky-Key": "1", "X-Enabled": "false"}
    assert resolve_default_extra_headers("https://gw.example.test:8443/v1") == {
        "X-Sticky-Key": "1",
        "X-Enabled": "false",
    }


def test_runtime_file_edit_does_not_change_startup_snapshot_until_new_init(tmp_path, monkeypatch):
    conf_path = tmp_path / "conf.yaml"
    _write_conf(conf_path, {"X-Sticky-Key": 1})
    monkeypatch.setattr(conf_store, "get_conf_path", lambda: conf_path)
    monkeypatch.setenv("BASE_URL", "https://previous.example.test/v1")
    monkeypatch.setenv("API_KEY", "previous-key")
    _patch_load_conf_dependencies(monkeypatch)

    initialize_process_request_config(load_conf())
    assert resolve_default_extra_headers("https://gw.example.test:8443/v1") == {"X-Sticky-Key": "1"}

    _write_conf(conf_path, {"X-Sticky-Key": 2})
    assert resolve_default_extra_headers("https://gw.example.test:8443/v1") == {"X-Sticky-Key": "1"}

    initialize_process_request_config(load_conf())
    assert resolve_default_extra_headers("https://gw.example.test:8443/v1") == {"X-Sticky-Key": "2"}


def test_configure_switch_gateway_drops_old_headers(tmp_path, monkeypatch):
    from siada.entrypoint.login import login_prompt

    conf_path = tmp_path / "conf.yaml"
    _write_conf(conf_path, {"X-Gateway-Token": "old-gateway-secret"})
    monkeypatch.setattr(conf_store, "get_conf_path", lambda: conf_path)
    configure_default_provider_request_config(
        extra_headers={"X-Gateway-Token": "old-gateway-secret"},
        base_url="https://gw.example.test:8443/v1",
    )

    login_prompt._save_provider_config(
        provider_id="aux", api_key="aux-key", base_url="https://aux.example.test/v1",
        model="gpt-4o",
    )

    data = conf_store.read_conf_dict(conf_path)
    assert "extra_headers" not in data["llm_config"]
    assert data["llm_config"]["base_url"] == "https://aux.example.test/v1"
    assert get_default_provider_request_config().extra_headers == {}
    assert resolve_default_extra_headers("https://aux.example.test/v1") == {}


def test_configure_same_gateway_keeps_configured_headers(tmp_path, monkeypatch):
    from siada.entrypoint.login import login_prompt

    conf_path = tmp_path / "conf.yaml"
    _write_conf(conf_path, {"X-Gateway-Token": "same-gateway"})
    monkeypatch.setattr(conf_store, "get_conf_path", lambda: conf_path)
    configure_default_provider_request_config(
        extra_headers={"X-Gateway-Token": "same-gateway"},
        base_url="https://gw.example.test:8443/v1",
    )

    login_prompt._save_provider_config(
        provider_id="rotated", api_key="rotated-key",
        base_url="https://gw.example.test:8443/v1", model="gpt-4o",
    )

    data = conf_store.read_conf_dict(conf_path)
    assert data["llm_config"]["extra_headers"] == {"X-Gateway-Token": "same-gateway"}
    assert get_default_provider_request_config().extra_headers == {"X-Gateway-Token": "same-gateway"}


def test_runtime_load_conf_does_not_overwrite_process_snapshot(tmp_path, monkeypatch):
    configure_default_provider_request_config(
        extra_headers={"X-Sticky-Key": "startup"},
        base_url="https://gw.example.test:8443/v1",
    )
    conf_path = tmp_path / "conf.yaml"
    _write_conf(conf_path, {"X-Sticky-Key": "later"})
    monkeypatch.setattr(conf_store, "get_conf_path", lambda: conf_path)
    monkeypatch.setenv("BASE_URL", "https://previous.example.test/v1")
    monkeypatch.setenv("API_KEY", "previous-key")
    _patch_load_conf_dependencies(monkeypatch)

    load_conf()

    assert get_default_provider_request_config().extra_headers == {"X-Sticky-Key": "startup"}
    assert resolve_default_extra_headers("https://gw.example.test:8443/v1") == {
        "X-Sticky-Key": "startup",
    }


def test_non_ascii_header_value_is_skipped(monkeypatch):
    from siada.provider import request_config

    warning = Mock()
    monkeypatch.setattr(request_config.logger, "warning", warning)
    config = configure_default_provider_request_config(extra_headers={
        "X-Sticky-Key": 1,
        "X-Note": "中文",
    })

    assert config.extra_headers == {"X-Sticky-Key": "1"}
    messages = "\n".join(str(call.args) for call in warning.call_args_list)
    assert "X-Note" in messages
    assert "中文" not in messages


def test_conf_non_utf8_failure_falls_back_to_defaults_and_empty_headers(tmp_path, monkeypatch):
    conf_path = tmp_path / "conf.yaml"
    conf_path.write_bytes(b"llm_config:\n  provider: default\n  extra_headers: {X-Note: \xff}\n")
    monkeypatch.setattr(conf_store, "get_conf_path", lambda: conf_path)
    monkeypatch.setenv("BASE_URL", "https://previous.example.test/v1")
    monkeypatch.setenv("API_KEY", "previous-key")
    _patch_load_conf_dependencies(monkeypatch)
    warning = Mock()
    monkeypatch.setattr(conf_store.logger, "warning", warning)

    config = load_conf()
    initialize_process_request_config(config)

    assert config.llm_config == LLMConfig()
    assert resolve_default_extra_headers("https://gw.example.test:8443/v1") == {}
    assert warning.called
    assert "UTF-8" in warning.call_args.args[0]


def test_conf_decode_failure_falls_back_to_defaults_and_empty_headers(tmp_path, monkeypatch):
    conf_path = tmp_path / "conf.yaml"
    conf_path.write_text("llm_config: [invalid-yaml", encoding="utf-8")
    monkeypatch.setattr(conf_store, "get_conf_path", lambda: conf_path)
    monkeypatch.setenv("BASE_URL", "https://previous.example.test/v1")
    monkeypatch.setenv("API_KEY", "previous-key")
    _patch_load_conf_dependencies(monkeypatch)
    warning = Mock()
    monkeypatch.setattr(conf_store.logger, "warning", warning)

    config = load_conf()
    initialize_process_request_config(config)

    assert config.llm_config == LLMConfig()
    assert resolve_default_extra_headers("https://gw.example.test:8443/v1") == {}
    assert warning.called
