"""Versioned GPT-6 selection and supported Codex instructions at the Siada boundary."""

from pathlib import Path

import pytest

from siada.agent_hub.coder.prompt import code_gen_prompt
from siada.agent_hub.coder.prompt.models.gpt6 import templates
from siada.agent_hub.coder.prompt.sections.capabilities import get_capabilities_section
from siada.agent_hub.coder.prompt.selection.profiles import PromptFamily, resolve_prompt_profile
from siada.services.skills import SkillMetadata, SkillScope, render_skills_section


@pytest.mark.parametrize("model_name, expected", [
    ("gpt-6.2-astra", "gpt-6.2-astra"),
    ("gpt-6.2-sol", "gpt-6.2-sol"),
    ("vendor/gpt-6.2-astra", "gpt-6.2-astra"),
    ("openai.gpt-6.2-sol-preview", "gpt-6.2-sol"),
    ("azure-gpt-6_2-astra", "gpt-6.2-astra"),
    ("GPT_6_2_SOL", "gpt-6.2-sol"),
    ("gpt-6.2/sol", "gpt-6.2-sol"),
    ("gpt-6.2-astra-2026-11-17", "gpt-6.2-astra"),
    ("gpt-6.20-astra", "gpt-6.3-astra"),
    ("gpt-6.12-sol", "gpt-6.3-astra"),
    ("gpt-6.2-astra2", "gpt-6-astra"),
    ("gpt-6.2-solar", "gpt-6-astra"),
    ("gpt-6.2-terra", "gpt-6-astra"),
    ("gpt-6.3-astra", "gpt-6.3-astra"),
    ("vendor/gpt-6.3-astra-preview", "gpt-6.3-astra"),
    ("openai/responses/gpt-6.3-astra-2026-12-11", "gpt-6.3-astra"),
    ("AZURE-GPT_6_3_ASTRA", "gpt-6.3-astra"),
    ("vendor/gpt-6.30-astra", "gpt-6.3-astra"),
    ("gpt-6.3-astra2", "gpt-6.3-astra"),
    ("gpt-6.3", "gpt-6.3-astra"),
    ("gpt-6.4", "gpt-6.3-astra"),
    ("AZURE/GPT_6_10_LUNA", "gpt-6.3-astra"),
    ("gpt-7", "gpt-6.3-astra"),
    ("vendor/gpt-10.1-nova", "gpt-6.3-astra"),
    ("vendor/xgpt-6.3-astra", "gpt-6-astra"),
    ("gpt-6.3-sol", "gpt-6.3-astra"),
    ("gpt-6.3x", "gpt-6-astra"),
    ("astra", "gpt-6-astra"),
    ("vendor/gpt-6.1-sol", "gpt-6.1-sol"),
])
def test_exact_revision_and_model_tokens(model_name, expected):
    assert templates.resolve_gpt6_template_name(model_name) == expected


@pytest.mark.parametrize("model_name", ["xgpt-6.2-sol", "xgpt-7-nova", "glm-6.1", "claude-sonnet-7"])
def test_non_gpt_names_do_not_select_gpt_templates(model_name):
    assert resolve_prompt_profile(model_name).family is not PromptFamily.GPT6


def test_gpt62_models_share_new_instructions_without_changing_older_profiles():
    astra = templates.get_gpt6_template("gpt-6.2-astra")
    assert astra == templates.get_gpt6_template("gpt-6.2-sol")
    assert astra != templates.get_gpt6_template("gpt-6-astra")
    assert astra != templates.get_gpt6_template("gpt-6.1-sol")
    assert "Do not invent jargon, new terms, or metaphors." in astra
    assert "Disclosure in progress updates alone is not enough." in astra
    assert "take end-to-end ownership of the task" in astra
    assert "Do not invent requirements, rules or policies" in astra
    assert "Handle the full range of supported inputs, including data created before the change." in astra
    assert "Skip new tests unless requested, required by the repo" in astra
    assert "When the user corrects or questions your approach" in astra
    headings = [
        "# Personality", "# Rules for getting work done", "# When to ask the user for permission",
        "# Autonomy and persistence", "# Frontend Design Guidance", "# Coding Style",
        "# Working with the user", "# Other instructions", "# Using skills",
    ]
    lines = astra.splitlines()
    assert all(lines.count(heading) == 1 for heading in headings)
    assert [lines.index(heading) for heading in headings] == sorted(lines.index(heading) for heading in headings)


