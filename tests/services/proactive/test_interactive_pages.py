"""Real notebook storage and page lifecycle with isolated model boundaries."""

import asyncio
import json
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio

from siada.services.proactive.db.database import SCHEMA_VERSION, initialize
from siada.services.proactive.db.journal_db import CloudJournalDBService
from siada.services.proactive.interactive_pages import (
    InteractivePages, PAGE_CSP, PageValidator, fingerprint, page_document,
)
from siada.services.proactive.models import ProactiveError
from siada.services.proactive.runtime import ProactiveRunRuntime
from siada.services.proactive.reviews import ReviewService
from siada.services.proactive.storage import ProactiveStorage
from siada.services.proactive.business_services.topics import TopicService


@pytest_asyncio.fixture
async def pages(tmp_path):
    runtime = ProactiveRunRuntime(ProactiveStorage(tmp_path))
    await runtime.initialize()
    runtime.start()
    decision = AsyncMock(return_value={"should_update": True, "reason": "A useful comparison."})

    async def model_code(workspace, data):
        source = data["application"]["sources"][0]["id"]
        (workspace / "index.html").write_text(
            f'<!doctype html><html><head><title>Explore</title></head><body>'
            f'<button data-source-id="{source}">依据</button>'
            '<button onclick="document.querySelector(\'#detail\').hidden=false">展开</button>'
            '<p id="detail" hidden>发生了变化</p></body></html>')
    generator = AsyncMock(side_effect=model_code)
    manager = InteractivePages(runtime, decision=decision, generator=generator)
    await runtime.call(manager.initialize)
    try:
        yield runtime, manager, decision, generator
    finally:
        await manager.close()
        await runtime.close()


def seed_topic(storage):
    entry = storage.create("entries", {"content": "先尝试阅读，后来使用提问。", "occurred_time": "2026-11-01 12:00:00"})
    topic = storage.create("topics", {"name": "阅读与理解"})
    storage.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": entry["id"]})
    storage.publish_file("topics", topic["id"], "content", "# 阅读与理解\n\n从阅读转向提问。")
    return topic["id"], entry["id"]


async def wait_for_page(manager, key, marker):
    async with asyncio.timeout(3):
        while marker not in json.dumps(manager.state.get(key, {}).get("page_data"), ensure_ascii=False):
            await asyncio.sleep(0.01)


async def wait_for_regeneration(runtime, manager, topic_id, status):
    async with asyncio.timeout(3):
        while (await runtime.call(manager.regeneration_status, topic_id))["status"] != status:
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_storage_modes_keep_page_caches_separate_and_recover_local_urls(pages, tmp_path):
    runtime, manager, _, _ = pages
    storage = runtime.storage
    topic_id, _ = await runtime.call(seed_topic, storage)
    await manager.refresh()
    row = await runtime.call(storage.get, "topics", topic_id)
    url = row["interactive_page_url"]
    version = url.split("/")[-2]
    local_cache = storage.root / "code/.snapshots.json"
    saved_cache = local_cache.read_bytes()
    cloud_runtime = ProactiveRunRuntime(ProactiveStorage(tmp_path, enable_cloud=True))
    cloud = InteractivePages(cloud_runtime)
    cloud.initialize()
    assert cloud.state == {}
    cloud.state[f"topic:{topic_id}"] = {}
    snapshot = manager.state[f"topic:{topic_id}"]["after"]
    assert cloud._workspace(f"topic:{topic_id}", snapshot).is_relative_to(storage.root / "code/cloud/theme")
    cloud._save_state()
    assert local_cache.read_bytes() == saved_cache

    local_cache.unlink()
    reopened = InteractivePages(runtime)
    await runtime.call(reopened.initialize)
    html, _, _ = await runtime.call(reopened.asset, "topic", topic_id, version, "index.html")
    assert b"<title>Explore</title>" in html
    folder = storage.root / reopened.state[f"topic:{topic_id}"]["folder"]
    (folder / "versions" / version / "index.html").unlink()
    await runtime.call(reopened.initialize)
    repaired = await runtime.call(storage.get, "topics", topic_id)
    assert not repaired["has_interactive_page"]
    assert repaired["interactive_page_url"] is None


@pytest.mark.asyncio
async def test_explicit_regeneration_uses_latest_text_even_when_decision_declines(pages):
    runtime, manager, decision, generator = pages
    topic_id, _ = await runtime.call(seed_topic, runtime.storage)
    decision.return_value = {"should_update": False, "reason": "Text is sufficient."}
    await manager.refresh()
    generator.assert_not_awaited()
    await runtime.call(runtime.storage.publish_file, "topics", topic_id, "content", "Latest saved body")
    await manager.refresh()
    receipt = await runtime.call(manager.request_regeneration, topic_id)
    duplicate = await runtime.call(manager.request_regeneration, topic_id)
    assert duplicate == receipt
    manager.start()
    await wait_for_regeneration(runtime, manager, topic_id, "succeeded")
    generator.assert_awaited_once()
    assert generator.call_args.args[1]["application"]["content"] == "Latest saved body"
    assert decision.await_count == 2
    original_url = (await runtime.call(runtime.storage.get, "topics", topic_id))["interactive_page_url"]
    await runtime.call(manager.request_regeneration, topic_id)
    await wait_for_regeneration(runtime, manager, topic_id, "succeeded")
    assert generator.await_count == 2
    assert (await runtime.call(runtime.storage.get, "topics", topic_id))["interactive_page_url"] != original_url


