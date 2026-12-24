"""Read a project's real Git diff without checkpoint or shell-runner state."""

from __future__ import annotations

import asyncio
import os
import re
import signal
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence


DIFF_TIMEOUT_SECONDS = 30
MAX_DIFF_BYTES = 8 * 1024 * 1024
MAX_DIFF_LINES = 100_000
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
HISTORY_LIMIT = 100
_STATUS_ORDER = {"M": 0, "A": 1, "D": 2, "R": 3}
_COMMIT_HASH_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_HISTORY_FORMAT = "%H%x1f%h%x1f%P%x1f%an%x1f%at%x1f%D%x1f%s"
_REPOSITORY_ENV_VARS = {
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
}
_DIFF_ARGS = (
    "diff",
    "--no-color",
    "--no-textconv",
    "--no-ext-diff",
    "--submodule=short",
    "--ignore-submodules=dirty",
)


class WorkspaceDiffError(RuntimeError):
    """A local Git query could not produce a complete displayable diff."""


@dataclass(frozen=True, slots=True)
class WorkspaceDiffFile:
    """One entry of the /diff file list; patches are fetched on demand."""

    path: str
    status: str
    additions: int
    deletions: int
    binary: bool
    old_path: str | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "path": self.path,
            "status": self.status,
            "additions": self.additions,
            "deletions": self.deletions,
            "binary": self.binary,
        }
        if self.old_path:
            payload["oldPath"] = self.old_path
        return payload


@dataclass(frozen=True, slots=True)
class WorkspaceCommit:
    """One entry of the /diff history list."""

    hash: str
    short_hash: str
    parents: tuple[str, ...]
    author: str
    author_time: int
    subject: str
    refs: str

    def to_dict(self) -> dict[str, object]:
        return {
            "hash": self.hash,
            "shortHash": self.short_hash,
            "parents": list(self.parents),
            "author": self.author,
            "authorTime": self.author_time,
            "subject": self.subject,
            "refs": self.refs,
        }


def _git_environment() -> dict[str, str]:
    # A caller's shadow repository or command-scoped config must not select
    # the repository or executable helpers for this independent query.
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in _REPOSITORY_ENV_VARS
        and not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    return env


async def _read_pipe(stream: asyncio.StreamReader, limit: int) -> bytes:
    chunks: list[bytes] = []
    size = lines = 0
    while chunk := await stream.read(64 * 1024):
        size += len(chunk)
        lines += chunk.count(b"\n")
        if size > limit or lines > MAX_DIFF_LINES:
            raise WorkspaceDiffError("Git diff is too large to display.")
        chunks.append(chunk)
    return b"".join(chunks)


async def _stop_process(process: asyncio.subprocess.Process) -> None:
    # Each query starts its own process group. Cleanup must never use the
    # interactive shell runner's process reference or cancellation event.
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            # The process may have exited between the reader failure and this
            # cleanup; that must not mask the original read error.
            pass
    elif process.returncode is None:
        try:
            process.kill()
        except OSError:
            pass
    await process.communicate()


async def _run_git(
    cwd: Path,
    args: Sequence[str],
    env: Mapping[str, str],
    *,
    accepted_codes: tuple[int, ...] = (0,),
    output_limit: int = MAX_DIFF_BYTES,
) -> tuple[int, bytes]:
    hooks_path = "NUL" if os.name == "nt" else "/dev/null"
    process = await asyncio.create_subprocess_exec(
        "git",
        "--no-pager",
        "-c",
        "core.fsmonitor=false",
        "-c",
        f"core.hooksPath={hooks_path}",
        *args,
        cwd=cwd,
        env=dict(env),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=os.name == "posix",
    )
    assert process.stdout is not None and process.stderr is not None
    readers = [
        asyncio.create_task(_read_pipe(process.stdout, output_limit)),
        asyncio.create_task(_read_pipe(process.stderr, 64 * 1024)),
    ]
    try:
        stdout, stderr = await asyncio.gather(*readers)
        code = await process.wait()
    except BaseException:
        for reader in readers:
            reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
        await _stop_process(process)
        raise
    if code not in accepted_codes:
        detail = stderr.decode("utf-8", errors="replace").strip()
        raise WorkspaceDiffError(f"git {args[0]} failed ({code}): {detail}")
    return code, stdout


