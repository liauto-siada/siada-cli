"""Optional edit diagnostics, isolated from normal file operations."""

from __future__ import annotations

import subprocess
import sys
from difflib import SequenceMatcher
from pathlib import Path

from grep_ast import filename_to_lang
from grep_ast.tsl import get_parser


def _diagnostics(path: Path, text: str) -> list[tuple[int, int, str]]:
    if path.suffix == ".py":
        result = subprocess.run(
            [
                sys.executable, "-I", "-m", "flake8", "--isolated", "--jobs=1",
                "--select=F821,F822,F831,E112,E113,E999,E902",
                "--format=%(row)d:%(col)d:%(code)s %(text)s", "-",
            ],
            input=text, capture_output=True, encoding="utf-8", timeout=30,
        )
        if result.returncode not in (0, 1):
            raise RuntimeError(result.stderr)
        if result.stdout:
            rows = (line.split(":", 2) for line in result.stdout.splitlines())
            return [(int(row), int(col), message) for row, col, message in rows]
        try:
            compile(text, str(path), "exec", dont_inherit=True)
        except SyntaxError as exc:
            # Keep the editor's end-of-span locations when the compiler provides them.
            row = exc.end_lineno or exc.lineno or 1
            col = exc.end_offset if exc.end_offset and exc.end_offset > 0 else exc.offset
            return [(row, col or 1, exc.msg)]
    language = filename_to_lang(str(path))
    if not language:
        return []
    tree = get_parser(language).parse(text.encode())
    stack = [tree.root_node]
    issues = []
    while stack:
        node = stack.pop()
        if node.is_error or node.is_missing:
            row, col = node.start_point
            issues.append((row + 1, col + 1, "Missing node" if node.is_missing else "Syntax error"))
        if node.has_error:
            stack.extend(reversed(node.children))
    return issues


def lint_changes(path: Path, before: str, after: str) -> str:
    """Suppress diagnostics already present on unchanged lines, including shifted lines."""
    current = _diagnostics(path, after)
    if current:
        previous = set(_diagnostics(path, before))
        matches = SequenceMatcher(None, before.splitlines(), after.splitlines()).get_matching_blocks()
        original = {b + i: a + i for a, b, size in matches for i in range(1, size + 1)}
        messages = [
            f"- Line {row}, Column {col}: {message}"
            for row, col, message in current
            if (original.get(row), col, message) not in previous
        ]
        if messages:
            return "Linting issues found in the changes:\n" + "\n".join(messages) + "\n"
    return "No linting issues found in the changes."
