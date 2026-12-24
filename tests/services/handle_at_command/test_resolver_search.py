"""Recursive @ resolution must avoid ignored trees and preserve match priority."""

import asyncio
import os
import threading
from pathlib import Path

import pytest

from siada.services.handle_at_command import resolver as resolver_module
from siada.services.handle_at_command.exceptions import WorkspaceSecurityError
from siada.services.handle_at_command.models import ResolverContext
from siada.services.handle_at_command.resolver import PathResolver


def make_resolver(root: Path) -> PathResolver:
    return PathResolver(ResolverContext(workspace_directories=[str(root)], target_directory=str(root)))


def make_symlink(link: Path, target: Path | str, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError:
        pytest.skip("Symlinks are not available")


def test_ignore_patterns_accept_windows_separators(tmp_path):
    resolver = make_resolver(tmp_path)
    assert resolver.should_ignore_file(r".git\objects\index")[0]
    assert resolver.should_ignore_file(r"build\cache.py")[0]


@pytest.mark.asyncio
async def test_recursive_search_prunes_ignored_directories(tmp_path, monkeypatch):
    for name in ["node_modules", ".venv", ".git", "build", "dist"]:
        directory = tmp_path / name / "nested"
        directory.mkdir(parents=True)
        (directory / "target.py").write_text("ignored", encoding="utf-8")
    wanted = tmp_path / "src" / "nested" / "target.py"
    wanted.parent.mkdir(parents=True)
    wanted.write_text("wanted", encoding="utf-8")
    scanned = []
    original_scandir = os.scandir

    def tracked_scandir(path):
        scanned.append(os.fspath(path))
        return original_scandir(path)

    monkeypatch.setattr(os, "scandir", tracked_scandir)
    result = await make_resolver(tmp_path).resolve_path("@target.py")

    assert result.resolved_path == os.path.join("src", "nested", "target.py")
    assert all(not any(name in path.split(os.sep) for name in ["node_modules", ".venv", ".git", "build", "dist"])
               for path in scanned)


@pytest.mark.asyncio
async def test_recursive_search_preserves_exact_extension_and_prefix_priority(tmp_path):
    for name in ["a/target.py.extra", "b/target.py", "c/config.json", "nested/src/main.py"]:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture", encoding="utf-8")
    resolver = make_resolver(tmp_path)

    exact = await resolver.resolve_path("@target.py")
    extension = await resolver.resolve_path("@config")
    prefix = await resolver.resolve_path("@src/mai")

    assert exact.resolved_path == os.path.join("b", "target.py")
    assert extension.resolved_path == os.path.join("c", "config.json")
    assert prefix.resolved_path == os.path.join("nested", "src", "main.py")


@pytest.mark.asyncio
async def test_trailing_slash_reference_requires_a_directory(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "src").write_text("not a directory", encoding="utf-8")
    (tmp_path / "b" / "src").mkdir(parents=True)
    (tmp_path / "b" / "src" / "main.py").write_text("source", encoding="utf-8")

    result = await make_resolver(tmp_path).resolve_path("@src/")

    assert result.resolved_path == os.path.join("b", "src")
    assert (tmp_path / result.resolved_path).is_dir()


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["@alias/main.py", "@alias/main", "@alias/mai"])
async def test_explicit_recursive_path_follows_an_internal_symlink(tmp_path, query):
    (tmp_path / "nested").mkdir()
    (tmp_path / "source").mkdir()
    (tmp_path / "source" / "main.py").write_text("source", encoding="utf-8")
    make_symlink(tmp_path / "nested" / "alias", tmp_path / "source", directory=True)

    result = await make_resolver(tmp_path).resolve_path(query)

    assert result.resolved_path == os.path.join("source", "main.py")


@pytest.mark.asyncio
async def test_recursive_path_preserves_glob_component_matching(tmp_path):
    source = tmp_path / "nested" / "src" / "main.py"
    source.parent.mkdir(parents=True)
    source.write_text("source", encoding="utf-8")

    result = await make_resolver(tmp_path).resolve_path("@[s]rc/main.py")

    assert result.resolved_path == os.path.join("nested", "src", "main.py")


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [OSError, RuntimeError])
async def test_candidate_resolution_error_does_not_abort_fallback(tmp_path, monkeypatch, error_type):
    nested = tmp_path / "nested"
    nested.mkdir()
    candidate = nested / "target.py"
    candidate.write_text("unresolvable", encoding="utf-8")
    (nested / "target.py.backup").write_text("healthy fallback", encoding="utf-8")
    original_resolve = Path.resolve
    failed_candidates = []

    def fail_one_candidate(path, *args, **kwargs):
        if path == candidate:
            failed_candidates.append(path)
            raise error_type("Synthetic candidate resolution error")
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fail_one_candidate)
    result = await make_resolver(tmp_path).resolve_path("@target.py")

    assert failed_candidates
    assert result.resolved_path == os.path.join("nested", "target.py.backup")


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["target.py", "missing.py"])
async def test_looping_or_broken_candidate_does_not_abort_fallback(tmp_path, target):
    nested = tmp_path / "nested"
    nested.mkdir()
    make_symlink(nested / "target.py", target)
    (nested / "target.py.backup").write_text("healthy fallback", encoding="utf-8")

    result = await make_resolver(tmp_path).resolve_path("@target.py")

    assert result.resolved_path == os.path.join("nested", "target.py.backup")