@pytest.mark.asyncio
async def test_explicit_regeneration_failure_retains_previous_page_and_can_retry(pages):
    runtime, manager, _, generator = pages
    topic_id, _ = await runtime.call(seed_topic, runtime.storage)
    await manager.refresh()
    original = await runtime.call(runtime.storage.get, "topics", topic_id)
    model_code = generator.side_effect
    generator.side_effect = RuntimeError("Generation failed")
    manager.start()
    await runtime.call(manager.request_regeneration, topic_id)
    await wait_for_regeneration(runtime, manager, topic_id, "failed")
    current = await runtime.call(runtime.storage.get, "topics", topic_id)
    assert current["interactive_page_url"] == original["interactive_page_url"]
    assert current["has_interactive_page"]
    generator.side_effect = model_code
    await runtime.call(manager.request_regeneration, topic_id)
    await wait_for_regeneration(runtime, manager, topic_id, "succeeded")
    assert (await runtime.call(runtime.storage.get, "topics", topic_id))["interactive_page_url"] != original["interactive_page_url"]


@pytest.mark.asyncio
async def test_explicit_regeneration_survives_reload_and_rejects_missing_body(pages):
    runtime, manager, decision, generator = pages
    empty = await runtime.call(runtime.storage.create, "topics", {"name": "Empty"})
    with pytest.raises(ProactiveError, match="请先保存"):
        await runtime.call(manager.request_regeneration, empty["id"])
    with pytest.raises(ProactiveError):
        await runtime.call(manager.request_regeneration, 999)
    topic_id, _ = await runtime.call(seed_topic, runtime.storage)
    await runtime.call(manager.request_regeneration, topic_id)
    manager.state[f"topic:{topic_id}"]["regeneration"]["status"] = "running"
    await runtime.call(manager._save_state)
    restored = InteractivePages(runtime, decision=decision, generator=generator)
    await runtime.call(restored.initialize)
    assert (await runtime.call(restored.regeneration_status, topic_id))["status"] == "queued"
    try:
        restored.start()
        await wait_for_regeneration(runtime, restored, topic_id, "succeeded")
        decision.assert_not_awaited()
    finally:
        await restored.close()


@pytest.mark.asyncio
async def test_explicit_request_cancels_automatic_decision_and_uses_newest_commit(pages):
    runtime, manager, decision, generator = pages
    topic_id, _ = await runtime.call(seed_topic, runtime.storage)
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def decline(data):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    decision.side_effect = decline
    manager.start()
    await asyncio.wait_for(started.wait(), 3)
    await runtime.call(manager.request_regeneration, topic_id)
    await runtime.call(runtime.storage.publish_file, "topics", topic_id, "content", "Latest commit")
    await wait_for_regeneration(runtime, manager, topic_id, "succeeded")
    assert cancelled.is_set()
    assert generator.call_args.args[1]["application"]["content"] == "Latest commit"


@pytest.mark.asyncio
async def test_edit_during_explicit_generation_cancels_old_build_and_keeps_request(pages):
    runtime, manager, decision, generator = pages
    topic_id, _ = await runtime.call(seed_topic, runtime.storage)
    decision.return_value = {"should_update": False, "reason": "Use prose."}
    await manager.refresh()
    started, cancelled = asyncio.Event(), asyncio.Event()
    builds, contents = [], []
    original = generator.side_effect

    async def delayed(workspace, data):
        contents.append(data["application"]["content"])
        if not started.is_set():
            builds.append(workspace)
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
        assert cancelled.is_set()
        assert not builds[0].exists()
        await original(workspace, data)

    generator.side_effect = delayed
    receipt = await runtime.call(manager.request_regeneration, topic_id)
    manager.start()
    await asyncio.wait_for(started.wait(), 3)
    await runtime.call(runtime.storage.publish_file, "topics", topic_id, "content", "Newest edit")
    await wait_for_regeneration(runtime, manager, topic_id, "succeeded")
    assert contents == ["# 阅读与理解\n\n从阅读转向提问。", "Newest edit"]
    assert (await runtime.call(manager.regeneration_status, topic_id))["request_id"] == receipt["request_id"]
    assert decision.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["topic", "review"])
async def test_committed_update_cancels_generation_before_starting_latest_page(pages, kind):
    runtime, manager, decision, generator = pages
    topic_id, entry_id = await runtime.call(seed_topic, runtime.storage)
    review_values = {"review_type": "daily", "start_date": "2026-11-01", "end_date": "2026-11-01",
                     "content": "# 阅读\n\n初始回顾"}
    if kind == "review":
        review = await runtime.call(runtime.storage.save_review, review_values, [entry_id])
        object_id = review["id"]
    else:
        object_id = topic_id
    key = f"{kind}:{object_id}"
    original = generator.side_effect
    started, cancelled, replacement = asyncio.Event(), asyncio.Event(), asyncio.Event()
    old_build = []
    trace = []
    decision.side_effect = lambda data: {"should_update": data["after"]["type"] == kind, "reason": "Useful."}

    async def delayed(workspace, data):
        if not started.is_set():
            old_build.append(workspace)
            (workspace / "partial.js").write_text("// incomplete candidate")
            trace.append("old-start")
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                trace.append("old-cancel")
                cancelled.set()
                raise
        else:
            assert cancelled.is_set()
            assert not old_build[0].exists()
            trace.append("new-start")
            await original(workspace, data)
            replacement.set()

    generator.side_effect = delayed
    manager.start()
    await asyncio.wait_for(started.wait(), 3)
    if kind == "review":
        review_values["content"] = "# 阅读\n\n最新回顾"
        await runtime.call(runtime.storage.save_review, review_values, [entry_id])
        marker = "最新回顾"
    else:
        await runtime.call(runtime.storage.publish_file, "topics", object_id, "content", "最新主题")
        marker = "最新主题"
    await asyncio.wait_for(replacement.wait(), 3)
    await wait_for_page(manager, key, marker)
    assert trace == ["old-start", "old-cancel", "new-start"]
    assert "error" not in manager.state[key]
    assert generator.await_count == 2


