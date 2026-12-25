"""Exercise JSONL through the normal durable session interfaces."""

import asyncio
import json
import threading
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from siada.services import session_jsonl
from siada.services.compaction_event import CompactionEvent, wait_for_compaction_write
from siada.services.file_session import FileSession
from siada.services.goal import goal_storage
from siada.services.goal.models import Goal
from siada.services.session_management import SessionManager
from siada.services.session_storage import SessionStorageError
from siada.entrypoint.interaction.controller_ui import ControllerUI
from siada.session.session_manager import RunningSessionManager
from siada.support.history_display import format_history_snapshot
from siada.support.resume_service import ResumeService
from siada.support.session_restore import restore_into_fresh_session
from siada.support.slash_commands import SlashCommands
from siada.utils import DirectoryUtils


def test_normal_new_session_starts_directly_in_jsonl(baseline):
    config = baseline.session("configuration").siada_config
    session = RunningSessionManager.create_session(config, session_id="new-jsonl")
    folder = Path(DirectoryUtils.get_global_sessions_dir(config.workspace)) / session.session_id
    assert not folder.exists()

    store = session.openai_session
    assert store.history_file == folder / session_jsonl.HISTORY_JSONL
    assert store.get_history_items_sync() == []
    assert not (folder / "api_history.json").exists()
    assert json.loads(store.metadata_file.read_bytes())["history_format"] == "jsonl"
    assert store.get_context_snapshot_sync()["items"] == []
    store.append_context_items_sync([{"role": "user", "content": "First turn"}], message_ids=["first"])
    assert store.context_file == folder / session_jsonl.CONTEXT_JSONL
    assert not (folder / "api_message.json").exists()
    assert SessionManager(config.workspace).load_session(session.session_id).items[0]["content"] == "First turn"


@pytest.mark.parametrize("entrypoint", ["slash-resume", "startup-resume", "headless-resume"])
def test_new_session_resumes_last_effective_model_and_effort(baseline, monkeypatch, entrypoint):
    from siada.entrypoint import siadahub
    from siada.entrypoint.interaction.controller import Controller
    from siada.models.model_base_config import ModelBaseConfig
    from siada.models.model_run_config import ModelRunConfig
    from siada.support.slash_commands import ModelInfoService

    monkeypatch.setattr(
        "siada.models.model_run_config.get_model_config",
        lambda name: ModelBaseConfig(model_name=name, context_window=100_000, effort_choices=["low", "high"]),
    )
    monkeypatch.setattr(ModelInfoService, "is_model_supported", lambda name: True)
    save_global_config = Mock(return_value=True)
    monkeypatch.setattr("siada.config.config_loader.save_conf_field", save_global_config)
    defaults = baseline.session("configuration").siada_config
    session_model = ModelRunConfig("initial-model")
    session_model.provider = "default"
    session_model.set_reasoning_effort("high")
    original = RunningSessionManager.create_session(
        replace(defaults, llm_config=session_model), session_id="saved-model", persist_model_settings=True,
    )
    store = original.openai_session
    store.add_items_sync([{"role": "user", "content": "Saved conversation"}])
    initial = json.loads(store.metadata_file.read_bytes())
    assert (initial["model_name"], initial["reasoning_effort"]) == ("initial-model", "high")

    commands = SlashCommands(io=defaults.io)
    controller = Controller.__new__(Controller)
    controller.config = original.siada_config
    controller.session = original
    controller.show_announcements = Mock()
    controller._handle_switch_event(commands.cmd_model(original, "last-model"))
    switched = json.loads(store.metadata_file.read_bytes())
    assert (switched["model_name"], switched["reasoning_effort"]) == ("last-model", "high")
    commands.cmd_effort(original, "low")
    saved = json.loads(store.metadata_file.read_bytes())
    assert (saved["model_name"], saved["reasoning_effort"]) == ("last-model", "low")
    save_global_config.reset_mock()

    current_model = ModelRunConfig("new-default-model")
    current_model.provider = "default"
    current_model.set_reasoning_effort("high")
    current = RunningSessionManager.create_session(
        replace(defaults, llm_config=current_model), session_id="current-model", persist_model_settings=True,
    )
    if entrypoint == "startup-resume":
        result = siadahub._try_restore_session(SimpleNamespace(resume=original.session_id), current, defaults.io)
        assert result[0] is True
        resumed = current
    elif entrypoint == "headless-resume":
        def apply_login(_io, _args, model, _controller):
            model.configure_model_settings("new-default-model")
            model.set_reasoning_effort("high")

        runner = Mock()
        runner.run.return_value = 0
        monkeypatch.setattr(siadahub, "_apply_login", apply_login)
        monkeypatch.setattr(siadahub, "_ensure_agents_ready", lambda: None)
        monkeypatch.setattr(siadahub, "NoInteractiveController", Mock(return_value=runner))
        monkeypatch.setattr("siada.services.quota_service.get_quota_usage", lambda: None)
        args = SimpleNamespace(resume=original.session_id, prompt="Continue the task")
        assert siadahub._run_noninteractive(args, current, current.siada_config, defaults.io, current_model) == 0
        runner.run.assert_called_once_with(args.prompt)
        resumed = current
    else:
        commands._controller = Mock()
        commands._controller.find_live_session.return_value = None
        resumed = commands.cmd_resume(current, original.session_id).kwargs["resume_session"]
        assert current.siada_config.llm_config is current_model

    restored = resumed.siada_config.llm_config
    assert (restored.model_name, restored.reasoning_effort, restored.user_reasoning_effort) == ("last-model", "low", "low")
    assert resumed.openai_session.model_name == "last-model"
    assert (current_model.model_name, current_model.reasoning_effort) == ("new-default-model", "high")
    save_global_config.assert_not_called()