async def _disable_filters(cwd: Path, env: dict[str, str]) -> dict[str, str]:
    _, keys = await _run_git(
        cwd,
        ("config", "--null", "--name-only", "--get-regexp", r"^filter\..*\.(clean|process)$"),
        env,
        accepted_codes=(0, 1),
    )
    drivers = {
        os.fsdecode(key).rsplit(".", 1)[0]
        for key in keys.split(b"\0")
        if key
    }
    overrides = [
        (f"{driver}.{setting}", value)
        for driver in sorted(drivers)
        for setting, value in (("clean", ""), ("process", ""), ("required", "false"))
    ]
    # Environment entries preserve subsection names containing '='; a '-c
    # key=value' string cannot represent those keys unambiguously.
    env = env.copy()
    env["GIT_CONFIG_COUNT"] = str(len(overrides))
    for index, (key, value) in enumerate(overrides):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


async def _resolve_repo(workspace: str) -> tuple[Path, dict[str, str]]:
    """Locate the real repository root and build the hardened Git environment."""
    cwd = Path(workspace).resolve()
    if not cwd.is_dir():
        raise WorkspaceDiffError("The workspace directory is unavailable.")
    env = _git_environment()
    code, inside = await _run_git(
        cwd,
        ("rev-parse", "--is-inside-work-tree"),
        env,
        accepted_codes=(0, 128),
    )
    if code != 0 or inside.strip() != b"true":
        raise WorkspaceDiffError("Not inside a Git repository.")
    _, root = await _run_git(cwd, ("rev-parse", "--show-toplevel"), env)
    cwd = Path(os.fsdecode(root.removesuffix(b"\n")))
    env = await _disable_filters(cwd, env)
    return cwd, env


async def _collect_diff(workspace: str) -> str:
    cwd, env = await _resolve_repo(workspace)
    _, tracked = await _run_git(cwd, _DIFF_ARGS, env, accepted_codes=(0, 1))
    _, untracked = await _run_git(
        cwd, ("ls-files", "--others", "--exclude-standard", "-z"), env,
    )
    chunks = [tracked]
    size = len(tracked)
    lines = tracked.count(b"\n")
    null_device = "NUL" if os.name == "nt" else "/dev/null"
    for path in untracked.split(b"\0"):
        if not path:
            continue
        _, addition = await _run_git(
            cwd,
            (*_DIFF_ARGS, "--no-index", "--", null_device, os.fsdecode(path)),
            env,
            accepted_codes=(0, 1),
            output_limit=MAX_DIFF_BYTES - size,
        )
        size += len(addition)
        lines += addition.count(b"\n")
        if lines > MAX_DIFF_LINES:
            raise WorkspaceDiffError("Git diff is too large to display.")
        chunks.append(addition)
    return b"".join(chunks).decode("utf-8", errors="replace")


def _normalize_status(letter: str) -> str:
    # Keep the four statuses the panel renders; copies are additions and
    # type/unmerged changes are modifications.
    if letter == "R":
        return "R"
    if letter == "C":
        return "A"
    if letter == "A":
        return "A"
    if letter == "D":
        return "D"
    return "M"


def _parse_name_status(data: bytes) -> list[tuple[str, str, str | None]]:
    """Parse NUL-delimited ``git diff --name-status -z`` records."""
    records = data.split(b"\0")
    entries: list[tuple[str, str, str | None]] = []
    index = 0
    while index < len(records):
        raw = records[index]
        index += 1
        if not raw:
            continue
        letter = os.fsdecode(raw)[:1]
        if letter in ("R", "C"):
            if index + 1 >= len(records):
                break
            old_path = os.fsdecode(records[index])
            new_path = os.fsdecode(records[index + 1])
            index += 2
            entries.append((letter, new_path, old_path))
        else:
            if index >= len(records):
                break
            entries.append((letter, os.fsdecode(records[index]), None))
            index += 1
    return entries


def _parse_numstat(data: bytes) -> dict[str, tuple[int, int, bool]]:
    """Parse NUL-delimited ``git diff --numstat -z`` into per-path counts."""
    records = data.split(b"\0")
    stats: dict[str, tuple[int, int, bool]] = {}
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if not record:
            continue
        parts = record.split(b"\t")
        if len(parts) < 3:
            continue
        raw_added, raw_deleted, raw_path = parts[0], parts[1], parts[2]
        if raw_path:
            path = os.fsdecode(raw_path)
        else:
            # Renames/copies carry the old and new paths as extra records.
            if index + 1 >= len(records):
                break
            index += 2
            path = os.fsdecode(records[index - 1])
        binary = raw_added == b"-" and raw_deleted == b"-"
        try:
            added = 0 if binary else int(raw_added)
            deleted = 0 if binary else int(raw_deleted)
        except ValueError:
            added = deleted = 0
        stats[path] = (added, deleted, binary)
    return stats


