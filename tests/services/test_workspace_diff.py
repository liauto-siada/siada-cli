"""Offline Git behavior and request-owned process cleanup for /diff."""

import asyncio
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from siada.services import workspace_diff
from siada.services.workspace_diff import (
    EMPTY_TREE,
    WorkspaceDiffError,
    get_commit_file_diff,
    get_commit_files,
    get_commit_history,
    get_workspace_diff,
    get_workspace_diff_summary,
    get_workspace_file_diff,
)


@pytest.fixture(autouse=True)
def isolated_git_environment(monkeypatch):
    """Keep local Git tests independent of user configuration and credentials."""
    launch_keys = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TMPDIR", "TMP", "TEMP"}
    for key in tuple(os.environ):
        if key.upper() not in launch_keys:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
    ).stdout


@pytest.fixture
def repo(tmp_path):
    if not shutil.which("git"):
        pytest.skip("Git is unavailable")
    directory = tmp_path / "project"
    directory.mkdir()
    git(directory, "init", "-q")
    git(directory, "config", "user.name", "Test User")
    git(directory, "config", "user.email", "test@example.com")
    git(directory, "config", "core.filemode", "true")
    (directory / "tracked.txt").write_text("baseline\n", encoding="utf-8")
    git(directory, "add", "tracked.txt")
    git(directory, "commit", "-qm", "initial")
    return directory


@pytest.mark.asyncio
async def test_unstaged_and_untracked_changes_preserve_index_and_config(repo):
    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (repo / "ignored.txt").write_text("ignored content\n", encoding="utf-8")
    (repo / "staged.txt").write_text("staged content\n", encoding="utf-8")
    git(repo, "add", "staged.txt", ".gitignore")
    (repo / "tracked.txt").write_text("modified content\n", encoding="utf-8")
    (repo / "new.txt").write_text("new content\n", encoding="utf-8")
    index = (repo / ".git/index").read_bytes()
    config = (repo / ".git/config").read_bytes()

    text = await get_workspace_diff(str(repo))

    assert "-baseline" in text and "+modified content" in text
    assert "+new content" in text
    assert "ignored content" not in text and "staged content" not in text
    assert (repo / ".git/index").read_bytes() == index
    assert (repo / ".git/config").read_bytes() == config


@pytest.mark.asyncio
async def test_mixed_changes_compare_the_index_to_the_worktree(repo):
    (repo / "tracked.txt").write_text("staged version\n", encoding="utf-8")
    git(repo, "add", "tracked.txt")
    (repo / "tracked.txt").write_text("worktree version\n", encoding="utf-8")

    text = await get_workspace_diff(str(repo))

    assert "-staged version" in text and "+worktree version" in text
    assert "-baseline" not in text


@pytest.mark.asyncio
async def test_deleted_files_and_empty_new_files_keep_git_metadata(repo):
    (repo / "tracked.txt").unlink()
    (repo / "empty.txt").touch()
    text = await get_workspace_diff(str(repo))
    assert "deleted file mode 100644" in text and "-baseline" in text
    assert "empty.txt" in text and "new file mode 100644" in text


@pytest.mark.asyncio
async def test_changes_after_a_staged_rename_use_the_renamed_index_path(repo):
    git(repo, "mv", "tracked.txt", "renamed.txt")
    (repo / "renamed.txt").write_text("renamed content\n", encoding="utf-8")
    text = await get_workspace_diff(str(repo))
    assert "diff --git a/renamed.txt b/renamed.txt" in text
    assert "-baseline" in text and "+renamed content" in text


@pytest.mark.asyncio
async def test_unmerged_changes_preserve_combined_diff_and_conflict_markers(repo):
    branch = git(repo, "branch", "--show-current").decode().strip()
    git(repo, "checkout", "-qb", "conflict-test")
    (repo / "tracked.txt").write_text("feature content\n", encoding="utf-8")
    git(repo, "add", "tracked.txt")
    git(repo, "commit", "-qm", "feature")
    git(repo, "checkout", "-q", branch)
    (repo / "tracked.txt").write_text("main content\n", encoding="utf-8")
    git(repo, "add", "tracked.txt")
    git(repo, "commit", "-qm", "main")
    merge = subprocess.run(
        ["git", "merge", "conflict-test"], cwd=repo,
        stdin=subprocess.DEVNULL, capture_output=True,
    )
    assert merge.returncode == 1
    text = await get_workspace_diff(str(repo))
    assert "diff --cc tracked.txt" in text and "<<<<<<< HEAD" in text
    assert "feature content" in text and "main content" in text