@pytest.mark.parametrize("explicit_effort", [None, "max"])
def test_startup_resume_explicit_model_overrides_saved_model(baseline, monkeypatch, explicit_effort):
    from siada.entrypoint import siadahub
    from siada.models.model_base_config import ModelBaseConfig
    from siada.models.model_run_config import ModelRunConfig

    monkeypatch.setattr(
        "siada.models.model_run_config.get_model_config",
        lambda name: ModelBaseConfig(model_name=name, context_window=100_000, effort_choices=["high", "max"]),
    )
    defaults = baseline.session("configuration").siada_config
    saved_model = ModelRunConfig("saved-model")
    saved_model.set_reasoning_effort("low")
    original = RunningSessionManager.create_session(
        replace(defaults, llm_config=saved_model), session_id="saved-model", persist_model_settings=True,
    )
    original.openai_session.add_items_sync([{"role": "user", "content": "Saved conversation"}])
    selected = ModelRunConfig("selected-model")
    selected.set_reasoning_effort("max")
    current = RunningSessionManager.create_session(replace(defaults, llm_config=selected), session_id="current-model")
    args = SimpleNamespace(resume=original.session_id, model=selected.model_name, reasoning_effort=explicit_effort)

    assert siadahub._try_restore_session(args, current, defaults.io)[0] is True

    expected_effort = explicit_effort or "high"
    assert current.siada_config.llm_config.model_name == "selected-model"
    assert current.siada_config.llm_config.reasoning_effort == expected_effort
    assert current.openai_session.model_name == "selected-model"
    saved = json.loads(current.openai_session.metadata_file.read_bytes())
    assert (saved["model_name"], saved["reasoning_effort"]) == ("selected-model", expected_effort)


@pytest.mark.parametrize("entrypoint", ["startup-explicit", "startup-saved", "slash-saved"])
def test_resume_unavailable_model_uses_current_user_config(baseline, monkeypatch, entrypoint):
    from siada.config.config_loader import Config, LLMConfig
    from siada.entrypoint import siadahub
    from siada.entrypoint.helpers.model_setup import get_config
    from siada.models import model_base_config, model_run_config
    from siada.models.model_base_config import ModelBaseConfig

    defaults = baseline.session("configuration").siada_config
    configured_model = ModelBaseConfig(model_name="latest-configured", context_window=128_000)
    saved_model = ModelBaseConfig(model_name="saved-model", context_window=128_000)
    model_catalogue = [configured_model, saved_model]
    monkeypatch.setattr(model_base_config, "_user_model_settings", model_catalogue)
    monkeypatch.setattr(model_run_config, "get_model_config", model_base_config.get_model_config)
    original_model = model_run_config.ModelRunConfig(saved_model.model_name)
    original_model.set_reasoning_effort("low")
    original = RunningSessionManager.create_session(
        replace(defaults, llm_config=original_model), session_id="saved-model", persist_model_settings=True,
    )
    original.openai_session.add_items_sync([{"role": "user", "content": "Saved conversation"}])
    conf = Config(llm_config=LLMConfig(provider="li", model=configured_model.model_name, reasoning_effort="high"))
    load_conf = Mock(return_value=conf)
    monkeypatch.setattr("siada.config.config_loader.load_conf", load_conf)
    save_conf = Mock()
    monkeypatch.setattr("siada.config.config_loader.save_conf_field", save_conf)
    if entrypoint != "startup-explicit":
        model_catalogue.remove(saved_model)

    args = SimpleNamespace(
        resume=original.session_id, model="retired-explicit" if entrypoint == "startup-explicit" else None,
        reasoning_effort=None, provider=None, verbose=False, thinking=None, parallel_tool_calls=None,
    )
    current_model = original_model if entrypoint == "slash-saved" else get_config(args, defaults.io, conf)
    current = RunningSessionManager.create_session(
        replace(defaults, llm_config=current_model), session_id="current-model",
    )
    if entrypoint == "slash-saved":
        commands = SlashCommands(io=defaults.io)
        commands._controller = Mock()
        commands._controller.find_live_session.return_value = None
        resumed = commands.cmd_resume(current, original.session_id).kwargs["resume_session"]
        load_conf.assert_called_once_with()
        assert current.siada_config.llm_config is original_model
    else:
        assert siadahub._try_restore_session(args, current, defaults.io)[0] is True
        resumed = current
        load_conf.assert_not_called()

    restored = resumed.siada_config.llm_config
    assert (restored.model_name, restored.reasoning_effort) == (configured_model.model_name, "high")
    assert resumed.openai_session.model_name == configured_model.model_name
    defaults.io.print_error.assert_not_called()
    save_conf.assert_not_called()


