"""Tests for the dedicated Claude 5.x (Opus 5.5+, Fable/Mythos 5.1+) prompt profile."""

import pytest

from siada.agent_hub.coder.prompt import code_gen_prompt
from siada.agent_hub.coder.prompt.sections.rules.dispatch import get_rules_section
from siada.agent_hub.coder.prompt.selection.model_features import (
    is_claude_5_prompt_model,
    is_claude_fable_5_1_model,
    is_claude_fable_5_2_or_newer_model,
    is_claude_opus_5_5_or_newer_model,
    resolve_skill_usage_profile,
)
from siada.agent_hub.coder.prompt.selection.profiles import PromptFamily, resolve_prompt_profile
from siada.services.skills.models import SkillUsageProfile


@pytest.mark.parametrize(
    "model_name",
    (
        "claude-opus-5-5",
        "claude-opus-5.5",
        "anthropic.claude-opus-5-5",
        "claude-opus-5-5-20260922",
        "claude-opus-6",
        "claude-fable-5-1",
        "claude-fable-5.1",
        "claude-fable-5-2",
        "oceanbase-claude-fable-5-2",
        "global.anthropic.claude-fable-5-2",
        "claude-mythos-5-1",
        "claude-mythos-5-2",
        "claude_fable_5_2",
        "claude-5-5-opus",
    ),
)
def test_target_claude_models_resolve_to_claude_profile(model_name):
    assert is_claude_5_prompt_model(model_name)
    profile = resolve_prompt_profile(model_name)
    assert profile.family is PromptFamily.CLAUDE
    assert profile.skill_usage_profile is SkillUsageProfile.GPT6
    assert profile.native_patch_file_tools is False
    assert resolve_skill_usage_profile(model_name) is SkillUsageProfile.GPT6


@pytest.mark.parametrize(
    "model_name, expected_family",
    (
        (None, PromptFamily.DEFAULT),
        ("", PromptFamily.DEFAULT),
        ("claude-opus-4-8", PromptFamily.DEFAULT),
        ("claude-opus-5", PromptFamily.DEFAULT),
        ("claude-opus-5-20260501", PromptFamily.DEFAULT),
        ("claude-fable-5", PromptFamily.DEFAULT),
        ("claude-fable-5-20260501", PromptFamily.DEFAULT),
        ("claude-mythos-5", PromptFamily.DEFAULT),
        ("claude-sonnet-5", PromptFamily.DEFAULT),
        ("claude-sonnet-5-5", PromptFamily.DEFAULT),
        ("claude-haiku-5-5", PromptFamily.DEFAULT),
        ("gemini-2.5-pro", PromptFamily.DEFAULT),
        ("gpt-5.4", PromptFamily.GPT5),
        ("gpt-6-astra", PromptFamily.GPT6),
        ("glm-5.3", PromptFamily.GLM),
        ("kimi-k3.5", PromptFamily.KIMI_K3),
        ("deepseek-v4", PromptFamily.DEEPSEEK),
    ),
)
def test_non_target_models_do_not_route_to_claude_profile(model_name, expected_family):
    assert not is_claude_5_prompt_model(model_name)
    profile = resolve_prompt_profile(model_name)
    assert profile.family is expected_family


def test_claude_subversion_predicates():
    assert is_claude_opus_5_5_or_newer_model("claude-opus-5-5")
    assert not is_claude_fable_5_1_model("claude-opus-5-5")
    assert not is_claude_fable_5_2_or_newer_model("claude-opus-5-5")

    assert is_claude_fable_5_1_model("claude-fable-5-1")
    assert is_claude_fable_5_1_model("claude-mythos-5-1")
    assert not is_claude_fable_5_2_or_newer_model("claude-fable-5-1")

    assert is_claude_fable_5_2_or_newer_model("oceanbase-claude-fable-5-2")
    assert is_claude_fable_5_2_or_newer_model("claude-mythos-5-2")
    assert not is_claude_fable_5_1_model("claude-fable-5-2")