@pytest.mark.asyncio
async def test_update_cancels_obsolete_decision_before_any_old_code_generation(pages):
    runtime, manager, decision, generator = pages
    topic_id, _ = await runtime.call(seed_topic, runtime.storage)
    started, cancelled = asyncio.Event(), asyncio.Event()
    trace = []

    async def delayed(data):
        if not started.is_set():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
        assert cancelled.is_set()
        trace.append(data["after"]["content"])
        return {"should_update": True, "reason": "Useful."}

    decision.side_effect = delayed
    manager.start()
    await asyncio.wait_for(started.wait(), 3)
    await runtime.call(runtime.storage.publish_file, "topics", topic_id, "content", "新的判断依据")
    await wait_for_page(manager, f"topic:{topic_id}", "新的判断依据")
    assert trace == ["新的判断依据"]
    generator.assert_awaited_once()


@pytest.mark.asyncio
async def test_updates_during_cancel_cleanup_coalesce_to_latest_committed_data(pages):
    runtime, manager, _, generator = pages
    topic_id, _ = await runtime.call(seed_topic, runtime.storage)
    started, cancelled, allow_cleanup = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = generator.side_effect
    contents = []

    async def delayed(workspace, data):
        contents.append(data["application"]["content"])
        if len(contents) == 1:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                await allow_cleanup.wait()
                raise
        await original(workspace, data)

    generator.side_effect = delayed
    manager.start()
    await asyncio.wait_for(started.wait(), 3)
    await runtime.call(runtime.storage.publish_file, "topics", topic_id, "content", "中间变化")
    await asyncio.wait_for(cancelled.wait(), 3)
    await runtime.call(runtime.storage.publish_file, "topics", topic_id, "content", "最后变化")
    allow_cleanup.set()
    await wait_for_page(manager, f"topic:{topic_id}", "最后变化")
    assert contents == ["# 阅读与理解\n\n从阅读转向提问。", "最后变化"]


@pytest.mark.asyncio
async def test_incomplete_production_waits_for_final_publication_before_cancelling(pages, monkeypatch):
    runtime, manager, _, generator = pages
    topic_id, _ = await runtime.call(seed_topic, runtime.storage)
    started, cancelled = asyncio.Event(), asyncio.Event()
    incomplete = threading.Event()
    original_generator, original_snapshots = generator.side_effect, manager.snapshots

    def snapshots():
        result = original_snapshots()
        if result is None:
            incomplete.set()
        return result

    async def delayed(workspace, data):
        if not started.is_set():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
        await original_generator(workspace, data)

    monkeypatch.setattr(manager, "snapshots", snapshots)
    generator.side_effect = delayed
    manager.start()
    await asyncio.wait_for(started.wait(), 3)
    await runtime.call(runtime.storage.begin_production)
    try:
        await runtime.call(runtime.storage.publish_file, "topics", topic_id, "content", "生产完成后的内容")
        manager.wake()
        assert await asyncio.to_thread(incomplete.wait, 3)
        assert not cancelled.is_set()
    finally:
        await runtime.call(runtime.storage.end_production)
    await wait_for_page(manager, f"topic:{topic_id}", "生产完成后的内容")
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_unrelated_update_keeps_valid_generation_and_refreshes_pending_application(pages):
    runtime, manager, _, generator = pages
    topic_id, _ = await runtime.call(seed_topic, runtime.storage)

    def seed_second():
        entry_id = runtime.storage.create("entries", {"content": "另一条记录"})["id"]
        topic = runtime.storage.create("topics", {"name": "另一个主题"})
        runtime.storage.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": entry_id})
        runtime.storage.publish_file("topics", topic["id"], "content", "旧的待处理内容")
        return topic["id"]

    second_id = await runtime.call(seed_second)
    started, proceed, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = generator.side_effect
    contents = []

    async def delayed(workspace, data):
        contents.append(data["application"]["content"])
        if data["application"]["id"] == topic_id:
            started.set()
            try:
                await proceed.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
        await original(workspace, data)

    generator.side_effect = delayed
    manager.start()
    await asyncio.wait_for(started.wait(), 3)
    await runtime.call(runtime.storage.publish_file, "topics", second_id, "content", "最新待处理内容")
    proceed.set()
    await wait_for_page(manager, f"topic:{second_id}", "最新待处理内容")
    assert not cancelled.is_set()
    assert contents == ["# 阅读与理解\n\n从阅读转向提问。", "最新待处理内容"]


@pytest.mark.asyncio
async def test_topic_deletion_cancels_generation_and_removes_owned_directory(pages):
    runtime, manager, _, generator = pages
    topic_id, entry_id = await runtime.call(seed_topic, runtime.storage)
    started, cancelled = asyncio.Event(), asyncio.Event()
    builds = []

    async def delayed(workspace, data):
        builds.append(workspace)
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    generator.side_effect = delayed
    manager.start()
    await asyncio.wait_for(started.wait(), 3)
    await runtime.call(runtime.storage.delete, "topics", topic_id)
    await asyncio.wait_for(cancelled.wait(), 3)
    async with asyncio.timeout(3):
        while builds[0].parent.exists():
            await asyncio.sleep(0.01)
    assert (await runtime.call(runtime.storage.get, "entries", entry_id))["id"] == entry_id
    assert f"topic:{topic_id}" not in manager.state
    generator.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_awaits_cancelled_generation_and_cleans_candidate_and_waiters(pages):
    _, manager, _, generator = pages
    await manager.runtime.call(seed_topic, manager.storage)
    started, cancelled = asyncio.Event(), asyncio.Event()
    builds = []

    async def delayed(workspace, data):
        builds.append(workspace)
        (workspace / "partial.js").write_text("// incomplete")
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    generator.side_effect = delayed
    manager.start()
    await asyncio.wait_for(started.wait(), 3)
    await asyncio.wait_for(manager.close(), 3)
    assert cancelled.is_set() and not builds[0].exists()
    assert not any(task.get_name().startswith("journal-page-") for task in asyncio.all_tasks()
                   if not task.done())


