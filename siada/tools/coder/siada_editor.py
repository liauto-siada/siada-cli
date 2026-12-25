"""Workspace file editor with per-instance undo and paginated text views.

Edits read and write line endings verbatim. Replacement and inserted text use
the file's first line ending, defaulting to LF when none exists. Untouched
content retains its original endings, including in mixed-ending files. Insert
writes through the existing path so file permissions and identity are retained.

Policy summary
--------------
Text views use two limits so readers can distinguish pagination and truncation.

1. **Byte-size truncation (file-level)**

   Before any line slicing, the raw file content is capped at
   ``MAX_CONTENT_SIZE_BYTES`` (100 KB, measured in UTF-8 bytes). Anything
   beyond that is dropped and a clearly-labeled ``[FILE TRUNCATED: ...]``
   suffix is appended telling the model the total file size, how much was
   shown, and how to continue reading (via ``regex_search_files`` or
   ``run_cmd`` with ``grep`` / ``head`` / ``tail``).

2. **Soft line-based pagination (display-level)**

   Within the (possibly byte-truncated) body, line slicing is applied:

   - Default window size is ``DEFAULT_MAX_LINES`` (1000 lines).
   - ``view_range = None``              -> lines ``[1, min(1000, N)]``.
   - ``view_range = [a, -1]``           -> lines ``[a, N]`` (explicit "to
     end"; honored as-is, no 1000-line cap).
   - ``view_range = [a, b]`` (b >= 1)   -> lines ``[a, b]`` (honored as-is).
   - Out-of-range inputs are clamped to ``[1, N]``; if ``start > end``
     after clamping, the two are swapped.

3. **Suffix message (three mutually exclusive forms)**

   - If byte truncation happened → the ``[FILE TRUNCATED: ...]`` marker
     produced in step 1.
   - Else if the shown slice ended before the last line
     (``end < total_lines``) → ``(Showing lines S-E of N total. ...)``
     with a hint to continue reading.
   - Else → ``(File has N lines total.)``.

Directory listings, document previews and edit snippets use a separate
character limit.
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import asdict, dataclass
from io import StringIO
from itertools import islice
from pathlib import Path

from binaryornot.check import is_binary
from charset_normalizer import detect

from siada.tools.coder.editor_documents import DOCUMENT_EXTENSIONS, read_document


class ToolError(Exception):
    """A file operation failed with a message suitable for tool output."""

    @property
    def message(self) -> str:
        return str(self)


class EditorToolParameterMissingError(ToolError):
    def __init__(self, command: str, parameter: str):
        super().__init__(f"Parameter `{parameter}` is required for command: {command}.")


class EditorToolParameterInvalidError(ToolError):
    def __init__(self, parameter: str, value: object, hint: str):
        super().__init__(f"Invalid `{parameter}` parameter: {value}. {hint}")


class FileValidationError(ToolError):
    def __init__(self, path: Path, reason: str):
        super().__init__(f"File validation failed for {path}: {reason}")


@dataclass
class CLIResult:
    output: str
    path: str
    error: str | None = None
    prev_exist: bool = True
    old_content: str | None = None
    new_content: str | None = None

    def to_dict(self, extra_field: dict | None = None) -> dict:
        return asdict(self) | (extra_field or {})


class _EncodingManager:
    @staticmethod
    def get_encoding(path: Path) -> str:
        if path.is_file():
            with path.open("rb") as stream:
                guess = detect(stream.read(1024 * 1024))
            encoding = guess.get("encoding")
            if encoding and encoding.lower() != "ascii" and guess["confidence"] > 0.9:
                return encoding
        return "utf-8"


SNIPPET_CONTEXT_WINDOW = 4
_PREVIEW_LIMIT = 16000


def _clip(text: str, hint: str) -> str:
    if len(text) <= _PREVIEW_LIMIT:
        return text
    return (
        text[:_PREVIEW_LIMIT]
        + "<response clipped><NOTE>Due to the max output limit, only part of this "
        + hint + "</NOTE>"
    )


# Maximum raw-content size (in UTF-8 bytes) before byte-level truncation
# kicks in. 100 KB matches the reference implementation.
MAX_CONTENT_SIZE_BYTES: int = 100 * 1024

# Default number of lines shown per ``view`` call when the caller does
# not provide ``view_range``.
DEFAULT_MAX_LINES: int = 1000


def _format_bytes(n: int) -> str:
    """Format a byte count as a short human-readable string.

    Matches the conventions used in the reference implementation (e.g.
    ``100KB``, ``1.5MB``).
    """
    if n < 1024:
        return f"{n}B"
    if n < 1024 * 1024:
        # Show one decimal for sub-MB to give the model useful resolution.
        value = n / 1024
        return f"{value:.1f}KB" if value < 10 else f"{int(round(value))}KB"
    value = n / (1024 * 1024)
    return f"{value:.1f}MB" if value < 10 else f"{int(round(value))}MB"


class SiadaEditor:
    """Editor with paginated views and edits that preserve file line endings."""

    MAX_FILE_SIZE_MB = 10
    SUPPORTED_BINARY_EXTENSIONS = DOCUMENT_EXTENSIONS

    def __init__(self, max_file_size_mb: int | None = None, workspace_root: str | None = None):
        self._cwd = Path(workspace_root) if workspace_root is not None else None
        if self._cwd is not None and not self._cwd.is_absolute():
            raise ValueError(f"workspace_root must be an absolute path, got: {workspace_root}")
        self._max_file_size = (max_file_size_mb or self.MAX_FILE_SIZE_MB) * 1024**2
        self._history: dict[Path, deque[str]] = {}
        self._encoding_manager = _EncodingManager()

    def __call__(
        self,
        *,
        command: str,
        path: str,
        file_text: str | None = None,
        view_range: list[int] | None = None,
        old_str: str | None = None,
        new_str: str | None = None,
        insert_line: int | None = None,
        enable_linting: bool = False,
    ) -> CLIResult:
        target = Path(path)
        self.validate_path(command, target)
        match command:
            case "view":
                return self.view(target, view_range)
            case "create":
                if file_text is None:
                    raise EditorToolParameterMissingError(command, "file_text")
                self.write_file(target, file_text, create=True)
                # Undoing creation restores the initial contents, never deletes a file.
                self._remember(target, file_text)
                return CLIResult(
                    output=f"File created successfully at: {target}",
                    path=str(target), prev_exist=False, new_content=file_text,
                )
            case "str_replace":
                if old_str is None:
                    raise EditorToolParameterMissingError(command, "old_str")
                if old_str == new_str:
                    raise EditorToolParameterInvalidError(
                        "new_str", new_str,
                        "No replacement was performed. `new_str` and `old_str` must be different.",
                    )
                return self.str_replace(target, old_str, new_str, enable_linting)
            case "insert":
                if insert_line is None:
                    raise EditorToolParameterMissingError(command, "insert_line")
                if new_str is None:
                    raise EditorToolParameterMissingError(command, "new_str")
                return self.insert(target, insert_line, new_str, enable_linting)
            case "undo_edit":
                return self.undo_edit(target)
            case _:
                raise ToolError(
                    f"Unrecognized command {command}. The allowed commands for the oh_editor "
                    "tool are: view, create, str_replace, insert, undo_edit"
                )

    def validate_path(self, command: str, path: Path) -> None:
        if not path.is_absolute():
            hint = "The path should be an absolute path, starting with `/`."
            if self._cwd and (self._cwd / path).exists():
                hint += f" Maybe you meant {self._cwd / path}?"
        elif command == "create" and path.exists():
            hint = f"File already exists at: {path}. Cannot overwrite files using command `create`."
        elif command != "create" and not path.exists():
            hint = f"The path {path} does not exist. Please provide a valid path."
        elif command != "view" and path.is_dir():
            hint = f"The path {path} is a directory and only the `view` command can be used on directories."
        elif command != "view" and self.is_supported_binary_file(path):
            hint = (f"The path {path} points to a binary file ({path.suffix}) and only "
                    "the `view` command can be used on supported binary files.")
        else:
            return
        raise EditorToolParameterInvalidError("path", path, hint)

    def is_supported_binary_file(self, path: Path) -> bool:
        return path.suffix.lower() in self.SUPPORTED_BINARY_EXTENSIONS

    def validate_file(self, path: Path) -> None:
        if not path.exists():
            return
        if not path.is_file():
            raise FileValidationError(path, "Expected a regular file.")
        self._validate_size(path, path.stat().st_size)
        if not self.is_supported_binary_file(path) and is_binary(str(path)):
            raise FileValidationError(
                path, "File appears to be binary and this file type cannot be read or edited by this tool.",
            )

    def _validate_size(self, path: Path, size: int) -> None:
        if size > self._max_file_size:
            raise FileValidationError(
                path, f"File is too large ({size / 1024**2:.1f}MB). Maximum allowed "
                f"size is {self._max_file_size // 1024**2}MB.",
            )

    def _remember(self, path: Path, content: str) -> None:
        self._history.setdefault(path, deque(maxlen=10)).append(content)

    def undo_edit(self, path: Path) -> CLIResult:
        current, encoding = self._read_text(path)
        history = self._history.get(path)
        if not history:
            raise ToolError(f"No edit history found for {path}.")
        previous = history[-1]
        self.write_file(path, previous, encoding=encoding)
        history.pop()
        return CLIResult(
            output=f"Last edit to {path} undone successfully. " + self._make_output(previous, str(path)),
            path=str(path), old_content=current, new_content=previous,
        )

    def read_file(
        self,
        path: Path,
        start_line: int | None = None,
        end_line: int | None = None,
        encoding: str | None = None,
    ) -> str:
        """Read without universal-newline translation, including history snapshots."""
        return self._read_text(path, encoding, start_line, end_line)[0]

    def _read_text(
        self,
        path: Path,
        encoding: str | None = None,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> tuple[str, str]:
        """Keep the detected codec local to this read-modify-write operation."""
        try:
            self.validate_file(path)
            encoding = encoding or self._encoding_manager.get_encoding(path)
            if (start_line is None) != (end_line is None):
                raise ValueError("Both start_line and end_line must be provided together")
            with path.open("r", encoding=encoding, newline="") as file:
                if start_line is None:
                    return file.read(), encoding
                lines = []
                for index, line in enumerate(file, 1):
                    if index > end_line:
                        break
                    if index >= start_line:
                        lines.append(line)
                return "".join(lines), encoding
        except (OSError, ValueError, LookupError) as exc:
            raise ToolError(f"Ran into {exc} while trying to read {path}") from None

    def write_file(
        self, path: Path, file_text: str, encoding: str | None = None, *, create: bool = False
    ) -> None:
        """Write supplied endings verbatim and preserve the existing file identity."""
        try:
            self.validate_file(path)
            encoding = encoding or self._encoding_manager.get_encoding(path)
            # Encode before opening for write so an unsupported character cannot truncate the file.
            data = file_text.encode(encoding)
            self._validate_size(path, len(data))
            with path.open("xb" if create else "wb") as file:
                file.write(data)
        except (OSError, ValueError, LookupError) as exc:
            raise ToolError(f"Ran into {exc} while trying to write to {path}") from None

    @staticmethod
    def _preferred_newline(content: str) -> str:
        """Use the first line ending for added text, defaulting to LF for empty files."""
        match = re.search(r"\r\n|\n|\r", content)
        return match.group() if match else "\n"

    @staticmethod
    def _convert_newlines(content: str, newline: str) -> str:
        return content.replace("\r\n", "\n").replace("\n", newline)

    def str_replace(
        self,
        path: Path,
        old_str: str,
        new_str: str | None,
        enable_linting: bool,
        encoding: str | None = None,
    ) -> CLIResult:
        content, encoding = self._read_text(path, encoding)
        newline = self._preferred_newline(content)
        # Keep exact matches in mixed-ending files; otherwise adapt model text
        # to the file's convention. Never normalize the untouched file content.
        offset = content.find(old_str)
        if offset < 0:
            old_str = self._convert_newlines(old_str, newline)
            offset = content.find(old_str)
        new_str = self._convert_newlines(new_str or "", newline)
        # Retry without surrounding whitespace only when the literal match failed.
        if offset < 0:
            old_str, new_str = old_str.strip(), new_str.strip()
            offset = content.find(old_str)
        if offset < 0:
            raise ToolError(
                f"No replacement was performed, old_str `{old_str}` did not appear verbatim in {path}."
            )
        line = content.count("\n", 0, offset) + 1
        if content.find(old_str, offset + max(1, len(old_str))) >= 0:
            # Count newlines only between matches, even for large repeated inputs.
            numbers = [line]
            if not old_str:
                numbers = list(range(1, content.count("\n") + 2))
            else:
                while (next_offset := content.find(old_str, offset + len(old_str))) >= 0:
                    line += content.count("\n", offset, next_offset)
                    if line != numbers[-1]:
                        numbers.append(line)
                    offset = next_offset
            raise ToolError(
                f"No replacement was performed. Multiple occurrences of old_str `{old_str}` "
                f"in lines {numbers}. Please ensure it is unique."
            )
        updated = content[:offset] + new_str + content[offset + len(old_str):]
        return self._commit_edit(
            path, content, updated, line, new_str,
            encoding=encoding, enable_linting=enable_linting, insertion=False,
        )

    def insert(
        self,
        path: Path,
        insert_line: int,
        new_str: str,
        enable_linting: bool,
        encoding: str | None = None,
    ) -> CLIResult:
        """Insert lines without replacing the file or rewriting unaffected endings."""
        content, encoding = self._read_text(path, encoding)
        # Match text-file iteration rather than splitting on Unicode separators.
        lines = StringIO(content, newline="").readlines()
        if insert_line < 0 or insert_line > len(lines):
            raise EditorToolParameterInvalidError(
                "insert_line",
                insert_line,
                f"It should be within the range of allowed values: {[0, len(lines)]}",
            )
        newline = self._preferred_newline(content)
        inserted = self._convert_newlines(new_str, newline) + newline
        before = "".join(lines[:insert_line])
        if before and not before.endswith(("\r", "\n")):
            before += newline
        new_content = before + inserted + "".join(lines[insert_line:])
        return self._commit_edit(
            path, content, new_content, insert_line, inserted,
            encoding=encoding, enable_linting=enable_linting, insertion=True,
        )

    def _commit_edit(
        self, path: Path, content: str, new_content: str, line: int, added: str,
        *, encoding: str, enable_linting: bool, insertion: bool,
    ) -> CLIResult:
        self.write_file(path, new_content, encoding=encoding)
        self._remember(path, content)
        start = max(0, line - SNIPPET_CONTEXT_WINDOW)
        end = line + SNIPPET_CONTEXT_WINDOW + added.count("\n")
        snippet = "".join(islice(StringIO(new_content, newline=""), start, end))
        description = "a snippet of the edited file" if insertion else f"a snippet of {path}"
        output = f"The file {path} has been edited. " + self._make_output(
            snippet, description, start + 1
        )
        if enable_linting:
            from siada.tools.coder.editor_lint import lint_changes

            output += "\n" + lint_changes(path, content, new_content) + "\n"
        output += "Review the changes and make sure they are as expected"
        if insertion:
            output += " (correct indentation, no duplicate lines, etc)"
        output += ". Edit the file again if necessary."
        return CLIResult(
            output=output,
            prev_exist=True,
            path=str(path),
            old_content=content,
            new_content=new_content,
        )

    def _make_output(
        self,
        snippet_content: str,
        snippet_description: str,
        start_line: int = 1,
        is_converted_markdown: bool = False,
    ) -> str:
        # Terminal previews use LF; persisted content retains its original endings.
        text = snippet_content.replace("\r\n", "\n")
        if is_converted_markdown:
            body = _clip(
                text, "file has been shown to you. Please use Python libraries to view "
                "the entire file or search for specific content within the file.",
            )
            return f"Here's the content of the file {snippet_description} displayed in Markdown format:\n{body}\n"
        body = _clip(
            text, "file has been shown to you. You should retry this tool after you have "
            "searched inside the file with `grep -n` in order to find the line numbers "
            "of what you are looking for.",
        )
        numbered = "".join(
            f"{i:6}\t{line}\n" for i, line in enumerate(body.split("\n"), start_line)
        )
        return f"Here's the result of running `cat -n` on {snippet_description}:\n{numbered}"

    def _view_directory(self, path: Path) -> CLIResult:
        # Walk exactly two levels without interpolating user paths into shell commands.
        entries = [str(path)]
        hidden = 0
        try:
            for child in path.iterdir():
                if child.name.startswith("."):
                    hidden += 1
                    continue
                entries.append(str(child))
                if child.is_dir():
                    entries.extend(str(p) for p in child.iterdir() if not p.name.startswith("."))
        except OSError as exc:
            raise ToolError(f"Ran into {exc} while trying to read {path}") from None
        listing = _clip(
            "\n".join(sorted(entries)) + "\n",
            "directory has been shown to you. You should use `ls -la` instead "
            "to view large directories incrementally.",
        )
        lines = [f"Here's the files and directories up to 2 levels deep in {path}, excluding hidden items:"]
        for name in listing.strip().split("\n"):
            lines.append(name + "/" if Path(name).is_dir() else name)
        if hidden:
            lines.append(
                f"\n{hidden} hidden files/directories in this directory are excluded. "
                f"You can use 'ls -la {path}' to see them."
            )
        return CLIResult(output="\n".join(lines), error="", path=str(path))

    def read_file_markdown(self, path: Path) -> str:
        try:
            return read_document(path)
        except Exception as exc:
            raise ToolError(
                f"Error in converting file to Markdown: {exc}. Please use Python code to read {path}"
            ) from exc

    def view(self, path: Path, view_range: list[int] | None = None) -> CLIResult:
        if path.is_dir():
            if view_range:
                raise EditorToolParameterInvalidError(
                    "view_range", view_range,
                    "The `view_range` parameter is not allowed when `path` points to a directory.",
                )
            return self._view_directory(path)

        if self.is_supported_binary_file(path):
            self.validate_file(path)
            output = self._make_output(self.read_file_markdown(path), str(path), is_converted_markdown=True)
            return CLIResult(output=output, path=str(path))

        # ------------------------------------------------------------------
        # Step 1: read the full raw content and apply byte-level truncation.
        # ------------------------------------------------------------------
        full_content = self.read_file(path)
        body, truncation_suffix = self._apply_byte_truncation(full_content)

        # ------------------------------------------------------------------
        # Step 2: split into lines.
        # ``re.split(r'\r?\n', ...)`` mirrors the reference implementation
        # so Windows line endings are handled correctly.
        # ------------------------------------------------------------------
        # Empty body shortcuts to 0 lines. Without this guard,
        # ``re.split`` would return ``['']`` and we'd report 1 fake line.
        if body == "":
            lines: list[str] = []
        else:
            lines = re.split(r"\r?\n", body)
            # If the body ends with a newline, ``split`` leaves a trailing
            # empty string; drop it so line-count math is intuitive.
            if body.endswith("\n") and lines and lines[-1] == "":
                lines.pop()
        total_lines = len(lines)

        # Edge case: empty file. Render a minimal, unambiguous output.
        if total_lines == 0:
            return self._build_result(
                path=str(path),
                numbered_body="",
                suffix=truncation_suffix or "\n\n(File has 0 lines total.)",
            )

        # ------------------------------------------------------------------
        # Step 3: resolve the requested slice, clamp, and possibly swap.
        # ------------------------------------------------------------------
        start, end = self._resolve_range(view_range, total_lines)

        # ------------------------------------------------------------------
        # Step 4: build the numbered output.
        # ------------------------------------------------------------------
        slice_lines = lines[start - 1 : end]
        numbered_body = "\n".join(
            f"{i + start:6}\t{line}" for i, line in enumerate(slice_lines)
        )

        # ------------------------------------------------------------------
        # Step 5: choose the suffix. Byte truncation has priority; then the
        # "continue reading" hint; then the plain total-line footer.
        # ------------------------------------------------------------------
        if truncation_suffix:
            suffix = truncation_suffix
        elif end < total_lines:
            # Recommend the NEXT ``DEFAULT_MAX_LINES``-sized window so the
            # model keeps reading in stable 1000-line pages instead of
            # pulling thousands of lines at once with ``[next, -1]``.
            # If the remaining tail fits inside one window, fold it into
            # ``-1`` so the final page is a single ``(File has N lines total.)``.
            next_start = end + 1
            remaining = total_lines - next_start + 1
            if remaining <= DEFAULT_MAX_LINES:
                next_range = f"[{next_start}, -1]"
            else:
                next_end = next_start + DEFAULT_MAX_LINES - 1
                next_range = f"[{next_start}, {next_end}]"
            suffix = (
                f"\n\n(Showing lines {start}-{end} of {total_lines} total. "
                f"Use `view_range={next_range}` with the file-reading tool "
                f"to continue reading from line {next_start}. "
                f"File has {total_lines} lines total.)"
            )
        else:
            suffix = f"\n\n(File has {total_lines} lines total.)"

        return self._build_result(
            path=str(path),
            numbered_body=numbered_body,
            suffix=suffix,
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _apply_byte_truncation(content: str) -> tuple[str, str | None]:
        """Cap ``content`` at ``MAX_CONTENT_SIZE_BYTES``.

        Returns a tuple ``(body, suffix)`` where ``suffix`` is ``None``
        when no truncation was applied, or the full ``[FILE TRUNCATED: ...]``
        marker string (already starting with ``\\n\\n---\\n\\n``) when it
        was. The returned ``body`` is guaranteed to be valid UTF-8 / a
        well-formed Python string even when the raw byte cut would have
        landed inside a multi-byte character (we back off to the last
        safe boundary).
        """
        raw = content.encode("utf-8")
        total_bytes = len(raw)
        if total_bytes <= MAX_CONTENT_SIZE_BYTES:
            return content, None

        # Back off to the last valid UTF-8 boundary so we never produce a
        # broken string. ``errors='ignore'`` handles any remaining
        # partial code unit conservatively.
        truncated_bytes = raw[:MAX_CONTENT_SIZE_BYTES]
        body = truncated_bytes.decode("utf-8", errors="ignore")

        truncated_amount = total_bytes - MAX_CONTENT_SIZE_BYTES
        suffix = (
            f"\n\n---\n\n[FILE TRUNCATED: This content is "
            f"{_format_bytes(total_bytes)} but only the first "
            f"{_format_bytes(MAX_CONTENT_SIZE_BYTES)} is shown "
            f"({_format_bytes(truncated_amount)} truncated). Use "
            f"`regex_search_files` to find specific patterns, or `run_cmd` "
            f"with `grep`/`head`/`tail` for targeted reading.]"
        )
        return body, suffix

    @staticmethod
    def _resolve_range(
        view_range: list[int] | None, total_lines: int
    ) -> tuple[int, int]:
        """Compute the effective ``[start, end]`` 1-based line range.

        Follows the reference semantics:

        * No range → ``[1, min(DEFAULT_MAX_LINES, total_lines)]``.
        * Range with ``end == -1`` → ``[start, total_lines]`` (explicit
          "to end of file"; honored without the 1000-line cap).
        * Explicit ``[start, end]`` → honored, but each bound is clamped
          to ``[1, total_lines]`` and swapped if ``start > end``.
        * Malformed inputs (wrong length or non-integers) fall back to
          the "no range" default.
        """
        default_start = 1
        default_end = min(DEFAULT_MAX_LINES, total_lines)

        if (
            view_range is None
            or len(view_range) != 2
            or not all(isinstance(v, int) for v in view_range)
        ):
            return default_start, default_end

        start, end = view_range[0], view_range[1]

        # "-1" is the long-standing sentinel meaning "to the last line".
        if end == -1:
            end = total_lines

        # Clamp both bounds into the valid range.
        start = max(1, min(start, total_lines))
        end = max(1, min(end, total_lines))
        if start > end:
            start, end = end, start
        return start, end

    @staticmethod
    def _build_result(path: str, numbered_body: str, suffix: str) -> CLIResult:
        """Assemble the final CLIResult with the standard ``cat -n`` header."""
        output = (
            f"Here's the result of running `cat -n` on {path}:\n"
            f"{numbered_body}"
            f"{suffix}\n"
        )
        return CLIResult(output=output, path=path, prev_exist=True)