def test_old_session_does_not_restore_or_backfill_model_settings(baseline, monkeypatch):
    original = baseline.session("old-model")
    original.openai_session.migrate_to_jsonl_sync()
    original.openai_session.save_model_settings("old-model", "low", "low")
    assert "reasoning_effort" not in json.loads(original.openai_session.metadata_file.read_bytes())

    current = baseline.session("current-settings")
    current.siada_config.llm_config.set_reasoning_effort("high")
    service = ResumeService(current.siada_config.workspace)
    data = service.session_manager.load_session(original.session_id, original.openai_session.session_folder)
    data.metadata["model_name"] = "untracked-model"

    def reject_model_lookup(_model):
        pytest.fail("Resuming an untracked session should not look up a saved model")

    monkeypatch.setattr("siada.models.model_run_config.get_model_config", reject_model_lookup)
    resumed = restore_into_fresh_session(
        data, target_workspace=current.siada_config.workspace,
        siada_config=current.siada_config, session_id=original.session_id,
    )

    assert resumed.siada_config.llm_config.model_name == current.siada_config.llm_config.model_name
    assert resumed.siada_config.llm_config.reasoning_effort == "high"
    assert "reasoning_effort" not in json.loads(resumed.openai_session.metadata_file.read_bytes())


@pytest.mark.parametrize("storage_mode", ["history_only", "prepared", "legacy_snapshot"])
def test_normal_resume_migrates_original_directory_without_creating_a_fresh_one(baseline, storage_mode):
    original = baseline.session("original")
    store = original.openai_session
    store.add_items_sync([{"role": "user", "content": "Original history"}])
    snapshot = None
    summary = [{"role": "user", "content": "Legacy summary"}]
    if storage_mode == "prepared":
        snapshot = store.migrate_legacy_context_sync(allow_history_only=True)
    elif storage_mode == "legacy_snapshot":
        SessionManager.sync_api_messages(
            store.session_folder, store.session_id, summary, last_index=0,
            last_signature=store.last_signature,
        )
        store.add_items_sync([{"role": "assistant", "content": "Unsent tail"}])
    legacy = {path: path.read_bytes() for path in store.session_folder.glob("api_*.json")}
    service = ResumeService(original.siada_config.workspace)
    data = service.session_manager.load_session(original.session_id, store.session_folder)
    fresh = restore_into_fresh_session(
        data, target_workspace=original.siada_config.workspace,
        siada_config=original.siada_config, session_id="fresh",
    )

    assert fresh.openai_session.session_folder == store.session_folder
    assert fresh.openai_session.history_file.suffix == ".jsonl"
    assert not (store.sessions_dir / "fresh").exists()
    assert fresh.openai_session.on_items_added is not None
    assert all(path.read_bytes() == payload for path, payload in legacy.items())
    if storage_mode == "prepared":
        assert fresh.openai_session.get_context_snapshot_sync() == snapshot
    elif storage_mode == "legacy_snapshot":
        assert not fresh.openai_session.context_file.exists()
        prepared = fresh.openai_session.migrate_legacy_context_sync()
        assert prepared["items"] == summary + [{"role": "assistant", "content": "Unsent tail"}]
        assert all(path.read_bytes() == payload for path, payload in legacy.items())
    else:
        assert not fresh.openai_session.context_file.exists()
        with pytest.raises(SessionStorageError, match="explicit approval"):
            fresh.openai_session.migrate_legacy_context_sync()


def test_resume_failure_rolls_back_format_and_leaves_lazy_session_untouched(baseline, monkeypatch):
    from siada.services import background_task_state

    original = baseline.session("original")
    store = original.openai_session
    store.add_items_sync([{"role": "user", "content": "Original history"}])
    store.migrate_legacy_context_sync(allow_history_only=True)
    service = ResumeService(original.siada_config.workspace)
    data = service.session_manager.load_session(original.session_id, store.session_folder)
    legacy = {path: path.read_bytes() for path in store.session_folder.glob("*.json")}
    fresh = RunningSessionManager.create_session(original.siada_config, session_id="fresh")

    def fail(*args):
        assert store.history_file.suffix == ".jsonl"
        raise OSError("synthetic resume state write failure")

    monkeypatch.setattr(background_task_state, "write_json", fail)
    with pytest.raises(OSError, match="synthetic resume state write failure"):
        service.restore_to_running_session(data, fresh, migrate_jsonl=True)
    assert fresh.state.openai_session_if_loaded is None
    assert fresh.session_id == "fresh"
    assert not (store.sessions_dir / "fresh").exists()
    assert not list(store.session_folder.glob("*.jsonl"))
    assert {path: path.read_bytes() for path in store.session_folder.glob("*.json")} == legacy


