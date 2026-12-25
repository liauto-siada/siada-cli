"""Local listener configuration is validated independently of other sections."""

from unittest.mock import patch

import pytest
import yaml

from siada.config.config_loader import ClientConfig, Config, load_conf


def test_defaults_and_round_trip():
    assert Config().client_config == ClientConfig(False, 4173)
    assert ClientConfig.from_dict({"enabled": True, "port": 0}).to_dict() == {
        "enabled": True, "port": 0, "enable_cloud": True,
    }


def test_public_build_disables_cloud_even_with_an_existing_true_setting(monkeypatch):
    monkeypatch.setattr("siada.config.config_loader._HAS_INTERNAL", False)
    assert ClientConfig.from_dict({"enabled": True, "enable_cloud": True}).to_dict() == {
        "enabled": True, "port": 4173, "enable_cloud": False,
    }


@pytest.mark.parametrize("existing", [False, True])
def test_generated_config_contains_client_defaults(tmp_path, existing):
    path = tmp_path / "conf.yaml"
    if existing:
        path.write_text("auto_update:\n  enabled: false\n", encoding="utf-8")
    with patch("siada.config.config_loader.MCPConfigLoader.load_config"), \
         patch("siada.config.config_loader.load_user_model_config"), \
         patch("siada.config.config_loader._load_sub_agent_registry_config"):
        config = load_conf(path)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["client"] == {"enabled": False, "port": 4173, "enable_cloud": True}
    assert config.client_config == ClientConfig(False, 4173)
    assert config.client_error is None
    if existing:
        assert data["auto_update"]["enabled"] is False


@pytest.mark.parametrize("data", [
    "enabled", [], {"enabled": "false"}, {"enabled": 1}, {"enabled": None},
    {"port": True}, {"port": "4173"}, {"port": -1}, {"port": 65536},
    {"port": 1.5}, {"host": "0.0.0.0"},
    {"enable_cloud": "false"}, {"enable_cloud": 0}, {"enable_cloud": None},
])
def test_invalid_listener_config_is_rejected(data):
    with pytest.raises(ValueError, match="client"):
        ClientConfig.from_dict(data)


@pytest.mark.parametrize("section, error, enable_cloud", [
    ({"enabled": True, "port": 0}, None, True),
    ({"enabled": True, "port": 0, "enable_cloud": False}, None, False),
    ({"enabled": True, "port": "bad"}, "client.port", True),
    ({"enabled": True, "port": 0, "enable_cloud": "false"}, "client.enable_cloud", True),
])
def test_load_conf_preserves_other_components_and_reports_web_error(tmp_path, section, error, enable_cloud):
    path = tmp_path / "conf.yaml"
    path.write_text(yaml.safe_dump({
        "client": section, "auto_update": {"enabled": False},
        "proactive": {"enabled": False},
    }))
    with patch("siada.config.config_loader.MCPConfigLoader.load_config"), \
         patch("siada.config.config_loader.load_user_model_config"), \
         patch("siada.config.config_loader._load_sub_agent_registry_config"):
        config = load_conf(path)
    assert config.auto_update_config.enabled is False
    assert config.proactive_config.enabled is False
    if error:
        assert error in config.client_error
        assert config.client_config.enabled is False
    else:
        assert config.client_error is None
        assert config.client_config == ClientConfig(True, 0, enable_cloud)