@pytest.mark.asyncio
async def test_clean_and_staged_only_changes_are_empty(repo):
    assert await get_workspace_diff(str(repo)) == ""
    (repo / "tracked.txt").write_text("staged version\n", encoding="utf-8")
    git(repo, "add", "tracked.txt")
    assert await get_workspace_diff(str(repo)) == ""


@pytest.mark.asyncio
async def test_subdirectory_query_includes_the_whole_project(repo):
    child = repo / "src"
    child.mkdir()
    (child / "inside.txt").write_text("inside content\n", encoding="utf-8")
    (repo / "outside.txt").write_text("outside content\n", encoding="utf-8")
    text = await get_workspace_diff(str(child))
    assert "+inside content" in text and "+outside content" in text


@pytest.mark.asyncio
async def test_linked_worktree_uses_its_own_changes(repo, tmp_path):
    worktree = tmp_path / "linked"
    git(repo, "worktree", "add", "-qb", "diff-test", str(worktree))
    (worktree / "tracked.txt").write_text("linked content\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("other checkout content\n", encoding="utf-8")
    text = await get_workspace_diff(str(worktree))
    assert "+linked content" in text and "other checkout content" not in text


@pytest.mark.asyncio
async def test_repository_without_commits_can_show_untracked_files(repo):
    unborn = repo / "unborn"
    unborn.mkdir()
    git(unborn, "init", "-q")
    (unborn / "new.txt").write_text("first content\n", encoding="utf-8")
    assert "+first content" in await get_workspace_diff(str(unborn))


@pytest.mark.asyncio
async def test_untracked_paths_are_literal_and_nul_delimited(repo):
    names = ["space file.txt", "中文.txt", "line\nfile.txt", "-option.txt", "$(command).txt"]
    for index, name in enumerate(names):
        (repo / name).write_text(f"literal content {index}\n", encoding="utf-8")
    text = await get_workspace_diff(str(repo))
    for index in range(len(names)):
        assert f"+literal content {index}" in text


@pytest.mark.asyncio
async def test_binary_and_mode_changes_keep_git_metadata(repo):
    (repo / "image.bin").write_bytes(b"\x00binary\x01content")
    (repo / "tracked.txt").chmod(0o755)
    text = await get_workspace_diff(str(repo))
    assert "Binary files" in text
    assert "old mode 100644" in text and "new mode 100755" in text


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="POSIX symlink behavior")
async def test_untracked_symlink_displays_link_target_without_following_it(repo):
    outside = repo.parent / "outside.txt"
    outside.write_text("outside payload\n", encoding="utf-8")
    (repo / "link.txt").symlink_to("../outside.txt")
    text = await get_workspace_diff(str(repo))
    assert "../outside.txt" in text and "outside payload" not in text


@pytest.mark.asyncio
async def test_inherited_repository_variables_do_not_select_another_repository(repo, monkeypatch):
    other = repo.parent / "other"
    other.mkdir()
    git(other, "init", "-q")
    (repo / "new.txt").write_text("real project content\n", encoding="utf-8")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git/index"))
    text = await get_workspace_diff(str(repo))
    assert "+real project content" in text


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="POSIX executable helper fixture")
async def test_repository_helpers_are_disabled_without_changing_git_state(repo, monkeypatch):
    (repo / ".gitattributes").write_text("*.txt filter=x=y diff=external\n", encoding="utf-8")
    git(repo, "add", ".gitattributes")
    git(repo, "commit", "-qm", "attributes")
    marker = repo.parent / "helper-ran"
    helper = repo.parent / "helper.sh"
    helper.write_text(
        f"#!/bin/sh\nprintf invoked > {shlex.quote(str(marker))}\nexit 1\n",
        encoding="utf-8",
    )
    helper.chmod(0o755)
    hooks = repo.parent / "hooks"
    hooks.mkdir()
    (hooks / "post-index-change").symlink_to(helper)
    for key in (
        "filter.x=y.clean", "filter.x=y.process",
        "diff.external.command", "diff.external.textconv", "core.fsmonitor",
    ):
        git(repo, "config", key, str(helper))
    git(repo, "config", "filter.x=y.required", "true")
    git(repo, "config", "core.hooksPath", str(hooks))
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", str(helper))
    monkeypatch.setenv("GIT_CONFIG", os.devnull)
    (repo / "tracked.txt").write_text("safe tracked content\n", encoding="utf-8")
    (repo / "new.txt").write_text("safe untracked content\n", encoding="utf-8")
    index = (repo / ".git/index").read_bytes()
    config = (repo / ".git/config").read_bytes()

    text = await get_workspace_diff(str(repo))

    assert "+safe tracked content" in text and "+safe untracked content" in text
    assert not marker.exists()
    assert (repo / ".git/index").read_bytes() == index
    assert (repo / ".git/config").read_bytes() == config


