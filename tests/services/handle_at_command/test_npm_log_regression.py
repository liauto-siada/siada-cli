"""npm diagnostics must not be interpreted as file references."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from siada.agent_hub.coder.code_gen_agent import CodeGenAgent
from siada.services.handle_at_command.parser import AtCommandParser
from siada.services.handle_at_command.resolver import PathResolver


WARNINGS = [
    "npm WARN deprecated @types/diff@8.0.0: This is a stub types definition.",
    "npm WARN deprecated inflight@1.0.6: This module is not supported.",
    "npm WARN deprecated @humanwhocodes/config-array@0.13.0: Use @eslint/config-array instead",
    "npm WARN deprecated rimraf@3.0.2: This version is no longer supported.",
    "npm WARN deprecated glob@7.2.3: Contact support@example.test for help.",
    "npm WARN deprecated @humanwhocodes/object-schema@2.0.0: Use @eslint/object-schema instead",
    "npm WARN deprecated eslint@8.57.1: This version is no longer supported.",
]


@pytest.mark.parametrize("separator", ["\n", " " * 200])
def test_npm_diagnostics_are_preserved_as_plain_text(separator):
    query = "Review these diagnostics:\n" + separator.join(WARNINGS)
    parts = AtCommandParser().parse_all_at_commands_exclude_invalids(query)

    assert [(part.type, part.content) for part in parts] == [("text", query)]


def test_real_file_references_remain_available_in_and_outside_npm_logs():
    query = (
        "Compare @eslint/config-array and @src/main.py please.\n"
        "npm WARN deprecated package@1.2.3: See @docs/migration.md for details.\n"
        "npm WARN deprecated @old/package@1.2.3: Use @new/package instead"
    )
    parts = AtCommandParser().parse_all_at_commands_exclude_invalids(query)

    assert [part.content for part in parts if part.type == "atPath"] == [
        "@eslint/config-array", "@src/main.py", "@docs/migration.md",
    ]
    assert "".join(part.content for part in parts) == query


def test_warning_does_not_hide_a_later_user_instruction():
    query = "npm WARN deprecated package@1.2.3: details. Please use @src/main.py instead"
    parts = AtCommandParser().parse_all_at_commands_exclude_invalids(query)

    assert [part.content for part in parts if part.type == "atPath"] == ["@src/main.py"]


@pytest.mark.parametrize("reference", ["file.py", "config.json", "README.md"])
def test_chinese_text_adjacent_to_reference_is_not_an_email(reference):
    query = f"请解释@{reference}"
    parts = AtCommandParser().parse_all_at_commands_exclude_invalids(query)

    assert [part.content for part in parts if part.type == "atPath"] == [f"@{reference}"]


@pytest.mark.parametrize("query", [
    "Contact support@example.test",
    "邮箱support@example.test",
    "联系：support@example.test",
])
def test_ascii_email_addresses_remain_plain_text(query):
    parts = AtCommandParser().parse_all_at_commands_exclude_invalids(query)

    assert [(part.type, part.content) for part in parts] == [("text", query)]


@pytest.mark.asyncio
async def test_agent_expands_chinese_adjacent_reference(tmp_path):
    (tmp_path / "file.py").write_text("print('synthetic')\n", encoding="utf-8")
    query = "<user_input>请解释@file.py</user_input>"
    context = SimpleNamespace(root_dir=str(tmp_path), interactive_mode=False, session=None)

    result = await object.__new__(CodeGenAgent).process_at_commands(query, context)

    assert "--- Content from referenced files ---" in result
    assert "file.py" in result


@pytest.mark.asyncio
@pytest.mark.parametrize("separator", ["\n", " " * 200])
async def test_agent_forwards_npm_log_without_resolving_files(tmp_path, monkeypatch, separator):
    query = "<user_input>" + separator.join(WARNINGS) + "</user_input>"
    resolve = AsyncMock()
    monkeypatch.setattr(PathResolver, "resolve_path", resolve)
    agent = object.__new__(CodeGenAgent)
    context = SimpleNamespace(root_dir=str(tmp_path), interactive_mode=False, session=None)

    result = await agent.process_at_commands(query, context)

    assert result == query
    resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_expands_real_file_alongside_unmodified_npm_log(tmp_path):
    source = tmp_path / "src" / "main.py"
    source.parent.mkdir()
    source.write_text("print('synthetic')\n", encoding="utf-8")
    log = "\n".join(WARNINGS)
    query = f"<user_input>{log}\nPlease inspect @src/main.py</user_input>"
    agent = object.__new__(CodeGenAgent)
    context = SimpleNamespace(root_dir=str(tmp_path), interactive_mode=False, session=None)

    result = await agent.process_at_commands(query, context)

    assert log in result
    assert "--- Content from referenced files ---" in result
    assert "main.py" in result