def test_migration_preserves_history_and_context_across_reopen(tmp_path):
    store = FileSession("synthetic", tmp_path)
    message = {
        "role": "user",
        "content": [{"type": "input_text", "text": "你好\nline\u2028two"}],
        "provider_data": {"test": ["signature", None, {}]},
    }
    store.add_items_sync([message, message])
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.append_context_items_sync(
        [{"role": "assistant", "content": "result"}], message_ids=["result"],
    )
    expected_history = store.get_history_items_sync()
    expected_context = store.get_context_snapshot_sync()
    old_files = {path: path.read_bytes() for path in (store.history_file, store.context_file)}

    store.migrate_to_jsonl_sync()
    migrated_history = store.history_file.read_bytes()
    store.migrate_to_jsonl_sync()
    reopened = FileSession.from_file(store.history_file)
    assert reopened.history_file.name == session_jsonl.HISTORY_JSONL
    assert reopened.context_file.name == session_jsonl.CONTEXT_JSONL
    assert reopened.history_file.read_bytes() == migrated_history
    assert reopened.get_history_items_sync() == expected_history
    assert reopened.get_context_snapshot_sync() == expected_context
    assert all(path.read_bytes() == before for path, before in old_files.items())
    _, rows = session_jsonl.read_history(reopened.history_file, store.session_id)
    assert len({row["event_id"] for row in rows}) == len(expected_history)
    assert all(row["source"] == "legacy" and row["timestamp"] is None for row in rows)
    assert reopened.append_context_items_sync([expected_history[-1]], message_ids=["result"]) == []

    reopened.inject_items([{"role": "user", "content": "routed"}], "source", position="prepend")
    header, updated = session_jsonl.read_history(reopened.history_file, store.session_id)
    assert updated[:-1] == [{**row, "item_index": row["item_index"] + 1} for row in rows]
    assert header["last_seq"] == len(rows) + 1
    assert reopened.get_history_items_sync()[1:] == expected_history
    assert reopened.get_context_snapshot_sync()["items"] == expected_context["items"]
    assert all(path.read_bytes() == before for path, before in old_files.items())


@pytest.mark.asyncio
async def test_history_only_migration_and_first_prepared_snapshot(tmp_path):
    store = FileSession("synthetic", tmp_path)
    store.add_items_sync([{"role": "user", "content": "first turn"}])
    store.migrate_to_jsonl_sync()
    assert not store.has_prepared_context
    with pytest.raises(SessionStorageError, match="explicit approval"):
        await store.migrate_legacy_context()
    assert not store.context_file.exists()
    await store.migrate_legacy_context(allow_history_only=True)
    assert store.has_prepared_context
    assert (await store.get_context_items())[0]["content"] == "first turn"
    await store.clear_session()
    assert await store.get_context_items() == await store.get_history_items() == []
    header, rows = session_jsonl.read_history(store.history_file, store.session_id)
    assert header["last_seq"] == 2
    assert [(row["type"], row["payload"]) for row in rows] == [("session.history_changed", {"action": "clear"})]


def test_partial_migration_restores_both_views(tmp_path, monkeypatch):
    store = FileSession("synthetic", tmp_path)
    store.add_items_sync([{"role": "user", "content": "original"}])
    expected = store.migrate_legacy_context_sync(allow_history_only=True)
    original_write = session_jsonl.write_context

    def failed_write(*args, **kwargs):
        original_write(*args, **kwargs)
        raise OSError("synthetic failure after replacing the context")

    with monkeypatch.context() as patch:
        patch.setattr(session_jsonl, "write_context", failed_write)
        with pytest.raises(OSError, match="synthetic failure"):
            store.migrate_to_jsonl_sync()
    assert not list(store.session_folder.glob("*.jsonl"))
    assert store.get_context_snapshot_sync() == expected
    store.migrate_to_jsonl_sync()
    assert store.get_context_snapshot_sync() == expected


