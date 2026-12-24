"""Only durable history mutations publish collection notifications."""

from unittest.mock import Mock

import pytest

from siada.foundation import eval_observer
from siada.services.session_storage import SessionStorageError


@pytest.mark.asyncio
async def test_identified_admission_notifies_only_new_committed_messages(baseline, monkeypatch):
    store = baseline.session().openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    notify = Mock()
    monkeypatch.setattr(eval_observer, "notify", notify)
    item = {"role": "user", "content": "same"}
    await store.append_context_items([item], message_ids=["first"])
    await store.append_context_items([item], message_ids=["first"])
    await store.append_context_items([item], message_ids=["second"])
    assert notify.call_count == 2
    assert [call.kwargs["message_ids"] for call in notify.call_args_list] == [["first"], ["second"]]
    assert [call.kwargs["message_seq_start"] for call in notify.call_args_list] == [0, 1]
    assert await store.get_history_items() == [item, item]


@pytest.mark.asyncio
async def test_failed_admission_never_publishes_uncommitted_messages(baseline, monkeypatch):
    store = baseline.session().openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    notify = Mock()
    monkeypatch.setattr(eval_observer, "notify", notify)
    with monkeypatch.context() as patch:
        patch.setattr(store, "_update_metadata", Mock(side_effect=OSError("synthetic write failure")))
        with pytest.raises(OSError):
            await store.append_context_items([{"role": "user", "content": "uncommitted"}], message_ids=["failed"])
    notify.assert_not_called()
    assert await store.get_history_items() == []


@pytest.mark.asyncio
async def test_checkpoint_commit_marks_rewrite_but_compaction_and_failure_do_not(baseline, monkeypatch):
    store = baseline.session().openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    await store.append_context_items([{"role": "user", "content": "initial"}], message_ids=["initial"])
    saved = store.get_checkpoint_snapshot_sync()
    rewrite = Mock()
    monkeypatch.setattr(eval_observer, "session_rewritten", rewrite)
    version = store.get_context_snapshot_sync()["context_version"]
    await store.replace_context_items([{"role": "user", "content": "summary"}], expected_version=version)
    rewrite.assert_not_called()
    version = store.get_context_snapshot_sync()["context_version"]

    def fail():
        raise RuntimeError("synthetic project failure")

    with pytest.raises(RuntimeError):
        store.restore_checkpoint_sync(saved["history_items"], saved["context_snapshot"],
                                      expected_version=version, before_commit=fail)
    rewrite.assert_not_called()
    store.restore_checkpoint_sync(saved["history_items"], saved["context_snapshot"],
                                  expected_version=version, before_commit=lambda: None)
    rewrite.assert_called_once_with(store.session_id)
    assert await store.get_history_items() == saved["history_items"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["pop", "clear", "reset"])
async def test_legacy_history_rewrite_notifies_after_success(baseline, monkeypatch, operation):
    store = baseline.session().openai_session
    await store.add_items([{"role": "user", "content": "old"}])
    rewrite = Mock()
    monkeypatch.setattr(eval_observer, "session_rewritten", rewrite)
    if operation == "pop":
        assert await store.pop_item() == {"role": "user", "content": "old"}
    elif operation == "clear":
        await store.clear_session()
    else:
        await store.safe_reset_items([{"role": "user", "content": "new"}])
    rewrite.assert_called_once_with(store.session_id)