@pytest.mark.asyncio
async def test_replacement_keeps_published_page_until_latest_generation_finishes(pages):
    runtime, manager, _, generator = pages
    topic_id, _ = await runtime.call(seed_topic, runtime.storage)
    await manager.refresh()
    saved = await runtime.call(runtime.storage.get, "topics", topic_id)
    old_started, cancelled, new_started, allow_new = (
        asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event())
    original = generator.side_effect

    async def delayed(workspace, data):
        if data["application"]["content"] == "旧的更新":
            old_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
        else:
            new_started.set()
            await allow_new.wait()
            await original(workspace, data)

    generator.side_effect = delayed
    manager.start()
    await runtime.call(runtime.storage.publish_file, "topics", topic_id, "content", "旧的更新")
    await asyncio.wait_for(old_started.wait(), 3)
    await runtime.call(runtime.storage.publish_file, "topics", topic_id, "content", "有效的新更新")
    await asyncio.wait_for(new_started.wait(), 3)
    assert cancelled.is_set()
    during = await runtime.call(runtime.storage.get, "topics", topic_id)
    assert during["has_interactive_page"] and during["interactive_page_url"] == saved["interactive_page_url"]
    allow_new.set()
    await wait_for_page(manager, f"topic:{topic_id}", "有效的新更新")
    after = await runtime.call(runtime.storage.get, "topics", topic_id)
    assert after["interactive_page_url"] != saved["interactive_page_url"]


@pytest.mark.asyncio
async def test_cancel_during_admitted_directory_creation_waits_for_storage_cleanup(pages, monkeypatch):
    runtime, manager, _, generator = pages
    await runtime.call(seed_topic, runtime.storage)
    creating, allow_creation = threading.Event(), threading.Event()
    original = runtime.storage.files.directory
    builds = []

    def delayed(path):
        if ".build-" in str(path):
            creating.set()
            assert allow_creation.wait(3), "Directory creation was not released"
            folder = original(path)
            builds.append(folder)
            return folder
        return original(path)

    monkeypatch.setattr(runtime.storage.files, "directory", delayed)
    manager.start()
    closer = None
    try:
        assert await asyncio.to_thread(creating.wait, 3)
        closer = asyncio.create_task(manager.close())
        await asyncio.sleep(0.01)
        assert not closer.done()
        allow_creation.set()
        await asyncio.wait_for(closer, 3)
        assert len(builds) == 1 and not builds[0].exists()
        generator.assert_not_awaited()
    finally:
        allow_creation.set()
        if closer is not None:
            await asyncio.gather(closer, return_exceptions=True)


@pytest.mark.asyncio
async def test_close_during_superseded_task_cleanup_does_not_restart_worker(pages):
    runtime, manager, _, generator = pages
    topic_id, _ = await runtime.call(seed_topic, runtime.storage)
    started, cancelling = asyncio.Event(), asyncio.Event()
    builds = []

    async def delayed(workspace, data):
        builds.append(workspace)
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelling.set()
            await asyncio.Event().wait()
            raise

    generator.side_effect = delayed
    manager.start()
    await asyncio.wait_for(started.wait(), 3)
    await runtime.call(runtime.storage.publish_file, "topics", topic_id, "content", "关闭期间的新内容")
    await asyncio.wait_for(cancelling.wait(), 3)
    await asyncio.wait_for(manager.close(), 3)
    assert manager._task.done() and not builds[0].exists()
    generator.assert_awaited_once()


@pytest.mark.asyncio
async def test_generation_default_fields_owned_folder_and_cached_decision(pages):
    runtime, manager, decision, generator = pages
    topic_id, entry_id = await runtime.call(seed_topic, runtime.storage)
    assert not (await runtime.call(runtime.storage.get, "topics", topic_id))["has_interactive_page"]
    await manager.refresh()
    topic = await runtime.call(runtime.storage.get, "topics", topic_id)
    assert topic["has_interactive_page"] is True
    key = f"topic:{topic_id}"
    assert manager.state[key]["folder"] == "code/theme/阅读与理解"
    content, media, sources = await runtime.call(manager.asset, "topic", topic_id, manager.state[key]["version"], "index.html")
    assert media == "text/html" and sources == [str(entry_id)] and "发生了变化".encode() in content
    await manager.refresh()
    decision.assert_awaited_once()
    generator.assert_awaited_once()
    cache = json.loads((runtime.storage.root / "code/.snapshots.json").read_text())
    assert cache[key]["before"] is None
    assert cache[key]["after"]["id"] == topic_id
    assert cache[key]["page_data"] == cache[key]["after"]
    reopened = InteractivePages(runtime)
    await runtime.call(reopened.initialize)
    assert reopened.state[key]["folder"] == manager.state[key]["folder"]


@pytest.mark.asyncio
async def test_failed_supplement_page_retains_input_across_restart_and_consumes_once(pages):
    runtime, manager, decision, generator = pages
    topic_id, _ = await runtime.call(seed_topic, runtime.storage)
    await manager.refresh()
    original = generator.side_effect
    await runtime.call(runtime.storage.queue_page_supplement, topic_id, "feedback-1", "增加筛选")
    generator.side_effect = RuntimeError("Synthetic model failure")
    await manager.refresh()
    key = f"topic:{topic_id}"
    assert manager.state[key]["supplements"][0]["content"] == "增加筛选"
    assert runtime.storage._page_supplements[key]
    # The cached unfinished request survives loss of the process-local handoff.
    runtime.storage._page_supplements.clear()
    reopened = InteractivePages(runtime, decision=decision, generator=generator)
    await runtime.call(reopened.initialize)
    generator.side_effect = original
    await reopened.refresh()
    assert generator.await_args.args[1]["supplements"] == [
        {"run_id": "feedback-1", "content": "增加筛选"}]
    assert "supplements" not in reopened.state[key]
    calls = decision.await_count
    await reopened.refresh()
    assert decision.await_count == calls