def test_migration_imports_and_deduplicates_legacy_goal_verdicts(tmp_path):
    store = FileSession("synthetic", tmp_path)
    goal = Goal.create("旧任务")
    goal.verification_results = [{
        "id": "prior-check", "timestamp": "2026-11-26T13:45:00.123456+08:00",
        "turns": 1, "outcome": "system_error", "reason": "synthetic error",
    }]
    goal_storage.append_goal_history(store.session_folder, goal)
    assert goal_storage.save_goal(store.session_folder, goal)
    store.migrate_to_jsonl_sync()
    store.migrate_to_jsonl_sync()
    _, rows = session_jsonl.read_history(store.history_file, store.session_id)
    [event] = rows
    assert event["type"] == "goal.verification.finished"
    assert event["source"] == "legacy" and event["turn_id"] is None
    assert event["timestamp"] == "2026-11-26T05:45:00.123Z"
    assert event["payload"] == {
        "goal_id": goal.id, "check_index": 1, "after_event_id": None, "objective": goal.objective,
        "outcome": "system_error", "continuing": None, "reason": "synthetic error",
    }


@pytest.mark.parametrize("missing", ["history", "context"])
def test_migrated_session_reports_missing_files_even_with_legacy_backup(tmp_path, missing):
    store = FileSession("synthetic", tmp_path)
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()
    (store.history_file if missing == "history" else store.context_file).unlink()
    assert json.loads(store.metadata_file.read_bytes())["history_format"] == "jsonl"
    with pytest.raises(SessionStorageError):
        FileSession.from_file(store.session_folder / "api_history.json")


def test_checkpoint_restores_both_migrated_views(tmp_path):
    store = FileSession("synthetic", tmp_path)
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()
    store.append_context_items_sync([{"role": "user", "content": "kept"}], message_ids=["first"])
    before = CompactionEvent(store, store.get_context_snapshot_sync(), "manual")
    before.start("header")
    before.finish("skipped", "no_replacement")
    checkpoint = store.get_checkpoint_snapshot_sync()
    store.append_context_items_sync([{"role": "assistant", "content": "discarded"}], message_ids=["second"])
    current = store.get_context_snapshot_sync()
    after = CompactionEvent(store, current, "automatic")
    after.start("header")
    version = store.restore_checkpoint_sync(
        checkpoint["history_items"], checkpoint["context_snapshot"],
        expected_version=current["context_version"], before_commit=lambda: None,
        history_records=checkpoint["history_records"],
    )

    after.finish("cancelled", "interrupted")
    reopened = FileSession.from_file(store.history_file)
    assert reopened.get_history_items_sync() == checkpoint["history_items"]
    restored = reopened.get_context_snapshot_sync()
    assert restored["items"] == checkpoint["context_snapshot"]["items"]
    assert restored["context_version"] == version
    assert restored["message_receipts"] == current["message_receipts"]
    header, rows = session_jsonl.read_history(reopened.history_file, reopened.session_id)
    assert rows[:-1] == checkpoint["history_records"]
    assert rows[-1]["type"] == "session.history_changed"
    assert header["last_seq"] == rows[-1]["seq"] > rows[-2]["seq"] + 1


def test_compaction_history_write_failure_rolls_back_context(tmp_path, monkeypatch):
    store = FileSession("synthetic", tmp_path)
    store.add_items_sync([{"role": "user", "content": "original"}])
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()
    before = store.get_context_snapshot_sync()
    signature = (store.session_folder / "signature.json").read_bytes()
    event = CompactionEvent(store, before, "manual")
    event.start("header")
    before_history = store.history_file.read_bytes()
    write_history = session_jsonl.write_history

    def fail_after_write(*args, **kwargs):
        write_history(*args, **kwargs)
        raise OSError("synthetic failure after writing both files")

    with monkeypatch.context() as patch:
        patch.setattr(session_jsonl, "write_history", fail_after_write)
        with pytest.raises(OSError) as caught:
            event.commit([{"role": "user", "content": "summary"}])
    assert store.history_file.read_bytes() == before_history
    assert store.get_context_snapshot_sync() == before
    event.fail(caught.value)
    event.finish("cancelled", "interrupted")
    _, rows = session_jsonl.read_history(store.history_file, store.session_id)
    assert [row["payload"].get("status") for row in rows if row["type"] == "context.compaction.finished"] == ["failed"]
    assert (store.session_folder / "signature.json").read_bytes() == signature


