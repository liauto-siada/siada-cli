"""Observable editor behavior recorded before replacing the backend at 4495308e."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from siada.foundation.siadaignore_controller import SiadaIgnoreController
from siada.tools.coder.file_operator import _edit_file, _execute_file_editor
from siada.tools.coder.siada_editor import FileValidationError, SiadaEditor, ToolError


def test_edit_sequence_and_history_scope(tmp_path: Path):
    path = tmp_path / "sample.txt"
    editor = SiadaEditor()
    created = editor(command="create", path=str(path), file_text="a\r\nb\r\n")
    assert created.to_dict() == {
        "output": f"File created successfully at: {path}",
        "error": None,
        "path": str(path),
        "prev_exist": False,
        "old_content": None,
        "new_content": "a\r\nb\r\n",
    }
    replaced = editor(command="str_replace", path=str(path), old_str="  b ", new_str="  c ")
    assert replaced.output == (
        f"The file {path} has been edited. Here's the result of running `cat -n` "
        f"on a snippet of {path}:\n     1\ta\n     2\tc\n     3\t\n"
        "Review the changes and make sure they are as expected. Edit the file again if necessary."
    )
    assert path.read_bytes() == b"a\r\nc\r\n"
    with pytest.raises(ToolError, match="No edit history found"):
        SiadaEditor()(command="undo_edit", path=str(path))
    result = editor(command="undo_edit", path=str(path))
    assert result.old_content == replaced.new_content
    assert result.new_content == created.new_content
    assert result.output == (
        f"Last edit to {path} undone successfully. Here's the result of running "
        f"`cat -n` on {path}:\n     1\ta\n     2\tb\n     3\t\n"
    )
    editor(command="undo_edit", path=str(path))
    assert path.read_bytes() == b"a\r\nb\r\n"
    with pytest.raises(ToolError, match="No edit history found"):
        editor(command="undo_edit", path=str(path))


def test_tool_observation_and_diff(tmp_path: Path):
    context = SimpleNamespace(context=SimpleNamespace(root_dir=str(tmp_path)))
    path = tmp_path / "sample.txt"
    path.write_bytes(b"first\r\nsecond\r\nlast")
    obs = _edit_file(context, "str_replace", str(path), old_str="second")
    assert not obs.error
    assert str(obs) == obs.content
    assert (obs.old_content, obs.new_content) == ("second", None)
    assert obs.diff == f"--- {path}\n+++ {path}\n@@ -2 +2 @@\n-second\n+"
    assert path.read_bytes() == b"first\r\n\r\nlast"
    undo = _edit_file(context, "undo_edit", str(path))
    assert undo.error and undo.diff == ""
    assert undo.content == f"ERROR:\nNo edit history found for {path}."


@pytest.mark.parametrize(
    "command,kwargs,message",
    [
        ("str_replace", {}, "Parameter `old_str` is required for command: str_replace."),
        ("insert", {}, "Parameter `insert_line` is required for command: insert."),
        ("insert", {"insert_line": 0}, "Parameter `new_str` is required for command: insert."),
        ("insert", {"insert_line": "x"}, "Invalid insert_line value: 'x'. Expected an integer."),
        ("str_replace", {"old_str": "a"}, "No replacement was performed. Multiple occurrences "
         "of old_str `a` in lines [1, 3]. Please ensure it is unique."),
        ("str_replace", {"old_str": "x "}, "No replacement was performed, old_str `x` "
         "did not appear verbatim in {path}."),
        ("str_replace", {"old_str": "x", "new_str": "x"}, "Invalid `new_str` parameter: x. "
         "No replacement was performed. `new_str` and `old_str` must be different."),
        ("create", {}, "Invalid `path` parameter: {path}. File already exists at: {path}. "
         "Cannot overwrite files using command `create`."),
    ],
)
def test_errors_leave_no_edits(tmp_path: Path, command, kwargs, message):
    path = tmp_path / "sample.txt"
    path.write_bytes(b"aa\r\nb\r\na")
    editor = SiadaEditor()
    assert _execute_file_editor(editor, command, str(path), **kwargs) == (
        "ERROR:\n" + message.format(path=path), (None, None)
    )
    assert path.read_bytes() == b"aa\r\nb\r\na"
    with pytest.raises(ToolError, match="No edit history found"):
        editor(command="undo_edit", path=str(path))


def test_directory_depth_hidden_items_and_path_hint(tmp_path: Path):
    folder = tmp_path / "dir"
    folder.mkdir()
    (folder / "nested").mkdir()
    (folder / "nested" / "deep").touch()
    (folder / ".private").touch()
    (tmp_path / ".hidden").touch()
    (tmp_path / "visible").touch()
    editor = SiadaEditor(workspace_root=str(tmp_path))
    assert editor.view(tmp_path).output == (
        f"Here's the files and directories up to 2 levels deep in {tmp_path}, excluding hidden items:\n"
        f"{tmp_path}/\n{folder}/\n{folder / 'nested'}/\n{tmp_path / 'visible'}\n\n"
        f"1 hidden files/directories in this directory are excluded. You can use 'ls -la {tmp_path}' to see them."
    )
    assert _execute_file_editor(editor, "view", "dir")[0] == (
        "ERROR:\nInvalid `path` parameter: dir. The path should be an absolute path, "
        f"starting with `/`. Maybe you meant {folder}?"
    )
    with pytest.raises(ToolError, match="not allowed"):
        editor.view(tmp_path, [1, 2])


def test_text_view_boundaries(tmp_path: Path):
    path = tmp_path / "sample.txt"
    editor = SiadaEditor()
    path.touch()
    header = f"Here's the result of running `cat -n` on {path}:\n"
    assert editor.view(path).output == header + "\n\n(File has 0 lines total.)\n"
    path.write_bytes(b"x\n" * 2001)
    assert "view_range=[1001, 2000]" in editor.view(path).output
    assert editor.view(path, [3000, 2000]).output == (
        header + "  2000\tx\n  2001\tx\n\n(File has 2001 lines total.)\n"
    )
    path.write_bytes(b"x" * 102399 + "中".encode())
    output = editor.view(path).output
    assert output.startswith(header + "     1\t" + "x" * 102399 + "\n\n---\n\n[FILE TRUNCATED:")
    assert "(2B truncated)" in output and "lines total" not in output


def test_binary_and_file_size_limits(tmp_path: Path):
    path = tmp_path / "data.bin"
    editor = SiadaEditor(max_file_size_mb=1)
    path.write_bytes(b"\x00\xff" * 20)
    with pytest.raises(ToolError, match="appears to be binary"):
        editor.view(path)
    path.write_bytes(b"a" * (1024**2 + 1))
    with pytest.raises(ToolError, match="Maximum allowed size is 1MB"):
        editor.view(path)


def test_create_checks_encoded_bytes_before_creating_file(tmp_path: Path):
    path = tmp_path / "new.txt"
    editor = SiadaEditor(max_file_size_mb=1)
    exact = "x" * (1024**2 - 3) + "中"
    with pytest.raises(FileValidationError, match="Maximum allowed size is 1MB"):
        editor(command="create", path=str(path), file_text=exact + "a")
    assert not path.exists()
    editor(command="create", path=str(path), file_text=exact)
    assert path.read_bytes() == exact.encode()
    editor(command="undo_edit", path=str(path))
    with pytest.raises(ToolError, match="No edit history found"):
        editor(command="undo_edit", path=str(path))


@pytest.mark.parametrize("command,kwargs", [
    ("insert", {"insert_line": 0, "new_str": "ab"}),
    ("str_replace", {"old_str": "b", "new_str": "中"}),
])
def test_oversize_edit_preserves_file_and_existing_undo(tmp_path: Path, command, kwargs):
    path = tmp_path / "full.txt"
    editor = SiadaEditor(max_file_size_mb=1)
    original = b"x" * (1024**2 - 3) + b"\r\n"
    path.write_bytes(original)
    editor(command="str_replace", path=str(path), old_str="\r\n", new_str="b\n")
    full = original[:-2] + b"b\r\n"
    assert path.read_bytes() == full
    with pytest.raises(FileValidationError, match="Maximum allowed size is 1MB"):
        editor(command=command, path=str(path), **kwargs)
    assert path.read_bytes() == full
    editor(command="undo_edit", path=str(path))
    assert path.read_bytes() == original


@pytest.mark.parametrize("ext", ["xlsx", "docx", "pptx", "pdf", "wav", "mp3", "m4a", "flac"])
def test_document_formats_are_read_only(tmp_path: Path, ext):
    path = tmp_path / f"file.{ext}"
    with pytest.raises(ToolError, match="only the `view` command"):
        SiadaEditor()(command="create", path=str(path), file_text="test")
    assert not path.exists()


def test_ignore_rules_apply_to_listings_reads_and_edits(tmp_path: Path):
    (tmp_path / ".siadaignore").write_text("ignored.txt\n")
    protected = tmp_path / "ignored.txt"
    protected.write_bytes(b"private")
    (tmp_path / "public.txt").touch()
    controller = SiadaIgnoreController(str(tmp_path))
    controller.initialize()
    context = SimpleNamespace(context=SimpleNamespace(
        root_dir=str(tmp_path), siadaignore_controller=controller
    ))
    listing = _edit_file(context, "view", str(tmp_path))
    assert "public.txt" in listing.content and "ignored.txt" not in listing.content
    for command in ("view", "str_replace"):
        denied = _edit_file(context, command, str(protected), old_str="private", new_str="new")
        assert denied.error and "denied by .siadaignore" in denied.content
        assert denied.diff == ""
    assert protected.read_bytes() == b"private"


def test_only_ten_recent_changes_are_undoable_per_file(tmp_path: Path):
    path = tmp_path / "history.txt"
    path.touch()
    editor = SiadaEditor()
    for i in range(12):
        editor(command="insert", path=str(path), insert_line=i, new_str=str(i))
    for _ in range(10):
        editor(command="undo_edit", path=str(path))
    assert path.read_bytes() == b"0\n1\n"
    with pytest.raises(ToolError, match="No edit history found"):
        editor(command="undo_edit", path=str(path))


def test_lint_reports_only_introduced_errors(tmp_path: Path):
    path = tmp_path / "example.py"
    path.write_bytes(b"x = existing_name\n")
    result = SiadaEditor()(
        command="insert", path=str(path), insert_line=0, new_str="y = missing_name",
        enable_linting=True,
    )
    assert "Line 1, Column 5: F821 undefined name 'missing_name'" in result.output
    assert "undefined name 'existing_name'" not in result.output


@pytest.mark.parametrize("source,diagnostic", [
    ("return 1", "Line 1, Column 9: 'return' outside function"),
    ("break", "Line 1, Column 6: 'break' outside loop"),
    ("continue", "Line 1, Column 9: 'continue' not properly in loop"),
    ("await print(1)", "Line 1, Column 15: 'await' outside function"),
    ("def f():\n    from math import *", "Line 2, Column 23: import * only allowed at module level"),
])
def test_lint_reports_compiler_errors_after_clean_flake8(tmp_path: Path, source, diagnostic):
    path = tmp_path / "sample.py"
    path.touch()
    result = SiadaEditor()(
        command="insert", path=str(path), insert_line=0, new_str=source, enable_linting=True,
    )
    assert diagnostic in result.output
    assert "No linting issues" not in result.output


def test_lint_ignores_shifted_compiler_error(tmp_path: Path):
    path = tmp_path / "sample.py"
    path.write_bytes(b"return 1\n")
    result = SiadaEditor()(
        command="insert", path=str(path), insert_line=0, new_str="pass", enable_linting=True,
    )
    assert "No linting issues found in the changes." in result.output