@pytest.mark.asyncio
async def test_new_supplement_cancels_old_page_work_without_topic_content_change(pages):
    runtime, manager, _, generator = pages
    topic_id, _ = await runtime.call(seed_topic, runtime.storage)
    await manager.refresh()
    original = generator.side_effect
    started, cancelled = asyncio.Event(), asyncio.Event()
    requests = []

    async def delayed(workspace, data):
        requests.append(data["supplements"])
        if len(requests) == 1:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
        assert cancelled.is_set()
        await original(workspace, data)

    generator.side_effect = delayed
    manager.start()
    await runtime.call(runtime.storage.queue_page_supplement, topic_id, "feedback-1", "增加筛选")
    await asyncio.wait_for(started.wait(), 3)
    await runtime.call(runtime.storage.queue_page_supplement, topic_id, "feedback-2", "改成按日期筛选")
    async with asyncio.timeout(3):
        while manager.state[f"topic:{topic_id}"].get("supplements"):
            await asyncio.sleep(0.01)
    assert requests == [
        [{"run_id": "feedback-1", "content": "增加筛选"}],
        [{"run_id": "feedback-1", "content": "增加筛选"},
         {"run_id": "feedback-2", "content": "改成按日期筛选"}],
    ]
    assert not runtime.storage._page_supplements


@pytest.mark.asyncio
async def test_rejected_supplement_is_acknowledged_without_repeating_decision(pages):
    runtime, manager, decision, generator = pages
    topic_id, _ = await runtime.call(seed_topic, runtime.storage)
    await manager.refresh()
    decision.return_value = {"should_update": False, "reason": "Already satisfied."}
    await runtime.call(runtime.storage.queue_page_supplement, topic_id, "feedback-1", "保留展开按钮")
    await manager.refresh()
    calls = decision.await_count
    await manager.refresh()
    assert decision.await_count == calls
    generator.assert_awaited_once()
    assert not runtime.storage._page_supplements


@pytest.mark.asyncio
async def test_rejected_update_preserves_page_and_compares_previous_data(pages):
    runtime, manager, decision, generator = pages
    topic_id, _ = await runtime.call(seed_topic, runtime.storage)
    await manager.refresh()
    before = await runtime.call(runtime.storage.get, "topics", topic_id)
    decision.return_value = {"should_update": False, "reason": "Only wording changed."}
    await runtime.call(runtime.storage.publish_file, "topics", topic_id, "content", "# 阅读与理解\n\n通过提问理解。")
    await manager.refresh()
    after = await runtime.call(runtime.storage.get, "topics", topic_id)
    assert after["interactive_page_url"] == before["interactive_page_url"] and after["has_interactive_page"]
    data = decision.await_args.args[0]
    assert data["before"]["content"] != data["after"]["content"]
    assert data["page_data"]["content"] == data["before"]["content"]
    generator.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_code_generation_preserves_data_and_previous_page(pages):
    runtime, manager, decision, generator = pages
    topic_id, _ = await runtime.call(seed_topic, runtime.storage)
    await manager.refresh()
    old = await runtime.call(runtime.storage.get, "topics", topic_id)
    generator.side_effect = RuntimeError("Synthetic model failure")
    await runtime.call(runtime.storage.publish_file, "topics", topic_id, "content", "新的认识")
    await manager.refresh()
    assert (await runtime.call(TopicService(runtime.storage).content, topic_id))["content"] == "新的认识"
    assert (await runtime.call(runtime.storage.get, "topics", topic_id))["interactive_page_url"] == old["interactive_page_url"]
    assert manager.state[f"topic:{topic_id}"]["error"] == "RuntimeError"
    assert not list((runtime.storage.root / "code/theme/阅读与理解").glob(".build-*"))


@pytest.mark.asyncio
async def test_late_generation_cannot_publish_over_new_application_data(pages):
    runtime, manager, _, generator = pages
    topic_id, _ = await runtime.call(seed_topic, runtime.storage)
    original = generator.side_effect

    async def delayed(workspace, data):
        await runtime.call(runtime.storage.publish_file, "topics", topic_id, "content", "生成期间的新内容")
        await original(workspace, data)
    generator.side_effect = delayed
    await manager.refresh()
    assert not (await runtime.call(runtime.storage.get, "topics", topic_id))["has_interactive_page"]
    generator.side_effect = original
    await manager.refresh()
    assert (await runtime.call(runtime.storage.get, "topics", topic_id))["has_interactive_page"]
    assert manager.state[f"topic:{topic_id}"]["page_data"]["content"] == "生成期间的新内容"


@pytest.mark.asyncio
async def test_post_commit_worker_observes_manual_edits_and_deletes_owned_code(pages):
    runtime, manager, decision, generator = pages
    topic_id, _ = await runtime.call(seed_topic, runtime.storage)
    manager.start()
    async with asyncio.timeout(3):
        while not (await runtime.call(runtime.storage.get, "topics", topic_id))["has_interactive_page"]:
            await asyncio.sleep(0.01)
    decision.return_value = {"should_update": False, "reason": "No useful change."}
    await runtime.call(runtime.storage.publish_file, "topics", topic_id, "content", "手动编辑之后")
    async with asyncio.timeout(3):
        while decision.await_count < 2:
            await asyncio.sleep(0.01)
    assert decision.await_args.args[0]["after"]["content"] == "手动编辑之后"
    folder = runtime.storage.root / manager.state[f"topic:{topic_id}"]["folder"]
    await runtime.call(runtime.storage.delete, "topics", topic_id)
    async with asyncio.timeout(3):
        while folder.exists() or f"topic:{topic_id}" in json.loads(
            (runtime.storage.root / "code/.snapshots.json").read_text()
        ):
            await asyncio.sleep(0.01)
    generator.assert_awaited_once()