def _file_stats(path: Path) -> tuple[int, bool]:
    """Count lines for an untracked file without following symlinks."""
    try:
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode):
            # git renders the link target, one line.
            return 1, False
        if not stat.S_ISREG(info.st_mode):
            return 0, False
        lines = 0
        read = 0
        tail = b""
        with path.open("rb") as handle:
            while chunk := handle.read(64 * 1024):
                if b"\0" in chunk:
                    return 0, True
                lines += chunk.count(b"\n")
                read += len(chunk)
                tail = chunk[-1:]
                if lines > MAX_DIFF_LINES or read >= MAX_DIFF_BYTES:
                    break
        if tail and tail != b"\n":
            lines += 1
        return min(lines, MAX_DIFF_LINES), False
    except OSError:
        return 0, False


def _merge_file_entries(names: bytes, numbers: bytes) -> list[WorkspaceDiffFile]:
    stats = _parse_numstat(numbers)
    files = []
    for status, path, old_path in _parse_name_status(names):
        additions, deletions, binary = stats.get(path, (0, 0, False))
        files.append(WorkspaceDiffFile(
            path=path,
            status=_normalize_status(status),
            additions=additions,
            deletions=deletions,
            binary=binary,
            old_path=old_path,
        ))
    return files


async def _collect_summary(workspace: str) -> list[WorkspaceDiffFile]:
    cwd, env = await _resolve_repo(workspace)
    _, names = await _run_git(
        cwd, (*_DIFF_ARGS, "--name-status", "-z", "-M"), env,
        accepted_codes=(0, 1),
    )
    _, numbers = await _run_git(
        cwd, (*_DIFF_ARGS, "--numstat", "-z", "-M"), env,
        accepted_codes=(0, 1),
    )
    _, untracked = await _run_git(
        cwd, ("ls-files", "--others", "--exclude-standard", "-z"), env,
    )
    files = _merge_file_entries(names, numbers)
    for raw in untracked.split(b"\0"):
        if not raw:
            continue
        path = os.fsdecode(raw)
        additions, binary = await asyncio.to_thread(_file_stats, cwd / path)
        files.append(WorkspaceDiffFile(
            path=path, status="A", additions=additions, deletions=0,
            binary=binary,
        ))
    files.sort(key=lambda item: (_STATUS_ORDER.get(item.status, 9), item.path))
    return files


def _validate_relative_path(cwd: Path, path: str) -> str:
    """Keep per-file queries inside the repository and off absolute paths."""
    if not isinstance(path, str) or not path or "\0" in path:
        raise WorkspaceDiffError("Invalid file path.")
    candidate = os.path.abspath(os.path.join(str(cwd), path))
    try:
        common = os.path.commonpath([str(cwd), candidate])
    except ValueError as exc:
        raise WorkspaceDiffError("Invalid file path.") from exc
    if common != str(cwd):
        raise WorkspaceDiffError("File path is outside the workspace.")
    relative = os.path.relpath(candidate, str(cwd))
    if relative in ("", ".") or relative.startswith(".."):
        raise WorkspaceDiffError("Invalid file path.")
    return relative


async def _collect_file_diff(workspace: str, path: str) -> str:
    cwd, env = await _resolve_repo(workspace)
    relative = _validate_relative_path(cwd, path)
    _, untracked = await _run_git(
        cwd, ("ls-files", "--others", "--exclude-standard", "-z", "--", relative), env,
    )
    is_untracked = os.fsencode(relative) in {
        entry for entry in untracked.split(b"\0") if entry
    }
    null_device = "NUL" if os.name == "nt" else "/dev/null"
    args = (
        (*_DIFF_ARGS, "--no-index", "--", null_device, relative)
        if is_untracked
        else (*_DIFF_ARGS, "--", relative)
    )
    _, output = await _run_git(cwd, args, env, accepted_codes=(0, 1))
    return output.decode("utf-8", errors="replace")


def _validate_commit(commit: str) -> str:
    if not isinstance(commit, str) or not _COMMIT_HASH_RE.fullmatch(commit):
        raise WorkspaceDiffError("Invalid commit reference.")
    return commit


async def _first_parent(cwd: Path, env: Mapping[str, str], commit: str) -> str:
    """Return the first parent, or the empty tree for a root commit."""
    code, output = await _run_git(
        cwd, ("rev-list", "--parents", "-n", "1", commit), env,
        accepted_codes=(0, 128),
    )
    fields = output.split()
    if code != 0 or not fields:
        raise WorkspaceDiffError("Unknown commit.")
    return os.fsdecode(fields[1]) if len(fields) > 1 else EMPTY_TREE


