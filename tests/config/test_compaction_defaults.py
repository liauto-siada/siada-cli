"""Compaction defaults remain automatic and are not exposed as user settings."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from siada.agent_hub.context_filter.compaction_strategy import get_compaction_strategy
from siada.agent_hub.coder.prompt.compact_prompt import resolve_compaction_prompt
from siada.config import config_loader
from siada.entrypoint.interaction.running_config import build_running_config_from_conf
from siada.foundation.code_agent_context import CodeAgentContext
from siada.models.model_base_config import is_gpt_model
from siada.session.session_models import RunningSession


@pytest.fixture
def conf_loader(tmp_path, monkeypatch):
    path = tmp_path / "conf.yaml"
    monkeypatch.setattr(config_loader.MCPConfigLoader, "load_config", lambda: None)
    monkeypatch.setattr(config_loader, "load_user_model_config", lambda: None)
    monkeypatch.setattr(config_loader, "_load_sub_agent_registry_config", lambda: None)
    warning = Mock()
    monkeypatch.setattr(config_loader.logger, "warning", warning)
    return path, warning


@pytest.mark.parametrize("value", [None, "generic", "gpt", "invalid", False, [], {}, 4096])
def test_load_conf_ignores_removed_settings(conf_loader, value):
    path, warning = conf_loader
    path.write_text(yaml.safe_dump({
        "compaction_prompt": value, "compaction_recent_tokens": value,
    }), encoding="utf-8")
    conf = config_loader.load_conf(path)
    assert not hasattr(conf, "compaction_prompt")
    assert not hasattr(conf, "compaction_recent_tokens")
    warning.assert_not_called()


@pytest.mark.parametrize("strategy", [None, "header_summary", "turn_prune_summary"])
@pytest.mark.parametrize(("model", "expected"), [("gpt-4o", "gpt"), ("synthetic-model", "generic")])
def test_running_session_uses_automatic_compaction_defaults(conf_loader, tmp_path, model, expected, strategy):
    path, _ = conf_loader
    path.write_text(yaml.safe_dump({
        "compaction_prompt": "generic" if expected == "gpt" else "gpt",
        "compaction_recent_tokens": 1, "compaction_strategy": strategy,
    }), encoding="utf-8")
    conf = config_loader.load_conf(path)
    running = build_running_config_from_conf(
        conf, llm_config=SimpleNamespace(model_name=model),
        io=Mock(), workspace=str(tmp_path), agent_name="synthetic-agent",
    )
    context = CodeAgentContext(session=RunningSession(running, session_id="synthetic-config"))
    selected = get_compaction_strategy(context)
    assert not hasattr(running, "compaction_prompt")
    assert not hasattr(running, "compaction_recent_tokens")
    assert not hasattr(context, "compaction_prompt_name")
    assert not hasattr(context, "compaction_recent_tokens")
    assert selected.compaction_prompt == expected
    assert selected.recent_tokens is None
    assert ("CONTEXT CHECKPOINT COMPACTION" in selected._get_compaction_user_prompt()) is (expected == "gpt")


def test_older_configuration_objects_keep_the_generic_default(tmp_path):
    running = build_running_config_from_conf(
        None, llm_config=SimpleNamespace(model_name="synthetic-model"),
        io=Mock(), workspace=str(tmp_path), agent_name="synthetic-agent",
    )
    assert not hasattr(running, "compaction_prompt")
    context = SimpleNamespace(
        compaction_strategy_name=None, compaction_prompt_name=None, im_mode=False,
        model_run_config=SimpleNamespace(model_name="synthetic-model"),
    )
    assert get_compaction_strategy(context).compaction_prompt == "generic"


@pytest.mark.parametrize(("window", "target"), [(100_000, 15_000), (1_000_000, 16_384)])
def test_recent_history_budget_is_automatic(window, target):
    from siada.agent_hub.context_filter.recent_history import retention_budget

    assert retention_budget(window).target == target


@pytest.mark.parametrize(("model_name", "expected"), [
    ("gpt-4o", "gpt"),
    ("gpt-3.5-turbo", "gpt"),
    ("openai/gpt-5.6-luna", "gpt"),
    ("azure-gpt-6_1-sol", "gpt"),
    ("openrouter/openai/gpt-4o", "gpt"),
    ("codex-mini-latest", "gpt"),
    ("astra", "gpt"),
    ("claude-sonnet-5", "generic"),
    ("kivy-kimi-k3", "generic"),
    ("o3-mini", "generic"),
    ("kivy-qwen-3.8-max", "generic"),
])
@pytest.mark.parametrize("strategy_name", [None, "header_summary", "turn_prune_summary"])
def test_unset_prompt_selects_the_active_model_family(model_name, expected, strategy_name):
    assert resolve_compaction_prompt(None, model_name) == expected
    assert is_gpt_model(model_name) is (expected == "gpt")
    context = SimpleNamespace(
        compaction_strategy_name=strategy_name, compaction_prompt_name=None,
        model_run_config=SimpleNamespace(model_name=model_name), im_mode=False,
    )
    assert get_compaction_strategy(context).compaction_prompt == expected


@pytest.mark.parametrize(("model_name", "configured", "expected"), [
    ("gpt-4o", "generic", "generic"),
    ("claude-sonnet-5", "gpt", "gpt"),
])
def test_internal_prompt_override_is_supported(model_name, configured, expected):
    assert resolve_compaction_prompt(configured, model_name) == expected


@pytest.mark.parametrize(("model_name", "expected"), [("gpt-4o", "gpt"), ("claude-sonnet-5", "generic")])
def test_stale_context_settings_do_not_override_automatic_defaults(model_name, expected):
    context = SimpleNamespace(
        compaction_strategy_name=None, compaction_prompt_name="generic" if expected == "gpt" else "gpt",
        compaction_recent_tokens=1,
        model_run_config=SimpleNamespace(model_name=model_name), im_mode=False,
    )
    selected = get_compaction_strategy(context)
    assert selected.compaction_prompt == expected
    assert selected.recent_tokens is None


@pytest.mark.asyncio
async def test_summary_model_override_does_not_change_active_model_prompt(monkeypatch):
    from unittest.mock import AsyncMock
    from agents import ModelResponse
    from agents.usage import Usage
    from openai.types.responses import ResponseOutputMessage, ResponseOutputText

    from siada.agent_hub.context_filter import compaction_strategy as shared
    from siada.agent_hub.context_filter.header_summary_compaction_strategy import SummarizeWithHeaderCompaction
    from siada.provider.token_counting import TokenCountingInfo

    monkeypatch.setenv("SIADA_COMPACT_MODEL", "synthetic-summary-model")
    monkeypatch.setattr(shared, "calculate_tokens", lambda *args, **kwargs: 100)
    monkeypatch.setattr(
        shared, "token_counting_info_from_config",
        lambda config, **kwargs: TokenCountingInfo(kwargs.get("model_name", config.model_name), "chat"),
    )
    completion = AsyncMock(return_value=ModelResponse(
        output=[ResponseOutputMessage(
            id="synthetic-summary", type="message", role="assistant", status="completed",
            content=[ResponseOutputText(
                type="output_text", text="<context>Continue the task.</context>", annotations=[],
            )],
        )],
        usage=Usage(), response_id="synthetic-completion",
    ))
    monkeypatch.setattr(shared, "one_shot_completion", completion)
    strategy = SummarizeWithHeaderCompaction()
    await strategy.call_llm_to_compact(
        SimpleNamespace(model_name="gpt-4o", provider="synthetic"),
        [{"role": "user", "content": "synthetic task"}],
    )
    completion.assert_awaited_once()
    request = completion.await_args
    assert request.kwargs["model"] == "synthetic-summary-model"
    assert "CONTEXT CHECKPOINT COMPACTION" in request.args[0][-1]["content"]


@pytest.fixture
def config_manager(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[2] / "siada/resources/skills/siada-help/scripts/config_manager.py"
    spec = importlib.util.spec_from_file_location("checkpoint_config_manager", path)
    manager = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(manager)
    monkeypatch.setattr(manager, "CONFIG_PATH", tmp_path / "conf.yaml")
    monkeypatch.setattr(manager, "BACKUP_PATH", tmp_path / "conf.yaml.bak")
    return manager


@pytest.mark.parametrize(("key", "value"), [
    ("compaction_prompt", "gpt"), ("compaction_recent_tokens", "4096"),
])
def test_config_manager_rejects_removed_settings_before_writing(config_manager, key, value, capsys):
    assert key not in config_manager.VALID_KEYS
    with pytest.raises(SystemExit) as error:
        config_manager.cmd_set(SimpleNamespace(key=key, value=value))
    assert error.value.code == 1
    assert not config_manager.CONFIG_PATH.exists()
    assert not config_manager.BACKUP_PATH.exists()
    assert "Unknown config key" in capsys.readouterr().err


def test_user_configuration_docs_do_not_advertise_internal_settings():
    skill_root = Path(__file__).resolve().parents[2] / "siada/resources/skills/siada-help"
    skill_index = (skill_root / "SKILL.md").read_text(encoding="utf-8")
    config_reference = (skill_root / "references/configuration.md").read_text(encoding="utf-8")

    root = Path(__file__).resolve().parents[2]
    contents = [skill_index, config_reference, config_loader._DEFAULT_CONFIG_TEMPLATE]
    contents.extend((root / path).read_text(encoding="utf-8") for path in (
        "docs/compaction_configuration.md", "docs/zh-CN/compaction_configuration_zh.md",
    ))
    for content in contents:
        assert "compaction_prompt" not in content
        assert "compaction_recent_tokens" not in content