@pytest.mark.asyncio
async def test_unlinked_source_and_path_escape_cannot_be_served(pages):
    runtime, manager, _, _ = pages
    topic_id, entry_id = await runtime.call(seed_topic, runtime.storage)
    await manager.refresh()
    version = manager.state[f"topic:{topic_id}"]["version"]
    for path in ("../index.html", ".page.json", "/index.html", "outside.py"):
        with pytest.raises(ProactiveError):
            await runtime.call(manager.asset, "topic", topic_id, version, path)
    relation = (await runtime.call(runtime.storage.list, "application_entry_relations"))[0]
    await runtime.call(runtime.storage.delete, "application_entry_relations", relation["id"])
    with pytest.raises(ProactiveError):
        await runtime.call(manager.asset, "topic", topic_id, version, "index.html")

@pytest.mark.asyncio
async def test_note_deletion_preserves_published_pages_and_cached_content_after_restart(pages):
    runtime, manager, decision, generator = pages
    topic_id, entry_id = await runtime.call(seed_topic, runtime.storage)
    prose = f"# 阅读\n\n原有认识。[来源](#journal/{entry_id})"
    daily = await runtime.call(runtime.storage.save_review, {
        "review_type": "daily", "start_date": "2026-11-01", "end_date": "2026-11-01",
        "content": prose,
    }, [entry_id])
    weekly = await runtime.call(runtime.storage.save_review, {
        "review_type": "weekly", "start_date": "2026-10-26", "end_date": "2026-11-01",
        "source_review_ids": [daily["id"]], "content": prose,
    }, [])
    monthly = await runtime.call(runtime.storage.save_review, {
        "review_type": "monthly", "start_date": "2026-11-01", "end_date": "2026-11-30",
        "source_review_ids": [weekly["id"]], "content": prose,
    }, [])
    await manager.refresh()
    applications = [("topic", topic_id)] + [("review", r["id"]) for r in (daily, weekly, monthly)]
    saved = {}
    for kind, object_id in applications:
        key = f"{kind}:{object_id}"
        table = "topics" if kind == "topic" else "reviews"
        row = await runtime.call(runtime.storage.get, table, object_id)
        asset = await runtime.call(manager.asset, kind, object_id, manager.state[key]["version"], "index.html")
        saved[key] = (row, asset, manager.state[key]["version"])
    calls = decision.await_count, generator.await_count
    await runtime.call(runtime.storage.delete, "entries", entry_id)
    # The page stays readable even before the background worker handles deletion.
    for kind, object_id in applications:
        row, asset, version = saved[f"{kind}:{object_id}"]
        assert await runtime.call(manager.asset, kind, object_id, version, "index.html") == asset
    await manager.refresh()
    assert (decision.await_count, generator.await_count) == calls
    restarted = InteractivePages(runtime, decision=decision, generator=generator)
    await runtime.call(restarted.initialize)
    await restarted.refresh()
    assert (decision.await_count, generator.await_count) == calls
    for kind, object_id in applications:
        key = f"{kind}:{object_id}"
        row, asset, version = saved[key]
        table = "topics" if kind == "topic" else "reviews"
        assert await runtime.call(runtime.storage.get, table, object_id) == row
        assert await runtime.call(restarted.asset, kind, object_id, version, "index.html") == asset
        assert restarted.state[key]["page_data"]["sources"][0]["id"] == entry_id


@pytest.mark.asyncio
async def test_review_date_folder_and_existing_page_survive_review_update(pages):
    runtime, manager, decision, generator = pages
    _, entry_id = await runtime.call(seed_topic, runtime.storage)
    values = {"review_type": "daily", "start_date": "2026-11-01", "end_date": "2026-11-01",
              "content": "# 阅读\n\n改变方法"}
    review = await runtime.call(runtime.storage.save_review, values, [entry_id])
    original_version = (await runtime.call(ReviewService(runtime.storage).detail, review["id"]))["row_version"]
    await manager.refresh()
    current = await runtime.call(runtime.storage.get, "reviews", review["id"])
    result = manager.automatic_review_status("daily", "2026-11-01")
    assert result["status"] == "succeeded" and result["version"] in current["interactive_page_url"]
    assert manager.state[f"review:{review['id']}"]["folder"] == "code/review/2026-11-01"
    assert (await runtime.call(ReviewService(runtime.storage).detail, review["id"]))["row_version"] == original_version
    decision.return_value = {"should_update": False, "reason": "Cosmetic."}
    values["content"] = "# 阅读\n\n更换阅读方式"
    await runtime.call(runtime.storage.save_review, values, [entry_id])
    await manager.refresh()
    saved = await runtime.call(runtime.storage.get, "reviews", review["id"])
    assert saved["has_interactive_page"] and saved["interactive_page_url"] == current["interactive_page_url"]
    assert manager.automatic_review_status("daily", "2026-11-01") is None


