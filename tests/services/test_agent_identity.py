"""Durable names, numeric hierarchy and failed reservation commits."""

import asyncio

import pytest

from siada.services.agent_identity import AgentIdentityStore, legacy_agent_name, short_agent_name


@pytest.mark.asyncio
async def test_names_numbers_resume_and_non_reused_reservations(tmp_path):
    store = AgentIdentityStore("root", tmp_path)
    store.assign("sa_z", "root", {"displayName": "Backend"})
    store.assign("sa_a", "root", {"displayName": "Context"})
    store.assign("sa_nested", "sa_z", {"displayName": "Runtime"})
    await store.save()
    restored = AgentIdentityStore("root", tmp_path)
    assert restored.number("sa_z") == "1"
    assert restored.number("sa_a") == "2"
    assert restored.number("sa_nested") == "1.1"
    # Reservations do not depend on the live roster: a closed/missing child
    # still owns its original number.
    restored.assign("sa_new", "root", {"displayName": "UI"})
    assert restored.number("sa_new") == "3"
    meta = {"displayName": "Changed task text"}
    restored.assign("sa_z", "root", meta)
    assert meta["displayName"] == "Backend"


@pytest.mark.asyncio
async def test_failed_identity_write_is_retryable(tmp_path, monkeypatch):
    import siada.services.agent_identity as module
    store = AgentIdentityStore("root", tmp_path)
    store.assign("sa_a", "root", {"displayName": "Review"})
    writer = module.write_json
    monkeypatch.setattr(module, "write_json", lambda *args: (_ for _ in ()).throw(OSError("Synthetic failure")))
    with pytest.raises(OSError):
        await store.save()
    assert store.committed == 0
    monkeypatch.setattr(module, "write_json", writer)
    await store.save()
    assert AgentIdentityStore("root", tmp_path).items["sa_a"]["displayName"] == "Review"


@pytest.mark.asyncio
async def test_concurrent_reservations_remain_unique_after_save(tmp_path):
    store = AgentIdentityStore("root", tmp_path)
    async def reserve(index):
        store.assign(f"sa_{index}", "root", {"displayName": "Worker"})
        await store.save()
    await asyncio.gather(*(reserve(index) for index in range(12)))
    restored = AgentIdentityStore("root", tmp_path)
    assert {item["ordinal"] for item in restored.items.values()} == set(range(1, 13))


def test_legacy_role_and_explicit_name_are_bounded():
    assert legacy_agent_name("你是本次项目分析的 agent，负责后端架构与多代理运行生命周期") == "Backend"
    assert legacy_agent_name("A long instruction with no recognizable role or short label") == "Agent"
    assert short_agent_name("Review\n\x1b Notes") == "Review Notes"
    assert len(short_agent_name("x" * 100)) == 24
    assert short_agent_name("1 1 Alpha") == "Alpha"
    assert short_agent_name("1.2 Extend") == "Extend"
    assert short_agent_name("#2 Beta") == "Beta"
    assert short_agent_name("3D Rendering") == "3D Rendering"


@pytest.mark.asyncio
async def test_numbered_legacy_names_are_normalized_and_committed_without_renumbering(tmp_path):
    from siada.services.session_storage import write_json
    write_json(tmp_path / ".navigation.json", {
        "version": 1, "rootId": "root", "items": {
            "sa_alpha": {"parentId": "root", "ordinal": 1, "displayName": "1 Alpha"},
            "sa_probe": {"parentId": "sa_alpha", "ordinal": 1, "displayName": "1.1 Probe"},
        },
    })
    restored = AgentIdentityStore("root", tmp_path)
    assert restored.items["sa_alpha"]["displayName"] == "Alpha"
    assert restored.items["sa_probe"]["displayName"] == "Probe"
    assert restored.number("sa_probe") == "1.1"
    assert restored.generation > restored.committed
    await restored.save()
    again = AgentIdentityStore("root", tmp_path)
    assert again.items == restored.items
    assert again.generation == again.committed