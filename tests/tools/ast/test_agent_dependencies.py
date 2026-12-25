"""Run with an isolated wheel install using `python -I tests/tools/ast/test_agent_dependencies.py`."""

import tomllib
from importlib import import_module
from pathlib import Path


def test_coding_agent_dependencies_in_package_manifest():
    # The Poetry lock is not used when pip or uv resolves the published wheel.
    manifest = Path(__file__).resolve().parents[3] / "pyproject.toml"
    dependencies = tomllib.loads(manifest.read_text(encoding="utf-8"))["tool"]["poetry"]["dependencies"]
    assert dependencies["grep-ast"] == ">=0.9.0,<0.10.0"
    assert dependencies["tree-sitter"] == ">=0.24.0,<0.25.0"
    assert dependencies["tree-sitter-language-pack"] == "0.7.3"
    assert isinstance(dependencies["filelock"], str)


def test_coding_agent_ast_imports_and_query():
    import_module("siada.agent_hub.coder.code_gen_agent")
    import_module("siada.agent_hub.coder.sub_task_agent")
    import_module("siada.tools.coder.editor_lint")
    from siada.tools.ast.ast_tool import get_tags_raw

    source = Path(__file__).resolve()
    definitions = {tag.name for tag in get_tags_raw(str(source), source.name) if tag.kind == "def"}
    assert "test_coding_agent_ast_imports_and_query" in definitions


if __name__ == "__main__":
    test_coding_agent_ast_imports_and_query()
