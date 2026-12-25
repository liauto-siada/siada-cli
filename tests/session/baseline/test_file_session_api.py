"""Exercise public FileSession boundaries across persisted storage formats."""

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from siada.services.file_session import FileSession
from siada.services.session_storage import ContextVersionConflict, SessionStorageError


@pytest.fixture(params=["legacy-json", "prepared-json", "unprepared-jsonl", "prepared-jsonl"])
def store(request, baseline):
    session = baseline.session().openai_session
    if request.param.startswith("prepared-"):
        session.migrate_legacy_context_sync(allow_history_only=True)
    if request.param.endswith("-jsonl"):
        session.migrate_to_jsonl_sync()
    return session


@pytest.fixture(params=["prepared-json", "jsonl"])
def prepared_store(request, baseline):
    session = baseline.session().openai_session
    session.migrate_legacy_context_sync(allow_history_only=True)
    if request.param == "jsonl":
        session.migrate_to_jsonl_sync()
    return session


def user(text):
    return {"role": "user", "content": text}


def persisted_files(store):
    return {
        path.name: path.read_bytes()
        for path in store.session_folder.iterdir()
        if path.suffix in {".json", ".jsonl"}
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [None, -1, 0, 1, 2, 20])
async def test_reader_limits_apply_after_filtering_and_view_selection(store, limit):
    history = [user("old task"), user("second turn")]
    context = [user("summary"), user("latest context")] if store.has_prepared_context else history
    store.add_items_sync(history)
    before = store.get_context_snapshot_sync() if store.has_prepared_context else None
    if before is not None:
        await store.replace_context_items(context, expected_version=before["context_version"])
    store.inject_items([user("append")], "source-a")
    store.inject_items([user("prepend")], "source-b", position="prepend")
    store = FileSession.from_file(store.history_file)

    full = store.get_history_items_sync()
    assert [item["content"] for item in full] == ["prepend", "old task", "second turn", "append"]
    assert [item["_injected_seq"] for item in (full[0], full[-1])] == [0, 3]
    routed = context + [full[0], full[-1]] if before is not None else full
    assert await store.get_effective_messages() == await store.get_runtime_items() == context
    readers = [(store.get_items, context), (store.get_all_items, routed), (store.get_history_items, full)]
    if before is not None:
        readers.append((store.get_context_items, context))
    for reader, items in readers:
        if limit == -1:
            with pytest.raises(ValueError, match="nonnegative"):
                await reader(limit=limit)
        else:
            expected = items if limit is None else items[-limit:] if limit else []
            assert await reader(limit=limit) == expected
    if limit == -1:
        with pytest.raises(ValueError, match="nonnegative"):
            store.get_history_items_sync(limit=limit, include_injected=False)
        with pytest.raises(ValueError, match="nonnegative"):
            await store.get_history_items(limit=limit, include_injected=False)
    else:
        expected = history if limit is None else history[-limit:] if limit else []
        assert store.get_history_items_sync(limit=limit, include_injected=False) == expected
        assert await store.get_history_items(limit=limit, include_injected=False) == expected


@pytest.mark.asyncio
async def test_empty_writes_are_noops_and_clear_resets_both_views(store):
    assert await store.get_items() == await store.get_all_items() == []
    assert await store.get_api_messages() == (None, -1)
    assert store.get_inject_info() is None
    assert store.native_item_count == 0
    if not store.has_prepared_context:
        assert await store.pop_item() is None
        with pytest.raises(SessionStorageError):
            await store.get_context_snapshot()
    before = persisted_files(store)
    callback = AsyncMock()
    store.on_items_added = callback
    await store.add_items([])
    store.add_items_sync([])
    store.inject_items([], "unused-source")
    assert persisted_files(store) == before
    callback.assert_not_awaited()

    await store.add_items([user("task")])
    callback.assert_awaited_once_with([user("task")])
    store.inject_items([user("pending")], "source")
    (store.session_folder / "api_messages.json").write_text(
        '{"api_messages": [{"role": "user", "content": "old snapshot"}], "last_index": 0}',
        encoding="utf-8",
    )
    snapshot_before_clear = store.get_context_snapshot_sync() if store.has_prepared_context else None
    await store.clear_session()
    await store.clear_session()
    assert await store.get_history_items() == await store.get_runtime_items() == []
    assert await store.get_all_items() == []
    assert await store.get_api_messages() == (None, -1)
    assert store.get_inject_info() is None
    assert store.native_item_count == 0 and store.last_signature == ""
    metadata = json.loads(store.metadata_file.read_bytes())
    assert metadata["message_count"] == 0
    if snapshot_before_clear is not None:
        snapshot = store.get_context_snapshot_sync()
        assert snapshot["routed_items"] == []
        assert snapshot["restore_generation"] == snapshot_before_clear.get("restore_generation", 0) + 2
    store.add_items_sync([user("fresh turn")])
    reopened = FileSession.from_file(store.history_file)
    assert await reopened.get_runtime_items() == await reopened.get_history_items() == [user("fresh turn")]
    assert reopened.native_item_count == 1