def test_gpt63_selects_upstream_task_and_judgment_rules_in_order():
    prompt = templates.get_gpt6_template("gpt-6.3-astra")
    assert [line for line in prompt.splitlines() if line.startswith("#")] == [
        "# Personality", "## Writing style", "## Intermediate progress updates", "## Final answer",
        "## Writing for others", "# Rules for getting work done", "# Completing the user's task",
        "# Autonomy and persistence", "# When to ask for permission", "# Working with the user",
        "### Visualizations", "# Using skills", "## When to use a skill", "## How to use skills",
    ]
    for rule in (
        "Do not infer dissatisfaction or propose changes simply because the user asked a question.",
        "If you were wrong, acknowledge the specific mistake and correct it.",
        "what they need from you now", "if the user simply replied “keep going.”",
        "If an attempt fails, diagnose the failure, try a permitted recovery, and finish independent work.",
        "unless explicit authorization is already provided",
    ):
        assert rule in prompt


@pytest.mark.parametrize("model_name", ["gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.3-astra", "gpt-7"])
@pytest.mark.parametrize("interactive_mode", [True, False])
@pytest.mark.parametrize("subagent_enabled", [True, False])
def test_normal_entrypoint_preserves_runtime_and_catalog_contracts(
    monkeypatch, tmp_path, model_name, interactive_mode, subagent_enabled,
):
    skill = SkillMetadata("sample", "Synthetic skill", Path("/synthetic/skills/sample/SKILL.md"), SkillScope.REPO)
    monkeypatch.setattr(code_gen_prompt, "get_username", lambda: "synthetic-user")
    monkeypatch.setattr(code_gen_prompt, "_skills_context_window", lambda _model: None)
    monkeypatch.setattr(code_gen_prompt, "get_agents_section", lambda _cwd: "# AGENT TYPES\n- reviewer")
    monkeypatch.setattr(
        code_gen_prompt, "get_skills_section",
        lambda *_args, **kwargs: render_skills_section([skill], usage_profile=kwargs["usage_profile"]),
    )
    prompt = code_gen_prompt.get_system_prompt(
        str(tmp_path), model_name=model_name, interactive_mode=interactive_mode,
        subagent_enabled=subagent_enabled, preferred_language="zh-CN", user_memory="Synthetic memory.",
    )
    capabilities = get_capabilities_section(model_name, subagent_enabled=subagent_enabled).strip()
    assert prompt.startswith(templates.get_gpt6_template(model_name) + "\n\n" + capabilities)
    assert "Use `read_file` to inspect files and `apply_patch` for text-file changes." in prompt
    assert "**NEVER** revert existing changes you did not make" in prompt
    assert "Follow explicit user and repository verification requirements." in prompt
    assert "Never claim that an unrun check passed." in prompt
    assert "# PREFERRED LANGUAGE" in prompt
    assert "# Combined Memory\n\nSynthetic memory." in prompt
    assert prompt.splitlines().count("## How to use skills") == 1
    assert "### Available skills" in prompt
    assert "/synthetic/skills/sample/SKILL.md" in prompt
    assert ("# AGENT TYPES" in prompt) is subagent_enabled
    assert ("run_subtask" in prompt) is subagent_enabled
    assert ("# Delegation" in prompt) is subagent_enabled
    assert ("This session is non-interactive" in prompt) is not interactive_mode
    if not interactive_mode:
        assert "do not infer approval from elapsed time" in prompt
    if model_name in ("gpt-6.3-astra", "gpt-7"):
        assert "# Completing the user's task" in prompt
    else:
        assert "ImageGen" not in prompt
    for unavailable in (
        "Codex", "`commentary`", "`final`", "functions.exec", "Promise.allSettled",
        "request_user_input_async", "send_message_to_user_async", "auto-review",
        "$CODEX_HOME", "skills.list", "skills.read", "skill://", "# Plugins and Apps", "codex_apps",
    ):
        assert unavailable not in prompt