@pytest.mark.parametrize(
    "model_name",
    ("claude-opus-5-5", "claude-fable-5-1", "claude-fable-5-2"),
)
def test_claude_prompt_removes_dated_cruft_and_keeps_core_guardrails(monkeypatch, model_name):
    monkeypatch.setattr(code_gen_prompt, "get_username", lambda: "tester")
    monkeypatch.setattr(code_gen_prompt, "get_skills_section", lambda *args, **kwargs: None)
    monkeypatch.setattr(code_gen_prompt, "get_agents_section", lambda _cwd: None)

    prompt = code_gen_prompt.get_system_prompt(
        cwd="/workspace/project",
        interactive_mode=True,
        preferred_language="zh-CN",
        model_name=model_name,
    )

    # Dated patterns removed
    assert "fewer than 4 lines" not in prompt
    assert "answer in 1-3 sentences" not in prompt
    assert "Work through these goals sequentially" not in prompt
    assert "Proactively reach for" not in prompt
    assert "NEVER create files" not in prompt
    assert "must provide a clear explanation of what the command does" not in prompt

    # Shared Claude 5.x improvements present
    assert "Batch independent tool calls" in prompt
    assert "## Communication" in prompt
    assert "Lead with the outcome" in prompt
    assert "report your assessment and stop; do not modify files until asked" in prompt
    assert "verify each claim against tool output from this session" in prompt

    # Load-bearing guardrails preserved
    assert "## Git Safety" in prompt
    assert "## Harness & System Reminders" in prompt
    assert "## Completion Discipline" in prompt
    assert "OWASP top 10" in prompt
    assert "# SYSTEM INFORMATION" in prompt


def test_claude_model_specific_deltas(monkeypatch):
    monkeypatch.setattr(code_gen_prompt, "get_username", lambda: None)
    monkeypatch.setattr(code_gen_prompt, "get_skills_section", lambda *args, **kwargs: None)
    monkeypatch.setattr(code_gen_prompt, "get_agents_section", lambda _cwd: None)

    opus_prompt = code_gen_prompt.get_system_prompt(cwd="/repo", model_name="claude-opus-5-5")
    fable_51_prompt = code_gen_prompt.get_system_prompt(cwd="/repo", model_name="claude-fable-5-1")
    fable_52_prompt = code_gen_prompt.get_system_prompt(cwd="/repo", model_name="oceanbase-claude-fable-5-2")

    # Opus 5.5 stays lean
    assert "Prefer targeted edits over rewriting an entire file" not in opus_prompt
    assert "## Finishing Work" not in opus_prompt

    # Fable 5.1 gets targeted-edit & temp-script guidance only
    assert "Prefer targeted edits over rewriting an entire file" in fable_51_prompt
    assert "Keep temporary verification scripts out of the repository" in fable_51_prompt
    assert "## Finishing Work" not in fable_51_prompt

    # Fable 5.2 gets anti-early-stopping section only
    assert "## Finishing Work" in fable_52_prompt
    assert "Prefer targeted edits over rewriting an entire file" not in fable_52_prompt


def test_claude_runtime_switches_and_template_safety(monkeypatch):
    monkeypatch.setattr(code_gen_prompt, "get_username", lambda: "user-${cwd}")
    monkeypatch.setattr(code_gen_prompt, "get_skills_section", lambda *args, **kwargs: None)
    monkeypatch.setattr(code_gen_prompt, "get_agents_section", lambda _cwd: "# AGENT TYPES\n- reviewer")

    prompt = code_gen_prompt.get_system_prompt(
        cwd="/workspace/${rules}",
        interactive_mode=False,
        subagent_enabled=False,
        model_name="claude-fable-5-2",
    )

    assert "Prohibit operations requiring user interaction and participation." in prompt
    assert "Delegate self-contained" not in prompt
    assert "# AGENT TYPES" not in prompt
    assert "The current user is user-${cwd}." in prompt
    assert "Current Working Directory: /workspace/${rules}" in prompt

    rules = get_rules_section("/repo", "Darwin", "/home/test", True, model_name="claude-fable-5-2")
    assert "## Finishing Work" in rules
    assert "## Communication" in rules