@pytest.mark.asyncio
async def test_history_event_snapshot_changes_only_when_history_changes(store):
    snapshot_id = store.history_snapshot_id()
    if store.history_file.suffix == ".json":
        assert snapshot_id is None
        assert store.read_history_events() is None
        return

    header, rows = store.read_history_events()
    assert header["snapshot_id"] == snapshot_id and rows == []
    assert store.read_history_events(known_snapshot_id=snapshot_id) is None
    store.add_items_sync([user("new turn")])
    header, rows = store.read_history_events(known_snapshot_id=snapshot_id)
    assert header["snapshot_id"] != snapshot_id
    row, = rows
    assert row["payload"] == user("new turn")
    store.inject_items([user("routing record")], "source", position="prepend")
    reopened = FileSession.from_file(store.history_file)
    _, rows = reopened.read_history_events(known_snapshot_id=header["snapshot_id"])
    original = next(event for event in rows if event["event_id"] == row["event_id"])
    assert original["seq"] == row["seq"]
    assert original["item_index"] == 1
    assert await reopened.get_history_items(include_injected=False) == [user("new turn")]


@pytest.mark.asyncio
async def test_injection_does_not_supply_the_session_title_and_clear_preserves_history(store):
    append = user("external task")
    prepend = user("older external task")
    store.inject_items([append], "source-a")
    store.inject_items([prepend], "source-b", position="prepend")
    assert append == user("external task") and prepend == user("older external task")
    assert store.native_item_count == 0
    assert store.get_inject_info() == ("source-a", "external task")
    assert json.loads(store.metadata_file.read_bytes()).get("first_user_message") is None
    history = await store.get_history_items()
    store.clear_inject_info()
    store.clear_inject_info()
    reopened = FileSession.from_file(store.history_file)
    assert reopened.get_inject_info() is None
    assert await reopened.get_history_items() == history
    assert await reopened.get_items() == []
    await reopened.add_items([user("first native task")])
    assert json.loads(reopened.metadata_file.read_bytes())["first_user_message"] == "first native task"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [b"[]", b"null", b"9", b'"snapshot"', b"\xff"])
async def test_api_snapshot_rejects_non_objects_and_invalid_utf8(baseline, payload):
    store = baseline.session().openai_session
    native = [user("legacy task")]
    store.add_items_sync(native)
    snapshot = store.session_folder / "api_messages.json"
    snapshot.write_bytes(payload)
    assert await store.get_api_messages() == (None, -1)
    assert await store.get_effective_messages() == native
    assert snapshot.read_bytes() == payload


@pytest.mark.asyncio
@pytest.mark.parametrize("index", ["not a number", {}, None, float("inf"), "0"])
async def test_api_snapshot_index_compatibility(baseline, index):
    store = baseline.session().openai_session
    history = [user("old"), user("unsent")]
    store.add_items_sync(history)
    summary = [user("summary")]
    snapshot = store.session_folder / "api_messages.json"
    snapshot.write_text(json.dumps({"api_messages": summary, "last_index": index}), encoding="utf-8")
    assert await store.get_api_messages() == (summary, 0 if index == "0" else -1)
    assert await store.get_effective_messages() == (summary + history[1:] if index == "0" else summary)