@pytest.mark.asyncio
async def test_automatic_review_failure_and_manual_retry(pages):
    runtime, manager, decision, generator = pages
    _, entry_id = await runtime.call(seed_topic, runtime.storage)
    values = {"review_type": "daily", "start_date": "2026-11-01", "end_date": "2026-11-01",
              "content": "# 阅读"}
    review = await runtime.call(runtime.storage.save_review, values, [entry_id])
    decision.side_effect = lambda data: {"should_update": data["after"]["type"] == "review", "reason": "Test"}
    generate = generator.side_effect
    generator.side_effect = RuntimeError("private failure detail")
    await manager.refresh()
    result = await runtime.call(manager.regeneration_status, review["id"], "review")
    assert result["status"] == "failed" and "private" not in result["error_message"]
    assert manager.automatic_review_status("weekly", "2026-11-01") is None
    generator.side_effect = generate
    await runtime.call(manager.request_regeneration, review["id"], "review")
    assert manager.automatic_review_status("daily", "2026-11-01") is None
    await manager.refresh()
    assert (await runtime.call(manager.regeneration_status, review["id"], "review"))["status"] == "succeeded"


def test_upgrade_v11_preserves_rows_and_rolls_back_on_failure(tmp_path, monkeypatch):
    from tests.services.proactive.legacy_runtime import sqlite_fixture

    storage = ProactiveStorage(tmp_path)
    storage.initialize()
    topic_id, entry_id = seed_topic(storage)
    with sqlite_fixture(storage) as db:
        for table in ("topics", "reviews"):
            db.execute(f"ALTER TABLE {table} DROP COLUMN has_interactive_page")
            db.execute(f"ALTER TABLE {table} DROP COLUMN interactive_page_url")
        db.execute("ALTER TABLE reviews DROP COLUMN source_review_ids")
        db.execute("PRAGMA user_version=11")
    connect = sqlite3.connect

    def failed_connection(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_authorizer(lambda action, name, *_: sqlite3.SQLITE_DENY
                          if action == sqlite3.SQLITE_ALTER_TABLE and name == "main" else sqlite3.SQLITE_OK)
        return db
    with monkeypatch.context() as patch:
        patch.setattr("siada.services.proactive.db.database.sqlite3.connect", failed_connection)
        with pytest.raises(sqlite3.DatabaseError):
            initialize(storage.path)
    with sqlite_fixture(storage, write=False) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 11
        assert "has_interactive_page" not in {r[1] for r in db.execute("PRAGMA table_info(topics)")}
    storage.initialize()
    storage.initialize()
    assert storage.get("topics", topic_id)["has_interactive_page"] is False
    assert storage.get("topics", topic_id)["interactive_page_url"] is None
    assert TopicService(storage).content(topic_id)["sourceIds"] == [str(entry_id)]
    with sqlite_fixture(storage, write=False) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


@pytest.mark.asyncio
async def test_new_model_calls_use_journal_system_prefix_and_existing_code_agent(tmp_path, monkeypatch):
    from agents import Runner
    from siada.agent_hub.coder.code_gen_agent import CodeGenAgent
    from siada.services.proactive.interactive_agent import decide_interactive_page, generate_interactive_page
    captured = []

    async def decision_run(agent, *args, **kwargs):
        captured.append(agent.instructions)
        return SimpleNamespace(final_output=SimpleNamespace(
            model_dump=lambda: {"should_update": True, "reason": "Useful"}))

    async def code_run(agent, *args, **kwargs):
        assert isinstance(agent, CodeGenAgent)
        captured.append(await agent.get_system_prompt(SimpleNamespace(context=kwargs["context"])))
        agent.configure_tools_for_context(kwargs["context"])
        assert not any(getattr(tool, "name", None) == "run_subtask" for tool in agent.tools)
    monkeypatch.setattr(Runner, "run", decision_run)
    monkeypatch.setattr(CodeGenAgent, "run", code_run)
    await decide_interactive_page({"work_dir": str(tmp_path), "before": None, "after": {}})
    await generate_interactive_page(tmp_path, {"application": {}})
    assert len(captured) == 2
    assert all(prompt.startswith("# Journal task\n") and prompt.count("# Journal task\n") == 1 for prompt in captured)


@pytest.mark.parametrize("url", [
    "https://example.org/reference",
    "http://example.org/reference",
    "/reference",
    "../reference",
])
def test_page_links_allow_web_navigation_and_preserve_source_controls(url):
    parser = PageValidator({"1"})
    parser.feed(f'<a href="{url}">Reference</a><a href="#journal/1">Source</a>')
    assert parser.references == {"1"}


@pytest.mark.parametrize("html", [
    '<a href="javascript:alert(1)">Reference</a>',
    '<a href="data:text/html,example">Reference</a>',
    '<script src="https://example.org/script.js"></script>',
    '<link rel="stylesheet" href="https://example.org/style.css">',
    '<a href="#journal/2">Unavailable source</a>',
])
def test_navigation_does_not_allow_executable_urls_remote_assets_or_invalid_sources(html):
    with pytest.raises(ValueError):
        PageValidator({"1"}).feed(html)


def test_host_bridge_is_injected_before_generated_script():
    raw = b'<html><head><script>window.boot=true</script></head><body></body></html>'
    wrapped = page_document(raw, "a" * 32, ["1"]).decode()
    assert wrapped.index("journal-page-error") < wrapped.index("window.boot")
    assert "sandbox allow-scripts" in PAGE_CSP and "connect-src 'none'" in PAGE_CSP


def test_cloud_reads_imported_url_and_maps_original_source_links(tmp_path, monkeypatch):
    storage = ProactiveStorage(tmp_path, enable_cloud=True)
    version = "a" * 32
    source_id = "de398d37-ceff-4d2b-8c68-b9cb38581962"
    folder = storage.files.directory(f"code/theme/Original/versions/{version}")
    (storage.root / "journal-cloud-source.json").write_text(json.dumps({"id": source_id}))
    (folder / ".page.json").write_text(json.dumps({"application": "topic:5", "sources": ["1", "2"]}))
    raw = '<html><head></head><body><button data-source-id="1">原记录</button></body></html>'
    (folder / "index.html").write_text(raw)
    url = f"/api/interactive-pages/topic/5/{version}/index.html"
    linked = [42]

    def request(method, path, body):
        if method == "GET":
            query = parse_qs(urlsplit(path).query)
            assert query["sourceId"] == [source_id]
            return {"ids": {"5": 20} if query["kind"] == ["topic"] else {"1": 42}}
        if body["resultMode"] == "one":
            return {"row": {"id": 20, "has_interactive_page": True, "interactive_page_url": url}
                    if body["params"] == [20, url] else None}
        if body["resultMode"] == "scalar":
            return {"value": url if body["params"] == [20] else None}
        return {"rows": [{"entry_id": id} for id in linked]}

    monkeypatch.setattr(storage, "_open_journal_db", lambda: CloudJournalDBService(request))
    pages = InteractivePages(ProactiveRunRuntime(storage))
    assert pages._has_imported_page("topic:20")
    assert not pages._has_imported_page("topic:30")
    data, _, sources = pages.asset("topic", 5, version, "index.html")
    assert data.decode() == raw
    assert sources == {"1": "42"}
    assert 'Object.entries({"1": "42"})' in page_document(data, version, sources).decode()
    linked.clear()
    with pytest.raises(ProactiveError, match="sources changed"):
        pages.asset("topic", 5, version, "index.html")


@pytest.mark.asyncio
async def test_imported_page_is_kept_on_first_cloud_scan_and_evaluated_after_edit(tmp_path, monkeypatch):
    storage = ProactiveStorage(tmp_path, enable_cloud=True)
    runtime = ProactiveRunRuntime(storage)
    await runtime.initialize()
    runtime.start()
    decision = AsyncMock(return_value={"should_update": False, "reason": "Keep existing page."})
    pages = InteractivePages(runtime, decision=decision)
    key = "topic:20"
    current = {key: {"content": "Imported", "sources": []}}
    monkeypatch.setattr(pages, "snapshots", lambda: current)
    monkeypatch.setattr(pages, "_has_imported_page", lambda page: page == key)
    try:
        pages.initialize()
        await pages.refresh()
        decision.assert_not_called()
        assert pages.state[key]["after"] == current[key]
        current[key] = {"content": "Edited", "sources": []}
        await pages.refresh()
        decision.assert_awaited_once()
    finally:
        await runtime.close()


def test_cloud_publication_writes_both_fields_with_local_route(tmp_path, monkeypatch):
    storage = ProactiveStorage(tmp_path, enable_cloud=True)
    pages = InteractivePages(ProactiveRunRuntime(storage))
    snapshot = {"sources": [{"id": 42}]}
    key = "topic:20"
    pages.state[key] = {}
    monkeypatch.setattr(pages, "snapshots", lambda: {key: snapshot})
    calls = []

    def request(method, path, body):
        calls.append((method, path, body))
        return {"affectedRows": 1}

    monkeypatch.setattr(storage, "_open_journal_db", lambda: CloudJournalDBService(request))
    folder = storage.files.directory("code/cloud/theme/Topic")
    staging = storage.files.directory("tmp/page")
    (staging / "index.html").write_text("<html><head></head><body>Generated</body></html>")
    version = "a" * 32
    assert pages._publish(key, snapshot, fingerprint(snapshot), folder, staging, version)
    method, path, body = calls[0]
    assert (method, path, body["resultMode"]) == ("POST", "/execute", "write")
    assert "SET has_interactive_page=1,interactive_page_url=?" in body["sql"]
    assert body["params"] == [f"/api/interactive-pages/topic/20/{version}/index.html", 20]
    assert (folder / "versions" / version / "index.html").is_file()


def test_missing_local_interactive_page_is_masked_in_review_and_topic_reads(tmp_path):
    from siada.services.proactive.business_services.topics import TopicService
    from siada.services.proactive.reviews import ReviewService

    storage = ProactiveStorage(tmp_path)
    storage.initialize()
    pages = InteractivePages(ProactiveRunRuntime(storage))
    pages.initialize()

    entry = storage.create("entries", {
        "content": "Windows first install note",
        "occurred_time": "2026-12-24 09:00:00",
    })
    version = "b" * 32
    review_url = f"/api/interactive-pages/review/1/{version}/index.html"
    topic_url = f"/api/interactive-pages/topic/1/{version}/index.html"

    review_id = storage.save_review(
        {
            "review_type": "daily",
            "start_date": "2026-12-24",
            "end_date": "2026-12-24",
            "content": f"## 今日回顾\n\n记录了首次安装验证 [source](#journal/{entry['id']})。",
            "has_interactive_page": True,
            "interactive_page_url": review_url,
        },
        [entry["id"]],
    )["id"]
    with storage.transaction() as db:
        topic_id = storage._insert(db, "topics", {
            "name": "Windows 验证",
            "has_interactive_page": True,
            "interactive_page_url": topic_url,
        })["id"]
    storage.publish_file("topics", topic_id, "content", "# Windows 验证\n\n正文内容。")

    assert not pages.has_local_page("review", review_id, review_url)
    assert not pages.has_local_page("topic", topic_id, topic_url)

    reviews = ReviewService(storage, has_local_page=pages.has_local_page)
    topics = TopicService(storage, has_local_page=pages.has_local_page)

    daily = reviews.daily_detail("2026-12-24")["review"]
    assert daily["has_interactive_page"] is False
    assert daily["interactive_page_url"] is None

    reading = topics.reading(topic_id, "auto", include_tags=False)
    assert reading["topic"]["has_interactive_page"] is False
    assert reading["topic"]["interactive_page_url"] is None
    assert "正文内容" in reading["content"]

    # Database rows remain untouched so other machines' interactive pages are preserved.
    assert storage.get("reviews", review_id)["has_interactive_page"] is True
    assert storage.get("topics", topic_id)["has_interactive_page"] is True