@pytest.mark.asyncio
async def test_non_repository_and_missing_workspace_have_distinct_errors(tmp_path):
    with pytest.raises(WorkspaceDiffError, match="Not inside a Git repository"):
        await get_workspace_diff(str(tmp_path))
    with pytest.raises(WorkspaceDiffError, match="workspace directory is unavailable"):
        await get_workspace_diff(str(tmp_path / "missing"))


@pytest.mark.asyncio
async def test_missing_git_is_reported(repo, monkeypatch):
    monkeypatch.setenv("PATH", str(repo / "no-executables"))
    with pytest.raises(WorkspaceDiffError, match="Git is not installed"):
        await get_workspace_diff(str(repo))


def python_git_process(monkeypatch, program: str):
    original = asyncio.create_subprocess_exec
    processes = []
    started = asyncio.Event()

    async def spawn(*args, **kwargs):
        process = await original(sys.executable, "-c", program, **kwargs)
        processes.append(process)
        started.set()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    return processes, started


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [0, 1])
async def test_diff_exit_codes_are_accepted(tmp_path, monkeypatch, code):
    processes, _ = python_git_process(monkeypatch, f"print('synthetic diff'); exit({code})")
    result = await workspace_diff._run_git(
        tmp_path, ("diff",), workspace_diff._git_environment(), accepted_codes=(0, 1),
    )
    assert result == (code, b"synthetic diff\n")
    assert processes[0].returncode == code


@pytest.mark.asyncio
async def test_unexpected_exit_code_preserves_the_error(tmp_path, monkeypatch):
    python_git_process(monkeypatch, "import sys; print('synthetic failure', file=sys.stderr); exit(2)")
    with pytest.raises(WorkspaceDiffError, match=r"git diff failed \(2\): synthetic failure"):
        await workspace_diff._run_git(
            tmp_path, ("diff",), workspace_diff._git_environment(), accepted_codes=(0, 1),
        )


@pytest.mark.asyncio
async def test_cancellation_reaps_only_the_query_process(tmp_path, monkeypatch):
    processes, started = python_git_process(monkeypatch, "import time; time.sleep(60)")
    task = asyncio.create_task(get_workspace_diff(str(tmp_path)))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    assert processes[0].returncode is not None


@pytest.mark.asyncio
async def test_timeout_reaps_the_query_process(tmp_path, monkeypatch):
    processes, _ = python_git_process(monkeypatch, "import time; time.sleep(60)")
    monkeypatch.setattr(workspace_diff, "DIFF_TIMEOUT_SECONDS", 0.1)
    with pytest.raises(WorkspaceDiffError, match="Timed out"):
        await asyncio.wait_for(get_workspace_diff(str(tmp_path)), 2)
    assert processes and processes[0].returncode is not None


@pytest.mark.asyncio
async def test_output_limit_reaps_the_process_without_hanging_on_full_pipes(tmp_path, monkeypatch):
    processes, _ = python_git_process(
        monkeypatch,
        "import sys, time; sys.stdout.write('x' * 131072); sys.stdout.flush(); time.sleep(60)",
    )
    with pytest.raises(WorkspaceDiffError, match="too large"):
        await asyncio.wait_for(workspace_diff._run_git(
            tmp_path, ("diff",), workspace_diff._git_environment(), output_limit=1024,
        ), 2)
    assert processes[0].returncode is not None