@pytest.mark.parametrize("payload", [b"null", b'{"source_session_id": 42}', b'{"source_session_id": ""}', b"{"])
def test_malformed_pending_marker_is_ignored_and_replaced(baseline, payload):
    store = baseline.session().openai_session
    marker = store.session_folder / "inject_info.json"
    marker.write_bytes(payload)
    assert store.get_inject_info() is None
    store.inject_items([user("pending")], "valid-source")
    assert FileSession.from_file(store.history_file).get_inject_info() == ("valid-source", "pending")


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["append", "clear"])
async def test_routing_marker_failure_rolls_back_the_entire_write(store, monkeypatch, operation):
    store.add_items_sync([user("original")])
    store.inject_items([user("previous notice")], "previous-source")
    before = persisted_files(store)
    marker = store.session_folder / "inject_info.json"
    if operation == "append":
        replace_file = os.replace
        failed = False

        def fail_marker(source, target):
            nonlocal failed
            if target == marker and not failed:
                failed = True
                raise OSError("synthetic marker failure")
            return replace_file(source, target)

        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", fail_marker)
            with pytest.raises(OSError, match="synthetic marker failure"):
                store.inject_items([user("new notice")], "new-source")
    else:
        unlink = Path.unlink

        def fail_marker(path, *args, **kwargs):
            if path == marker:
                raise OSError("synthetic marker failure")
            return unlink(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", fail_marker)
            with pytest.raises(OSError, match="synthetic marker failure"):
                await store.clear_session()
    reopened = FileSession.from_file(store.history_file)
    assert persisted_files(reopened) == before
    assert reopened.get_inject_info() == ("previous-source", "previous notice")
    store.inject_items([user("retry")], "new-source")
    assert reopened.get_inject_info() == ("new-source", "retry")


@pytest.mark.asyncio
async def test_admission_validation_and_retries_are_atomic_after_reopen(prepared_store):
    store = prepared_store
    snapshot = await store.get_context_snapshot()
    callback = AsyncMock()
    store.on_items_added = callback
    item = user("same content")
    before = persisted_files(store)
    for items, identities in [
        ([item], []), ([item], [""]), ([item], [1]),
        ([{**item, "_injected": True}], ["route"]), ([None], ["non-message"]),
    ]:
        with pytest.raises(ValueError, match="native messages"):
            await store.append_context_items(items, message_ids=identities)
    assert await store.append_context_items([], message_ids=[]) == []
    assert persisted_files(store) == before
    callback.assert_not_awaited()

    assert await store.append_context_items(
        [item, item, item], message_ids=["retry", "retry", "distinct"],
        expected_version=snapshot["context_version"],
        expected_restore_generation=snapshot.get("restore_generation", 0),
    ) == [item, item]
    callback.assert_awaited_once_with([item, item])
    reopened = FileSession.from_file(store.history_file)
    before = persisted_files(reopened)
    with pytest.raises(SessionStorageError, match="reused with different content"):
        reopened.append_context_items_sync(
            [user("would have been new"), user("collision")], message_ids=["new", "retry"],
        )
    with pytest.raises(ContextVersionConflict):
        await reopened.append_context_items([], message_ids=[], expected_version=snapshot["context_version"])
    assert persisted_files(reopened) == before
    assert await reopened.append_context_items([item], message_ids=["retry"]) == []
    assert await reopened.get_history_items() == await reopened.get_context_items() == [item, item]


@pytest.mark.asyncio
async def test_prepared_rewind_requires_fenced_checkpoint_and_can_retry(prepared_store):
    store = prepared_store
    store.add_items_sync([user("checkpoint task")])
    store.inject_items([user("checkpoint notice")], "source")
    saved = store.get_checkpoint_snapshot_sync()
    store.add_items_sync([user("later task")])
    before = persisted_files(store)
    with pytest.raises(SessionStorageError, match="checkpoint restore"):
        await store.pop_item()
    with pytest.raises(SessionStorageError, match="dual-view checkpoint"):
        await store.safe_reset_items([])
    assert persisted_files(store) == before
    current = store.get_context_snapshot_sync()
    project_commit = Mock()
    project_rollback = Mock()
    restore = {
        "history_items": saved["history_items"],
        "context_snapshot": saved["context_snapshot"],
        "history_records": saved.get("history_records"),
        "before_commit": project_commit,
        "rollback_project": project_rollback,
    }
    with pytest.raises(ContextVersionConflict):
        store.restore_checkpoint_sync(**restore, expected_version=saved["context_snapshot"]["context_version"])
    project_commit.assert_not_called()
    project_rollback.assert_not_called()
    project_commit.side_effect = OSError("synthetic project failure")
    with pytest.raises(OSError, match="synthetic project failure"):
        store.restore_checkpoint_sync(**restore, expected_version=current["context_version"])
    project_rollback.assert_called_once()
    reopened = FileSession.from_file(store.history_file)
    assert persisted_files(reopened) == before
    assert reopened.get_inject_info() is None
    project_commit.side_effect = None
    assert reopened.restore_checkpoint_sync(**restore, expected_version=current["context_version"]) == (
        current["context_version"] + 1
    )
    assert reopened.get_inject_info() == ("source", "checkpoint notice")
    assert await reopened.get_history_items() == saved["history_items"]
    with pytest.raises(ContextVersionConflict, match="restored during"):
        reopened.append_context_items_sync(
            [user("late write")], message_ids=["late"],
            expected_restore_generation=current.get("restore_generation", 0),
        )