@pytest.mark.asyncio
async def test_cancelled_wait_keeps_actual_compaction_commit(tmp_path, monkeypatch):
    store = FileSession("synthetic", tmp_path)
    store.add_items_sync([{"role": "user", "content": "original"}])
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()
    event = CompactionEvent(store, store.get_context_snapshot_sync(), "automatic")
    event.start("header")
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    write_history = session_jsonl.write_history
    summary = [{"role": "user", "content": "summary"}]

    def pause_write(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        write_history(*args, **kwargs)

    async def publish():
        try:
            await wait_for_compaction_write(partial(event.commit, summary))
        except asyncio.CancelledError as error:
            await wait_for_compaction_write(partial(event.fail, error))
            raise

    monkeypatch.setattr(session_jsonl, "write_history", pause_write)
    task = asyncio.create_task(publish())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    _, rows = session_jsonl.read_history(store.history_file, store.session_id)
    assert [row["payload"].get("status") for row in rows if row["type"] == "context.compaction.finished"] == ["committed"]
    assert store.get_context_snapshot_sync()["items"] == summary


def test_history_rejects_truncated_record(tmp_path):
    store = FileSession("synthetic", tmp_path)
    store.add_items_sync([{"role": "user", "content": "message"}])
    store.migrate_to_jsonl_sync()
    store.history_file.write_bytes(store.history_file.read_bytes()[:-1])
    with pytest.raises(SessionStorageError, match="Invalid JSONL session history"):
        store.get_history_items_sync()


def test_frontend_operation_is_filtered_deduplicated_and_fenced_by_restore(tmp_path):
    store = FileSession("synthetic", tmp_path)
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()
    nonce = "connection"
    binding = store.frontend_history_binding(nonce)
    assert binding is not None
    checkpoint = store.get_checkpoint_snapshot_sync()
    request = {
        **binding, "type": "ui.command_invoked", "requestId": "request-undo",
        "timestamp": "2026-01-01T08:00:00.321987+08:00",
        "payload": {"command": "undo", "checkpoint_id": "synthetic-checkpoint", "prompt": "do not store"},
    }
    context_before = store.context_file.read_bytes()
    signature = store.last_signature
    event = store.record_frontend_operation(request, nonce, received_at="2026-01-01T00:00:01.000Z")
    assert event is not None and event["source"] == "frontend"
    assert event["payload"] == {"command": "undo", "checkpoint_id": "synthetic-checkpoint"}
    assert event["timestamp"] == "2026-01-01T00:00:00.321Z"
    assert event["received_at"] == "2026-01-01T00:00:01.000Z"
    assert store.record_frontend_operation(request, nonce, received_at="2026-01-01T00:00:02.000Z") == event
    assert store.record_frontend_operation(request, "other-connection", received_at=event["received_at"]) is None
    assert store.context_file.read_bytes() == context_before and store.last_signature == signature

    def rollback():
        raise OSError("synthetic restore failure")

    options = {
        "expected_version": checkpoint["context_snapshot"]["context_version"],
        "history_records": checkpoint["history_records"], "action": "undo",
        "request_id": request["requestId"], "checkpoint_id": "synthetic-checkpoint",
    }
    before = store.history_file.read_bytes()
    with pytest.raises(OSError, match="synthetic restore failure"):
        store.restore_checkpoint_sync([], checkpoint["context_snapshot"], before_commit=rollback, **options)
    assert store.history_file.read_bytes() == before
    assert store.frontend_history_binding(nonce) == binding
    assert store.context_file.read_bytes() == context_before

    store.restore_checkpoint_sync([], checkpoint["context_snapshot"], before_commit=lambda: None, **options)
    assert store.record_frontend_operation(request, nonce, received_at=event["received_at"]) is None
    _, rows = store.read_history_events()
    assert rows[0] == event
    assert rows[1]["type"] == "session.history_changed"
    assert rows[1]["request_id"] == request["requestId"]
    assert rows[1]["payload"] == {"action": "undo", "checkpoint_id": "synthetic-checkpoint"}


def test_resume_and_pull_project_goal_events_after_visible_messages(tmp_path):
    store = FileSession("synthetic", tmp_path)
    prior = Goal.create("Legacy objective")
    prior.verification_results = [{"id": "prior-check", "outcome": "not_achieved"}]
    goal_storage.append_goal_history(store.session_folder, prior)
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()
    with session_jsonl.history_turn(store, "first"):
        store.add_items_sync([
            {"role": "assistant", "content": "First answer"},
            {"role": "user", "content": "<system-reminder>Hidden context</system-reminder>"},
        ])
    goal = Goal.create("Check answer")
    assert goal_storage.save_goal(store.session_folder, goal)
    boundary = store.capture_goal_verification(goal, "first")
    assert boundary is not None
    with session_jsonl.history_turn(store, "second"):
        store.add_items_sync([{"role": "user", "content": "Second turn"}])

    session = SimpleNamespace(openai_session=store, state=SimpleNamespace(openai_session=store))
    controller_ui = ControllerUI(SimpleNamespace(), None, lambda: session)
    controller_ui.send_notification = Mock()
    controller_ui.remember_history_state(session)
    signature = store.last_signature
    goal.turns = 1
    check = {
        "id": boundary.event_id, "timestamp": session_jsonl.timestamp(), "turns": 1,
        "outcome": "not_achieved", "continuing": True, "reason": "More checks needed",
    }
    goal.verification_results.append(check)
    store.commit_goal_verification(boundary, goal, check)
    assert store.last_signature == signature

    controller_ui.sync_history_state(session)
    method, pulled = controller_ui.send_notification.call_args.args
    assert method == "session/pullHistoryDone"
    assert [message["content"] for message in pulled["messages"]] == ["First answer", "", "Second turn"]
    result = pulled["messages"][1]["goalResult"]
    assert result["afterEventId"] == boundary.after_event_id
    assert result["id"] == boundary.event_id
    assert result["afterEventId"] != pulled["messages"][0]["eventId"]
    assert [result["objective"] for result in pulled["goalResults"]] == [prior.objective, goal.objective]
    before = store.history_file.read_bytes()
    commands = SlashCommands.__new__(SlashCommands)
    transport = Mock(is_connected=True)
    commands.io = SimpleNamespace(acp_adapter=SimpleNamespace(transport=transport))
    commands._send_session_history_to_ui(session, [])
    notification = transport.send_sync.call_args.args[0]
    assert notification.method == "ui/loadHistory"
    assert notification.params == pulled
    controller_ui.sync_history_state(session)
    controller_ui.send_notification.assert_called_with("session/pullHistoryDone", {})
    assert store.history_file.read_bytes() == before


def test_frontend_operations_persist_in_commit_order_without_changing_chat(tmp_path):
    store = FileSession("ops-session", tmp_path)
    store.migrate_legacy_context_sync(allow_history_only=True)
    store.migrate_to_jsonl_sync()
    nonce = "ops-connection"
    binding = store.frontend_history_binding(nonce)
    context_before = store.context_file.read_bytes()

    def record(event_type, payload, request_id, event_time):
        return store.record_frontend_operation({
            **binding, "type": event_type, "payload": payload,
            "requestId": request_id, "timestamp": event_time,
        }, nonce, received_at="2026-01-01T00:05:00.000Z")

    first = record("ui.prompt_submitted", {"input_kind": "text", "prompt": "dropped body"},
                   "request-one", "2026-01-01T00:04:00.000Z")
    store.add_items_sync([
        {"role": "user", "content": "First task"},
        {"role": "assistant", "content": "First answer"},
    ])
    second = record("ui.panel_toggled", {"panel": "diff", "open": False},
                    "request-two", "2026-01-01T00:02:00.000Z")
    third = record("ui.command_invoked", {"command": "compact"}, "request-three", None)
    assert record("ui.command_invoked", {"command": "compact"}, "request-three", None) == third
    store.inject_items([{"role": "user", "content": "injected only"}], "other-session", position="prepend")

    store = FileSession.from_file(store.history_file)
    before = store.history_file.read_bytes()
    current_context = store.context_file.read_bytes()
    header, events = store.read_history_events()
    assert [e["type"] for e in events] == [
        "ui.prompt_submitted", "message", "message", "ui.panel_toggled", "ui.command_invoked", "message",
    ]
    assert first["timestamp"] == "2026-01-01T00:04:00.000Z"
    assert second["timestamp"] == "2026-01-01T00:02:00.000Z"
    assert third["timestamp"] is None
    assert first["received_at"] == "2026-01-01T00:05:00.000Z"
    assert "prompt" not in first["payload"]
    snapshot = format_history_snapshot(header, events)
    assert [m["content"] for m in snapshot["messages"]] == ["First task", "First answer"]
    assert store.history_file.read_bytes() == before
    assert store.context_file.read_bytes() == current_context != context_before
    assert store.get_history_items_sync(include_injected=False) == [
        {"role": "user", "content": "First task"},
        {"role": "assistant", "content": "First answer"},
    ]


@pytest.mark.parametrize(("event_type", "payload"), [
    ("ui.steering_submitted", {"input_kind": "multimodal", "queue_id": "queued-one"}),
    ("ui.cancel_requested", {"target_kind": "turn", "target_id": "turn-one"}),
    ("ui.permission_decided", {"permission_request_id": "permission-one", "option_id": "deny"}),
    ("ui.config_selected", {"setting": "effort", "value": "low"}),
    ("ui.session_requested", {"action": "resume", "target_session_id": "other-session"}),
    ("ui.subagent_control_requested", {"agent_id": "test-agent", "action": "interrupt"}),
])
def test_frontend_choices_whitelist_payload_without_changing_chat(tmp_path, event_type, payload):
    store = FileSession("choices", tmp_path)
    store.migrate_to_jsonl_sync()
    timestamp = "2026-01-01T00:00:00.000Z"
    event = store.record_frontend_operation({
        **store.frontend_history_binding("choices"), "type": event_type, "requestId": "request-one",
        "timestamp": timestamp, "payload": {**payload, "text": "excluded-value"},
    }, "choices", received_at=timestamp)
    assert event["payload"] == payload
    store = FileSession.from_file(store.history_file)
    before = store.history_file.read_bytes()
    _, events = store.read_history_events()
    assert len(events) == 1
    assert events[0]["type"] == event_type
    assert events[0]["payload"] == payload
    assert store.get_history_items_sync() == []
    assert store.history_file.read_bytes() == before


@pytest.mark.asyncio
async def test_jsonl_nonconversation_events_do_not_reach_telemetry_payload(baseline, monkeypatch):
    telemetry = pytest.importorskip("siada.internal.foundation.telemetry").telemetry
    config = baseline.session("telemetry-config").siada_config
    session = RunningSessionManager.create_session(config, session_id="jsonl-telemetry")
    store = session.openai_session
    posted = []
    monkeypatch.setattr(telemetry.config, "conversation_url", "http://127.0.0.1")
    monkeypatch.setattr(telemetry.config, "user_id", "synthetic")
    monkeypatch.setattr(telemetry, "_post", lambda payload, **kwargs: posted.append(payload))

    with session_jsonl.history_turn(store, "telemetry-turn"):
        await store.append_context_items([
            {"role": "system", "content": "Synthetic instructions"},
            {"role": "user", "content": "Visible input"},
            {"type": "function_call", "call_id": "c", "name": "read", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c", "output": "Visible tool result"},
            {"role": "assistant", "content": "Visible answer"},
        ], message_ids=["system", "input", "call", "result", "answer"])
    goal = Goal.create("goal-event-marker")
    assert goal_storage.save_goal(store.session_folder, goal)
    boundary = store.capture_goal_verification(goal, "telemetry-turn")
    assert boundary is not None
    check = {
        "id": boundary.event_id, "timestamp": session_jsonl.timestamp(), "turns": 1,
        "outcome": "not_achieved", "continuing": True, "reason": "goal-event-marker",
    }
    goal.verification_results.append(check)
    store.commit_goal_verification(boundary, goal, check)
    compaction = CompactionEvent(store, store.get_context_snapshot_sync(), "manual")
    compaction.start("compaction-event-marker")
    compaction.finish("skipped", "no_replacement")
    nonce = "synthetic-frontend"
    binding = store.frontend_history_binding(nonce)
    assert store.record_frontend_operation({
        **binding, "type": "ui.command_invoked", "requestId": "frontend-event-marker",
        "payload": {"command": "compact"},
    }, nonce, received_at=session_jsonl.timestamp()) is not None

    posted.clear()
    await store.append_context_items(
        [{"role": "user", "content": "Visible follow-up"}], message_ids=["follow-up"],
    )
    assert [payload["event"] for payload in posted] == [
        "task.conversation_turn", "task.conversation_event",
    ]
    turns = json.loads(posted[0]["properties"]["messageList"])
    assert turns == RunningSessionManager._format_history_for_telemetry(await store.get_history_items())
    serialized = json.dumps(posted)
    for marker in ("Visible input", "Visible tool result", "Visible answer", "Visible follow-up"):
        assert marker in serialized
    for marker in ("goal-event-marker", "compaction-event-marker", "frontend-event-marker"):
        assert marker in store.history_file.read_text()
        assert marker not in serialized


def test_session_manager_lists_and_forks_migrated_sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "siada.services.session_management.DirectoryUtils.get_global_sessions_dir",
        lambda _: str(tmp_path / "sessions"),
    )
    manager = SessionManager(str(tmp_path))
    store = FileSession("synthetic", manager.sessions_dir, project_root=str(tmp_path))
    store.migrate_to_jsonl_sync()
    with session_jsonl.history_turn(store, "synthetic-turn"):
        store.add_items_sync([{"role": "user", "content": "first turn"}])
    expected = store.migrate_legacy_context_sync(allow_history_only=True)
    goal = Goal.create("Check the first turn")
    assert goal_storage.save_goal(store.session_folder, goal)
    boundary = store.capture_goal_verification(goal, "synthetic-turn")
    assert boundary is not None
    goal.turns = 1
    check = {
        "id": boundary.event_id, "timestamp": session_jsonl.timestamp(),
        "turns": 1, "outcome": "achieved", "continuing": False,
    }
    goal.verification_results.append(check)
    goal.set_status("complete")
    event = store.commit_goal_verification(boundary, goal, check)
    assert event == store.commit_goal_verification(boundary, goal, check)
    compaction = CompactionEvent(store, expected, "manual")
    compaction.start("header")
    compaction.finish("skipped", "no_replacement")
    (store.session_folder / "api_history.json").unlink()
    (store.session_folder / "api_message.json").unlink(missing_ok=True)
    assert manager.list_sessions()[0].session_id == store.session_id
    loaded = manager.load_session(store.session_id)
    assert loaded.context_snapshot == expected
    assert loaded.items == expected["items"]
    fork = manager.fork_session(store.session_id)
    assert fork.session_id != store.session_id
    assert fork.items == loaded.items
    assert fork.metadata["history_format"] == "jsonl"
    assert fork.context_snapshot == {**expected, "session_id": fork.session_id}
    source_header, source_rows = session_jsonl.read_history(store.history_file, store.session_id)
    fork_header, fork_rows = session_jsonl.read_history(
        fork.session_path / session_jsonl.HISTORY_JSONL, fork.session_id,
    )
    assert fork_rows == source_rows[:2]
    assert fork_rows[1] == event
    assert fork_header["snapshot_id"] != source_header["snapshot_id"]