@pytest.mark.asyncio
async def test_summary_reports_statuses_counts_and_untracked_files(repo):
    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (repo / "deleted.txt").write_text("gone\nsecond\n", encoding="utf-8")
    git(repo, "add", ".gitignore", "deleted.txt")
    git(repo, "commit", "-qm", "second")
    (repo / "tracked.txt").write_text("one\ntwo\n", encoding="utf-8")
    (repo / "deleted.txt").unlink()
    (repo / "binary.dat").write_bytes(b"x\0y")
    (repo / "new 文件.txt").write_text("a\nb\nc", encoding="utf-8")
    (repo / "ignored.txt").write_text("ignored\n", encoding="utf-8")
    (repo / "staged.txt").write_text("staged\n", encoding="utf-8")
    git(repo, "add", "staged.txt")

    summary = await get_workspace_diff_summary(str(repo))
    by_path = {item.path: item for item in summary}

    assert by_path["tracked.txt"].status == "M"
    assert (by_path["tracked.txt"].additions, by_path["tracked.txt"].deletions) == (2, 1)
    assert by_path["deleted.txt"].status == "D"
    assert (by_path["deleted.txt"].additions, by_path["deleted.txt"].deletions) == (0, 2)
    assert by_path["binary.dat"].status == "A" and by_path["binary.dat"].binary is True
    assert by_path["new 文件.txt"].status == "A"
    assert by_path["new 文件.txt"].additions == 3
    assert by_path["new 文件.txt"].binary is False
    assert "ignored.txt" not in by_path
    assert "staged.txt" not in by_path
    statuses = [item.status for item in summary]
    assert statuses == sorted(statuses, key={"M": 0, "A": 1, "D": 2, "R": 3}.get)