async def _collect_history(workspace: str, limit: int) -> list[WorkspaceCommit]:
    cwd, env = await _resolve_repo(workspace)
    count = max(1, min(int(limit), 500))
    code, output = await _run_git(
        cwd,
        (
            "-c", "i18n.logOutputEncoding=UTF-8",
            "log", f"--format={_HISTORY_FORMAT}", "-z",
            f"-n{count}", "--topo-order", "--decorate=short",
        ),
        env,
        accepted_codes=(0, 128),
    )
    if code != 0:
        # An empty repository has no commits yet.
        return []
    commits: list[WorkspaceCommit] = []
    for record in output.split(b"\0"):
        if not record:
            continue
        parts = record.split(b"\x1f", 6)
        if len(parts) != 7:
            continue
        raw_hash, short_hash, parents, author, timestamp, refs, subject = parts
        try:
            author_time = int(os.fsdecode(timestamp).strip() or 0)
        except ValueError:
            author_time = 0
        commits.append(WorkspaceCommit(
            hash=os.fsdecode(raw_hash).strip(),
            short_hash=os.fsdecode(short_hash).strip(),
            parents=tuple(os.fsdecode(parents).split()),
            author=os.fsdecode(author).strip(),
            author_time=author_time,
            refs=os.fsdecode(refs).strip(),
            subject=os.fsdecode(subject).strip() or "(no subject)",
        ))
    return commits


async def _collect_commit_files(workspace: str, commit: str) -> list[WorkspaceDiffFile]:
    cwd, env = await _resolve_repo(workspace)
    reference = _validate_commit(commit)
    parent = await _first_parent(cwd, env, reference)
    _, names = await _run_git(
        cwd, (*_DIFF_ARGS, "--name-status", "-z", "-M", parent, reference), env,
        accepted_codes=(0, 1),
    )
    _, numbers = await _run_git(
        cwd, (*_DIFF_ARGS, "--numstat", "-z", "-M", parent, reference), env,
        accepted_codes=(0, 1),
    )
    files = _merge_file_entries(names, numbers)
    files.sort(key=lambda item: (_STATUS_ORDER.get(item.status, 9), item.path))
    return files


async def _collect_commit_file_diff(workspace: str, commit: str, path: str) -> str:
    cwd, env = await _resolve_repo(workspace)
    reference = _validate_commit(commit)
    relative = _validate_relative_path(cwd, path)
    parent = await _first_parent(cwd, env, reference)
    _, output = await _run_git(
        cwd, (*_DIFF_ARGS, parent, reference, "--", relative), env,
        accepted_codes=(0, 1),
    )
    return output.decode("utf-8", errors="replace")


async def _with_limits(operation):
    try:
        async with asyncio.timeout(DIFF_TIMEOUT_SECONDS):
            return await operation
    except FileNotFoundError as exc:
        raise WorkspaceDiffError("Git is not installed or is not on PATH.") from exc
    except TimeoutError as exc:
        raise WorkspaceDiffError("Timed out while reading Git diff.") from exc
    except OSError as exc:
        raise WorkspaceDiffError(f"Unable to read Git diff: {exc}") from exc


async def get_workspace_diff(workspace: str) -> str:
    """Return unstaged changes and non-ignored untracked files as Git text."""
    return await _with_limits(_collect_diff(workspace))


async def get_workspace_diff_summary(workspace: str) -> list[WorkspaceDiffFile]:
    """Return the changed-file list without loading any patch text."""
    return await _with_limits(_collect_summary(workspace))


async def get_workspace_file_diff(workspace: str, path: str) -> str:
    """Return one file's patch, validated against the repository root."""
    return await _with_limits(_collect_file_diff(workspace, path))


async def get_commit_history(
    workspace: str, limit: int = HISTORY_LIMIT,
) -> list[WorkspaceCommit]:
    """Return recent commits (newest first) for the history pane."""
    return await _with_limits(_collect_history(workspace, limit))


async def get_commit_files(
    workspace: str, commit: str,
) -> list[WorkspaceDiffFile]:
    """Return the changed files of one commit relative to its first parent."""
    return await _with_limits(_collect_commit_files(workspace, commit))


async def get_commit_file_diff(workspace: str, commit: str, path: str) -> str:
    """Return one file's patch for a commit, validated against the repo root."""
    return await _with_limits(_collect_commit_file_diff(workspace, commit, path))
