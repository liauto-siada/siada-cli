"""Save feedback through shipped UI and HTTP, regenerating Markdown and page code."""

import asyncio
from unittest.mock import AsyncMock

from playwright.sync_api import expect, sync_playwright

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig
from tests.services.proactive.production_helpers import write_native_file


def test_topic_supplement_updates_text_and_code_without_a_note(tmp_path, monkeypatch):
    from siada.services.proactive import production, production_references, interactive_pages

    monkeypatch.setattr(production, "run_production_memory_agent", AsyncMock(return_value="No history."))
    monkeypatch.setattr(production_references, "memory_references", lambda: {})
    monkeypatch.setattr(interactive_pages, "decide_interactive_page",
                        AsyncMock(return_value={"should_update": True, "reason": "Useful interaction."}))

    async def generator(workspace, data):
        application = data["application"]
        source = application["sources"][0]["id"]
        text = "Updated page" if "Updated conclusion" in application["content"] else "Original page"
        write_native_file(tmp_path, workspace / "index.html",
                          f'<!doctype html><html><head><title>Reading</title></head><body><h1>{text}</h1>'
                          f'<button data-source-id="{source}">Source</button></body></html>')

    monkeypatch.setattr(interactive_pages, "generate_interactive_page", generator)
    service = ProactiveWebServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=service)
    calls = []
    release_first, release_second = asyncio.Event(), asyncio.Event()
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status

        async def configure():
            store = service.runtime.storage
            entry = await service.runtime.call(store.create, "entries", {
                "content": "Existing note", "occurred_time": "2026-11-02 10:00:00"})
            earlier = await service.runtime.call(store.create, "entries", {
                "content": "Earlier note saved later", "occurred_time": "2026-11-01 10:00:00"})
            topic = await service.runtime.call(store.create, "topics", {"name": "Reading"})
            await service.runtime.call(store.relate, {
                "application_type": "topic", "application_id": topic["id"], "entry_id": entry["id"]})
            await service.runtime.call(store.relate, {
                "application_type": "topic", "application_id": topic["id"], "entry_id": earlier["id"]})
            await service.runtime.call(store.publish_file, "topics", topic["id"], "content", "Original conclusion")
            service.journal.model = AsyncMock(side_effect=AssertionError("Must not record feedback"))

            async def agent(task, snapshot, database):
                calls.append(task)
                index = len(calls)
                await (release_first if index == 1 else release_second).wait()
                row = await database({"operation": "get", "table": "topics", "id": topic["id"]})
                path = row["file_paths"]["content_path"]
                previous = await service.runtime.call(store.read_file, "topics", topic["id"], "content")
                if index == 2:
                    assert "Updated conclusion" in previous
                write_native_file(tmp_path, path, previous + "\n\n" + (
                    "Updated conclusion" if index == 1 else "Second addition applied"))
                await database({"operation": "update", "table": "topics", "id": topic["id"],
                                "values": {"content_path": path}})

            service.production.agent = agent
            return topic["id"]

        topic_id = asyncio.run_coroutine_threadsafe(configure(), web._loop).result(8)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                requests, errors = [], []
                page.on("request", lambda request: requests.append((request.method, request.url)))
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(status["url"] + f"/#topics/{topic_id}")
                expect(page.locator("h1")).to_have_text("Reading")
                expect(page.frame_locator(".interactive-page-frame").locator("h1")).to_have_text("Original page")
                page.evaluate("window.originalTopicFrame = document.querySelector('.interactive-page-frame')")
                page.locator('[data-action="fp-supplement"]').click()
                field = page.locator("#topic-supplement")
                expect(field).to_be_focused()
                field.fill("Clarify the conclusion")
                page.get_by_role("button", name="收起", exact=True).click()
                expect(field).to_have_count(0)
                page.get_by_role("button", name="补充", exact=True).click()
                expect(field).to_have_value("Clarify the conclusion")
                # Navigation-only rerenders leave the topic feedback intact.
                page.locator('[data-action="fp-toggle-navigation"]').click()
                expect(field).to_have_value("Clarify the conclusion")
                field.press("Control+Enter")
                expect(field).to_have_count(0, timeout=1000)
                expect(page.locator(".topic-supplement-status")).to_contain_text("正在更新主题")
                page.get_by_role("button", name="补充", exact=True).click()
                field.fill("Second addition")
                field.press("Control+Enter")
                expect(field).to_have_count(0, timeout=1000)
                expect(page.locator(".topic-supplement-status")).to_contain_text("1 条补充排队")
                # Observe repeated real HTTP polling without replacing the iframe.
                initial_polls = sum("/supplements" in url and method == "GET" for method, url in requests)
                page.wait_for_timeout(4200)
                assert sum("/supplements" in url and method == "GET" for method, url in requests) > initial_polls
                assert page.evaluate("window.originalTopicFrame === document.querySelector('.interactive-page-frame')")
                assert len(calls) == 1
                # A reload recovers the server-owned queue and doesn't resubmit feedback.
                page.reload()
                expect(page.locator(".topic-supplement-status")).to_contain_text("1 条补充排队")
                page.evaluate("window.originalTopicFrame = document.querySelector('.interactive-page-frame')")
                web._loop.call_soon_threadsafe(release_first.set)
                page.wait_for_function("document.querySelector('.topic-supplement-status')?.textContent.includes('正在更新主题')")
                # The second run remains active after the first run has committed.
                async def second_started():
                    async with asyncio.timeout(5):
                        while len(calls) < 2:
                            await asyncio.sleep(0.01)
                asyncio.run_coroutine_threadsafe(second_started(), web._loop).result(6)
                assert page.evaluate("window.originalTopicFrame === document.querySelector('.interactive-page-frame')")
                # Completion must not overwrite a newly typed, unsent supplement.
                page.get_by_role("button", name="补充", exact=True).click()
                field.fill("Unsent third feedback")
                web._loop.call_soon_threadsafe(release_second.set)
                expect(page.locator(".topic-supplement-status .review-processing")).to_have_count(0, timeout=15000)
                expect(field).to_have_value("Unsent third feedback")
                page.get_by_role("button", name="收起", exact=True).click()
                expect(page.frame_locator(".interactive-page-frame").locator("h1")).to_have_text("Updated page")
                page.get_by_role("link", name="显示原文字").click()
                expect(page.locator(".topic-reading-content")).to_contain_text("Updated conclusion")
                expect(page.locator(".topic-reading-content")).to_contain_text("Second addition applied")
                expect(page).to_have_url(status["url"] + f"/#topics/{topic_id}/text")
                assert len(calls) == 2
                assert calls[0]["trigger_content"]["feedback"] == "Clarify the conclusion"
                assert calls[1]["trigger_content"]["feedback"] == "Second addition"
                assert not any(method == "POST" and "/api/entries" in url for method, url in requests)
                assert errors == []

                async def verify():
                    store = service.runtime.storage
                    assert len(await service.runtime.call(store.list, "entries")) == 2
                    assert (await service.runtime.call(service.topics.detail, topic_id))["entryCount"] == 2
                    service.journal.model.assert_not_called()

                asyncio.run_coroutine_threadsafe(verify(), web._loop).result(5)
            finally:
                browser.close()
    finally:
        web.stop()