@pytest.mark.asyncio
async def test_file_diff_returns_only_the_requested_path(repo):
    (repo / "second.txt").write_text("second\n", encoding="utf-8")
    git(repo, "add", "second.txt")
    git(repo, "commit", "-qm", "second")
    (repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
    (repo / "second.txt").write_text("changed too\n", encoding="utf-8")
    (repo / "new 文件.txt").write_text("first\n", encoding="utf-8")

    tracked = await get_workspace_file_diff(str(repo), "tracked.txt")
    assert "diff --git a/tracked.txt b/tracked.txt" in tracked
    assert "+changed" in tracked and "second.txt" not in tracked

    untracked = await get_workspace_file_diff(str(repo), "new 文件.txt")
    assert "new file mode 100644" in untracked and "+first" in untracked


@pytest.mark.asyncio
async def test_file_diff_rejects_paths_outside_the_repository(repo):
    (repo.parent / "outside.txt").write_text("outside\n", encoding="utf-8")

    with pytest.raises(WorkspaceDiffError, match="outside the workspace"):
        await get_workspace_file_diff(str(repo), "../outside.txt")
    with pytest.raises(WorkspaceDiffError, match="Invalid file path"):
        await get_workspace_file_diff(str(repo), "")
    with pytest.raises(WorkspaceDiffError, match="Invalid file path"):
        await get_workspace_file_diff(str(repo), ".")
    with pytest.raises(WorkspaceDiffError, match="Invalid file path"):
        await get_workspace_file_diff(str(repo), "a\0b")


@pytest.mark.asyncio
async def test_file_diff_reports_an_oversized_single_patch(repo, monkeypatch):
    monkeypatch.setattr(workspace_diff, "MAX_DIFF_LINES", 3)
    (repo / "tracked.txt").write_text("1\n2\n3\n4\n5\n", encoding="utf-8")

    with pytest.raises(WorkspaceDiffError, match="too large"):
        await get_workspace_file_diff(str(repo), "tracked.txt")


@pytest.mark.asyncio
async def test_commit_history_lists_newest_first_with_parents_and_refs(repo):
    (repo / "tracked.txt").write_text("second\n", encoding="utf-8")
    git(repo, "commit", "-qam", "second 提交")

    history = await get_commit_history(str(repo))

    assert [commit.subject for commit in history] == ["second 提交", "initial"]
    assert len(history[0].parents) == 1
    assert history[0].parents[0] == history[1].hash
    assert history[1].parents == ()
    assert history[0].author == "Test User"
    assert history[0].author_time > 0
    assert history[0].short_hash == history[0].hash[:len(history[0].short_hash)]
    assert "HEAD" in history[0].refs
    assert history[0].to_dict()["shortHash"] == history[0].short_hash
    assert history[0].to_dict()["parents"] == [history[1].hash]

    limited = await get_commit_history(str(repo), limit=1)
    assert len(limited) == 1
    assert limited[0].hash == history[0].hash


@pytest.mark.asyncio
async def test_commit_files_cover_child_and_root_commits(repo):
    (repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qam", "second")

    history = await get_commit_history(str(repo))
    second, root = history[0].hash, history[1].hash

    second_files = {item.path: item for item in await get_commit_files(str(repo), second)}
    assert set(second_files) == {"tracked.txt", "a.txt"}
    assert second_files["tracked.txt"].status == "M"
    assert (second_files["tracked.txt"].additions, second_files["tracked.txt"].deletions) == (1, 1)
    assert second_files["a.txt"].status == "A"
    assert (second_files["a.txt"].additions, second_files["a.txt"].deletions) == (1, 0)

    root_files = await get_commit_files(str(repo), root)
    assert [(item.path, item.status) for item in root_files] == [("tracked.txt", "A")]
    assert root_files[0].additions == 1 and root_files[0].deletions == 0

    second_diff = await get_commit_file_diff(str(repo), second, "a.txt")
    assert "diff --git a/a.txt b/a.txt" in second_diff
    assert "+one" in second_diff and "tracked.txt" not in second_diff
    root_diff = await get_commit_file_diff(str(repo), root, "tracked.txt")
    assert "+baseline" in root_diff


@pytest.mark.asyncio
async def test_commit_history_and_files_follow_merge_parents(repo):
    branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD").decode().strip()
    git(repo, "checkout", "-qb", "feature")
    (repo / "feature.txt").write_text("feature\n", encoding="utf-8")
    git(repo, "add", "feature.txt")
    git(repo, "commit", "-qm", "feature B")
    git(repo, "checkout", "-q", branch)
    git(repo, "merge", "-q", "--no-ff", "-m", "merge feature", "feature")

    history = await get_commit_history(str(repo))
    merge = history[0]
    assert merge.subject == "merge feature"
    assert len(merge.parents) == 2
    indexes = {commit.hash: index for index, commit in enumerate(history)}
    assert set(merge.parents) <= set(indexes)
    assert indexes[merge.hash] < indexes[merge.parents[0]]
    assert indexes[merge.hash] < indexes[merge.parents[1]]

    files = await get_commit_files(str(repo), merge.hash)
    assert [(item.path, item.status) for item in files] == [("feature.txt", "A")]
    diff = await get_commit_file_diff(str(repo), merge.hash, "feature.txt")
    assert "+feature" in diff


@pytest.mark.asyncio
async def test_commit_queries_validate_refs_and_paths(repo):
    with pytest.raises(WorkspaceDiffError, match="Invalid commit reference"):
        await get_commit_files(str(repo), "zzzz")
    with pytest.raises(WorkspaceDiffError, match="Invalid commit reference"):
        await get_commit_files(str(repo), "")
    with pytest.raises(WorkspaceDiffError, match="Invalid commit reference"):
        await get_commit_files(str(repo), "../main")
    with pytest.raises(WorkspaceDiffError, match="Unknown commit"):
        await get_commit_files(str(repo), "0" * 40)
    with pytest.raises(WorkspaceDiffError, match="workspace directory is unavailable"):
        await get_commit_history(str(repo / "missing"))

    history = await get_commit_history(str(repo))
    commit = history[0].hash
    with pytest.raises(WorkspaceDiffError, match="outside the workspace"):
        await get_commit_file_diff(str(repo), commit, "../outside.txt")
    with pytest.raises(WorkspaceDiffError, match="Invalid file path"):
        await get_commit_file_diff(str(repo), commit, "")


@pytest.mark.asyncio
async def test_commit_history_is_empty_before_the_first_commit(repo):
    git(repo, "checkout", "-q", "--orphan", "empty")
    git(repo, "rm", "-q", "-rf", ".")
    assert await get_commit_history(str(repo)) == []


@pytest.mark.asyncio
async def test_empty_tree_is_the_documented_git_object():
    assert EMPTY_TREE == "4b825dc642cb6eb9a060e54bf8d69288fbee4904"