@pytest.mark.asyncio
async def test_recursive_search_does_not_follow_outside_symlinks(tmp_path):
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    (outside / "secret.py").write_text("outside", encoding="utf-8")
    try:
        (workspace / "linked-dir").symlink_to(outside, target_is_directory=True)
        (workspace / "linked.py").symlink_to(outside / "secret.py")
        (workspace / "nested").mkdir()
        (workspace / "nested" / "secret.py").symlink_to(outside / "secret.py")
    except OSError:
        pytest.skip("Symlinks are not available")

    resolver = make_resolver(workspace)
    assert (await resolver.resolve_path("@secret.py")).resolved_path is None
    with pytest.raises(WorkspaceSecurityError):
        await resolver.resolve_path("@linked.py")


@pytest.mark.asyncio
async def test_recursive_search_does_not_return_symlinks_into_ignored_directories(tmp_path):
    ignored = tmp_path / "node_modules" / "secret.py"
    ignored.parent.mkdir()
    ignored.write_text("ignored", encoding="utf-8")
    nested = tmp_path / "nested"
    nested.mkdir()
    try:
        (nested / "linked.py").symlink_to(ignored)
    except OSError:
        pytest.skip("Symlinks are not available")

    assert (await make_resolver(tmp_path).resolve_path("@linked.py")).resolved_path is None


@pytest.mark.asyncio
@pytest.mark.parametrize("ignored", [False, True])
async def test_explicit_symlink_path_does_not_scan_disallowed_target(tmp_path, monkeypatch, ignored):
    workspace = tmp_path / "workspace"
    nested = workspace / "nested"
    nested.mkdir(parents=True)
    target = workspace / "node_modules" if ignored else tmp_path / "outside"
    target.mkdir()
    (target / "secret.py").write_text("disallowed", encoding="utf-8")
    make_symlink(nested / "alias", target, directory=True)
    original_scandir = os.scandir
    scanned = []

    def track_scandir(path):
        scanned.append(Path(path).resolve())
        return original_scandir(path)

    monkeypatch.setattr(os, "scandir", track_scandir)
    result = await make_resolver(workspace).resolve_path("@alias/secret.py")

    assert result.resolved_path is None
    assert all(target != path and target not in path.parents for path in scanned)


@pytest.mark.asyncio
async def test_recursive_search_does_not_walk_a_directory_symlink_cycle(tmp_path, monkeypatch):
    nested = tmp_path / "nested"
    nested.mkdir()
    make_symlink(nested / "alias", ".", directory=True)
    original_scandir = os.scandir
    scanned = []

    def bounded_scandir(path):
        scanned.append(path)
        assert len(scanned) <= 20
        return original_scandir(path)

    monkeypatch.setattr(os, "scandir", bounded_scandir)
    result = await make_resolver(tmp_path).resolve_path("@alias/alias/missing.py")

    assert result.resolved_path is None
    assert 1 <= len(scanned) <= 20


def test_cancelled_search_never_starts_directory_traversal(tmp_path, monkeypatch):
    stop_event = threading.Event()
    stop_event.set()
    scanned = []
    original_scandir = os.scandir

    def track_scandir(path):
        scanned.append(path)
        return original_scandir(path)

    monkeypatch.setattr(os, "scandir", track_scandir)
    result = make_resolver(tmp_path)._search_workspace(tmp_path, ["missing.py"], stop_event)

    assert result is None
    assert scanned == []


def test_cancellation_during_resolution_stops_before_scanning_path_tail(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "main.py").write_text("source", encoding="utf-8")
    resolver = make_resolver(tmp_path)
    stop_event = threading.Event()
    scanned = []
    original_resolve = Path.resolve
    original_scandir = os.scandir

    def cancel_on_source(path, *args, **kwargs):
        result = original_resolve(path, *args, **kwargs)
        if path == source:
            stop_event.set()
        return result

    def track_scandir(path):
        scanned.append(path)
        return original_scandir(path)

    monkeypatch.setattr(Path, "resolve", cancel_on_source)
    monkeypatch.setattr(os, "scandir", track_scandir)
    result = resolver._match_search_path(source, ("main.py",), tmp_path, stop_event, False)

    assert result is None
    assert scanned == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_timeout_and_cancellation_signal_the_search_worker(tmp_path, monkeypatch, cancel):
    resolver = make_resolver(tmp_path)
    started = threading.Event()
    stopped = threading.Event()

    def blocked_search(workspace_path, patterns, stop_event):
        started.set()
        if stop_event.wait(2):
            stopped.set()
        return None

    monkeypatch.setattr(resolver, "_search_workspace", blocked_search)
    monkeypatch.setattr(resolver_module, "_GLOB_SEARCH_TIMEOUT_SECONDS", 5.0)
    if not cancel:
        async def expire_after_start(awaitable, *, timeout):
            worker = asyncio.create_task(awaitable)
            assert await asyncio.to_thread(started.wait, 1)
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
            raise TimeoutError

        monkeypatch.setattr(resolver_module.asyncio, "wait_for", expire_after_start)
    task = asyncio.create_task(resolver.resolve_path("@missing.py"))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert (await task).resolved_path is None
        assert await asyncio.to_thread(stopped.wait, 1)
    finally:
        if not task.done():
            task.cancel()
