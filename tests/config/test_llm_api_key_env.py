"""Regression tests for environment-backed main model API keys."""

from unittest.mock import Mock

import pytest
import yaml

from siada.config import conf_store, config_loader
from siada.provider.request_config import get_default_credentials


ENV_NAME = "SIADA_TEST_MODEL_KEY"
ENV_REFERENCE = "${SIADA_TEST_MODEL_KEY}"
BASE_URL = "https://models.example.test/v1"


@pytest.fixture
def conf(tmp_path, monkeypatch):
    path = tmp_path / "conf.yaml"
    monkeypatch.setattr(conf_store, "get_conf_path", lambda: path)
    monkeypatch.setattr(conf_store, "_warned_errors", set())
    monkeypatch.setattr(config_loader.MCPConfigLoader, "load_config", lambda: None)
    monkeypatch.setattr(config_loader, "load_user_model_config", lambda: None)
    monkeypatch.setattr(config_loader, "_load_sub_agent_registry_config", lambda: None)
    for name in ("API_KEY", "BASE_URL", ENV_NAME):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    return path


def _write_conf(path, api_key):
    path.write_text(yaml.safe_dump({
        "llm_config": {
            "provider": "default",
            "model": ENV_REFERENCE,
            "base_url": BASE_URL,
            "api_key": api_key,
        },
        "proactive": {"llm_config": {"api_key": ENV_REFERENCE}},
    }), encoding="utf-8")


@pytest.mark.parametrize(("configured", "expected"), [
    (ENV_REFERENCE, "synthetic-key"),
    ("$SIADA_TEST_MODEL_KEY", "synthetic-key"),
    ("literal-key", "literal-key"),
    ("prefix-${SIADA_TEST_MODEL_KEY}", "prefix-${SIADA_TEST_MODEL_KEY}"),
])
def test_main_model_credentials_resolve_only_whole_key_references(conf, monkeypatch, configured, expected):
    _write_conf(conf, configured)
    monkeypatch.setenv(ENV_NAME, "synthetic-key")
    monkeypatch.setenv("API_KEY", "previous-key")

    loaded = config_loader.load_conf(conf)

    assert loaded.llm_config.api_key == expected
    assert loaded.llm_config.model == ENV_REFERENCE
    assert loaded.proactive_config.llm_config.api_key == ENV_REFERENCE
    assert get_default_credentials() == (BASE_URL, expected)


@pytest.mark.parametrize("env_value", [None, "", "  "])
def test_missing_key_reference_is_not_exported(conf, monkeypatch, env_value):
    _write_conf(conf, ENV_REFERENCE)
    if env_value is not None:
        monkeypatch.setenv(ENV_NAME, env_value)
    warning = Mock()
    monkeypatch.setattr(conf_store.logger, "warning", warning)

    assert config_loader.load_conf(conf).llm_config.api_key is None
    assert get_default_credentials() == (None, None)
    assert config_loader.load_conf(conf).llm_config.api_key is None
    warning.assert_called_once()
    assert ENV_NAME in warning.call_args.args[0]


def test_config_update_keeps_the_reference_on_disk(conf, monkeypatch):
    conf.write_text(
        f'llm_config:\n  base_url: {BASE_URL}\n  api_key: old\n  api_key: "{ENV_REFERENCE}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv(ENV_NAME, "synthetic-key")

    assert config_loader.load_conf(conf).llm_config.api_key == "synthetic-key"
    assert conf_store.save_conf_fields({"llm_config.model": "new-model"}, conf)
    assert conf_store.read_conf_dict(conf)["llm_config"]["api_key"] == ENV_REFERENCE
    assert "synthetic-key" not in conf.read_text(encoding="utf-8")
    monkeypatch.setenv(ENV_NAME, "rotated-synthetic-key")
    assert config_loader.load_conf(conf).llm_config.api_key == "rotated-synthetic-key"