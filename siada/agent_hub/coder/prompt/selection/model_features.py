"""Model-name predicates shared by prompts and tool registration."""

import re
from typing import Optional

from siada.models.model_base_config import get_gpt_model_version, is_glm_5_2_or_newer
from siada.services.skills.models import SkillUsageProfile


def _gpt_main_version(model_name: Optional[str]) -> int | None:
    version = get_gpt_model_version(model_name)
    return version[0] if version is not None else None


def is_gpt63_or_newer_model(model_name: str | None) -> bool:
    version = get_gpt_model_version(model_name)
    return version is not None and version >= (6, 3)


def uses_gpt63_template(model_name: str | None) -> bool:
    return is_gpt63_or_newer_model(model_name)


def is_gpt5_model(model_name: str) -> bool:
    return _gpt_main_version(model_name) == 5


def is_gpt5_or_newer_model(model_name: str | None) -> bool:
    version = _gpt_main_version(model_name)
    return version is not None and version >= 5


def is_astra_model(model_name: Optional[str]) -> bool:
    """Only a token-bounded Astra alias without a conflicting GPT major is GPT-6."""
    if not model_name:
        return False
    version = _gpt_main_version(model_name)
    if version not in (None, 6):
        return False
    tokens = re.split(r"[-_.\s/]+", str(model_name).lower())
    return "astra" in tokens


def is_gpt6_model(model_name: Optional[str]) -> bool:
    return _gpt_main_version(model_name) == 6 or is_astra_model(model_name)


def is_gpt6_or_newer_model(model_name: Optional[str]) -> bool:
    """Identify GPT-6+ generations and the unnumbered Astra alias."""
    version = _gpt_main_version(model_name)
    return (version is not None and version >= 6) or is_astra_model(model_name)


_GPT6_MINOR_REVISION_PATTERN = re.compile(r"gpt[-_]?6\.(\d+)")


def uses_gpt6_scannable_writing_style(model_name: Optional[str]) -> bool:
    """GPT-6 Sol and Luna use the first-read writing style.

    These models use instructions that minimize cognitive load,
    while Astra and later numbered Sol revisions (6.1+) keep the
    connected-prose template. This split keeps terminal answers
    stay scannable on the models users reported as hard to read.
    """
    if not is_gpt6_model(model_name):
        return False
    lowered = str(model_name).lower()
    tokens = set(re.split(r"[-_.\s/]+", lowered))
    if not tokens & {"sol", "luna"}:
        return False
    return _GPT6_MINOR_REVISION_PATTERN.search(lowered) is None


def uses_native_patch_file_tools(model_name: str | None) -> bool:
    """GPT-5+ and the Astra alias use native read/patch tools."""
    return is_gpt6_model(model_name) or is_gpt5_or_newer_model(model_name)


_KIMI_MAIN_VERSION_PATTERN = re.compile(
    r"(?:(?:^|[^a-z0-9])kimi[-_/]|(?:^|/))"
    r"k([0-9]+)(?:\.[0-9]+)*(?=$|[^a-z0-9.])"
)


def is_kimi_k3_or_newer_model(model_name: str | None) -> bool:
    """Recognize K3+ names, including bare and slash-qualified K aliases."""
    if not model_name or _gpt_main_version(model_name) is not None:
        return False
    match = _KIMI_MAIN_VERSION_PATTERN.search(str(model_name).lower())
    return match is not None and int(match.group(1)) >= 3


def is_glm_profile_model(model_name: Optional[str]) -> bool:
    return bool(model_name) and is_glm_5_2_or_newer(str(model_name))


def uses_glm_prompt_profile(model_name: Optional[str]) -> bool:
    return is_glm_profile_model(model_name)


def uses_glm_repeated_tool_reminder(model_name: Optional[str]) -> bool:
    return is_glm_profile_model(model_name)


def is_deepseek_profile_model(model_name: str | None) -> bool:
    if not model_name or _gpt_main_version(model_name) is not None:
        return False
    return re.search(r"(?:^|[^a-z0-9])deepseek(?=$|[^a-z0-9])", str(model_name).lower()) is not None


def uses_repeated_tool_reminder(model_name: Optional[str]) -> bool:
    """GLM-5.2+ and DeepSeek share the event-triggered tool-loop reminder."""
    return uses_glm_repeated_tool_reminder(model_name) or is_deepseek_profile_model(model_name)


_CLAUDE_FAMILY_VERSION_PATTERN = re.compile(
    r"(?:^|[^a-z0-9])claude[-_./](?:(\d{1,2})(?:[._-](\d{1,2}))?[-_./])?"
    r"(opus|fable|mythos|sonnet|haiku)"
    r"(?:[-_./](\d{1,2})(?:[._-](\d{1,2}))?)?(?=$|[^a-z0-9])",
    re.IGNORECASE,
)


def _claude_family_version(model_name: Optional[str]) -> tuple[str, tuple[int, int]] | None:
    """Parse Claude family and (major, minor) version without capturing date suffixes."""
    if not model_name:
        return None
    match = _CLAUDE_FAMILY_VERSION_PATTERN.search(str(model_name))
    if not match:
        return None
    leading_major, leading_minor, family, trailing_major, trailing_minor = match.groups()
    major = trailing_major or leading_major
    if major is None:
        return None
    minor = trailing_minor or leading_minor or "0"
    return family.lower(), (int(major), int(minor))


def is_claude_opus_5_5_or_newer_model(model_name: Optional[str]) -> bool:
    parsed = _claude_family_version(model_name)
    return parsed is not None and parsed[0] == "opus" and parsed[1] >= (5, 5)


def is_claude_fable_5_1_model(model_name: Optional[str]) -> bool:
    parsed = _claude_family_version(model_name)
    return parsed is not None and parsed[0] in {"fable", "mythos"} and parsed[1] == (5, 1)


def is_claude_fable_5_2_or_newer_model(model_name: Optional[str]) -> bool:
    parsed = _claude_family_version(model_name)
    return parsed is not None and parsed[0] in {"fable", "mythos"} and parsed[1] >= (5, 2)


def is_claude_5_prompt_model(model_name: str | None) -> bool:
    """Route Claude Opus 5.5+ and Fable/Mythos 5.1+ to the dedicated Claude prompt profile."""
    if not model_name or _gpt_main_version(model_name) is not None:
        return False
    return (
        is_claude_opus_5_5_or_newer_model(model_name)
        or is_claude_fable_5_1_model(model_name)
        or is_claude_fable_5_2_or_newer_model(model_name)
    )


def resolve_skill_usage_profile(model_name: Optional[str]) -> SkillUsageProfile:
    if is_gpt6_or_newer_model(model_name) or is_claude_5_prompt_model(model_name):
        return SkillUsageProfile.GPT6
    return SkillUsageProfile.STRICT
