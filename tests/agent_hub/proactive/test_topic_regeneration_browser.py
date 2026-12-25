"""Regenerate a topic page from edited prose through the shipped UI and HTTP service."""

import asyncio
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import expect, sync_playwright

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig
from siada.services.proactive.tags import TagService
from tests.services.proactive.production_helpers import write_native_file


def test_edit_save_regenerate_failure_retry_and_view_latest_page(tmp_path, monkeypatch):
    from siada.services.proactive import interactive_pages

    decision = AsyncMock(return_value={"should_update": False, "reason": "Use text."})
    monkeypatch.setattr(interactive_pages, "decide_interactive_page", decision)
    inputs = []
    fail = [False]

    async def generator(workspace, data):
        inputs.append(data["application"]["content"])
        if fail[0]:
            raise RuntimeError("Model unavailable")
        write_native_file(tmp_path, workspace / "index.html",
                          '<!doctype html><html><head><title>Topic</title></head><body>'
                          f'<h1>{data["application"]["content"]}</h1></body></html>')

    monkeypatch.setattr(interactive_pages, "generate_interactive_page", generator)
    service = ProactiveWebServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=service)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status

        async def seed():
            store = service.runtime.storage
            topic = await service.runtime.call(store.create, "topics", {"name": "Topic"})
            await service.runtime.call(store.publish_file, "topics", topic["id"], "content", "Original body")
            return topic["id"]

        topic_id = asyncio.run_coroutine_threadsafe(seed(), web._loop).result(8)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(status["url"] + f"/#topics/{topic_id}/text")
                page.get_by_role("button", name="编辑", exact=True).click()
                editor = page.locator(".topic-content-editor .CodeMirror textarea")
                expect(editor).to_be_attached()
                editor.press("ControlOrMeta+a")
                page.keyboard.insert_text("Latest saved body")
                page.get_by_role("button", name="预览", exact=True).click()
                expect(page.locator(".editor-preview-active")).to_have_text("Latest saved body")
                page.get_by_role("button", name="预览", exact=True).click()
                expect(page.locator(".editor-preview-active")).to_have_count(0)
                page.get_by_role("button", name="双栏", exact=True).click()
                expect(page.locator(".editor-preview-active-side")).to_have_text("Latest saved body")
                page.get_by_role("button", name="双栏", exact=True).click()
                save = page.get_by_role("button", name="保存", exact=True)
                content_path = f"**/api/topics/{topic_id}/content"
                page.route(content_path, lambda route: route.fulfill(
                    status=409, json={"message": "主题已被其他操作修改"}), times=1)
                save.click()
                expect(page.locator("#toast")).to_contain_text("主题已被其他操作修改")
                expect(save).to_be_enabled()
                expect(page.locator("#topic-content")).to_have_value("Latest saved body")
                save.click()
                expect(page.locator(".topic-reading-content")).to_contain_text("Latest saved body")
                page.get_by_role("button", name="重新生成交互页面", exact=True).click()
                expect(page.get_by_role("link", name="返回交互页")).to_be_visible(timeout=15000)
                assert inputs == ["Latest saved body"]
                page.get_by_role("link", name="返回交互页").click()
                expect(page.frame_locator(".interactive-page-frame").locator("h1")).to_have_text("Latest saved body")
                page.get_by_role("link", name="显示原文字").click()
                old_url = httpx.get(status["url"] + f"/api/topics/{topic_id}/content").json()["topic"]["interactive_page_url"]
                fail[0] = True
                page.get_by_role("button", name="重新生成交互页面", exact=True).click()
                expect(page.get_by_role("alert").filter(has_text="交互页面生成失败")).to_be_visible(timeout=15000)
                assert httpx.get(status["url"] + f"/api/topics/{topic_id}/content").json()["topic"]["interactive_page_url"] == old_url
                fail[0] = False
                page.get_by_role("button", name="重新生成交互页面", exact=True).click()
                expect(page.get_by_role("button", name="重新生成交互页面", exact=True)).to_be_enabled(timeout=15000)
                new_url = httpx.get(status["url"] + f"/api/topics/{topic_id}/content").json()["topic"]["interactive_page_url"]
                assert new_url != old_url
                page.reload()
                expect(page.get_by_role("link", name="返回交互页")).to_be_visible()
                page.get_by_role("link", name="返回交互页").click()
                expect(page.frame_locator(".interactive-page-frame").locator("h1")).to_have_text("Latest saved body")
                assert errors == []
            finally:
                browser.close()
    finally:
        web.stop()


def test_notebook_topic_reads_the_interactive_page_before_optional_content(tmp_path, monkeypatch):
    from siada.services.proactive import interactive_pages

    monkeypatch.setattr(interactive_pages, "decide_interactive_page", AsyncMock(
        return_value={"should_update": False, "reason": "Use text."}))

    async def generator(workspace, data):
        [source] = data["application"]["sources"]
        write_native_file(tmp_path, workspace / "index.html",
                          '<!doctype html><html><head><title>Interactive</title></head><body>'
                          f'<h1>Local page</h1><button data-source-id="{source["id"]}">Source</button></body></html>')

    monkeypatch.setattr(interactive_pages, "generate_interactive_page", generator)
    service = ProactiveWebServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=service)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status

        def seed():
            store = service.runtime.storage
            topic = store.create("topics", {"name": "Interactive"})
            text = store.create("topics", {"name": "Text topic"})
            source = store.create("entries", {"content": "Original source"})
            store.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": source["id"]})
            store.publish_file("topics", topic["id"], "content", "Published Markdown")
            store.publish_file("topics", text["id"], "content", "Text-only Markdown")
            tags = TagService(store)
            for name in ("First label", "Second label"):
                tag = tags.execute({"operation": "create", "name": name})["tag"]
                tags.execute({"operation": "link", "tag_id": tag["id"],
                              "application_type": "topic", "application_id": topic["id"]})
            receipt = service.interactive_pages.request_regeneration(topic["id"])
            assert receipt["status"] == "queued"
            return topic["id"], text["id"], source["id"]

        topic_id, text_id, source_id = asyncio.run_coroutine_threadsafe(
            service.runtime.call(seed), web._loop).result(8)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.set_default_timeout(5000)
                base = status["url"]
                page.goto(base + "/")
                page.wait_for_function(
                    """async path => (await (await fetch(path)).json()).status === 'succeeded'""",
                    arg=f"/api/topics/{topic_id}/interactive-page?status_only=true",
                )
                page.goto(base + "/#topics/tags")
                page.wait_for_load_state("networkidle")
                requests = []

                def record(request):
                    url = urlsplit(request.url)
                    if url.path.startswith("/api/"):
                        requests.append(url.path + ("?" + url.query if url.query else ""))

                page.on("request", record)
                prefix = f"/api/topics/{topic_id}"
                status_paths = {f"{prefix}/supplements?status_only=true",
                                f"{prefix}/interactive-page?status_only=true"}
                page.locator(".notebook-gallery .topic-title-link").filter(has_text="Interactive").first.click()
                frame = page.locator(".interactive-page-frame[data-ready=true]")
                expect(frame).to_be_visible()
                expect(page.locator(".topic-tag-bar .fg-tag-pill")).to_have_count(2)
                asset = frame.get_attribute("src")
                assert requests[0] == asset
                assert set(requests) == {asset, *status_paths}

                requests.clear()
                page.locator(".topic-history summary").click()
                expect(page.locator(".topic-history")).to_contain_text("Original source")
                assert requests == [prefix]
                expect(frame).to_be_visible()

                requests.clear()
                page.locator(".topic-more-trigger").click()
                menu = page.locator("#topic-more-menu")
                expect(menu.get_by_role("button", name="删除主题")).to_be_visible()
                assert not any(path.startswith("/api/journal/tags") for path in requests)
                page.keyboard.press("Escape")
                expect(menu).to_be_hidden()

                requests.clear()
                page.get_by_role("link", name="原文", exact=True).click()
                expect(page.locator(".topic-markdown")).to_have_text("Published Markdown")
                assert f"{prefix}/reading?view=text&include_tags=false" in requests
                assert all(path not in {"/api/topics", "/api/topics/navigation"} for path in requests)

                page.goto(base + "/#topics/tags")
                page.wait_for_load_state("networkidle")
                requests.clear()
                page.locator(".notebook-gallery .topic-title-link").filter(has_text="Text topic").click()
                expect(page.locator(".topic-markdown")).to_have_text("Text-only Markdown")
                assert requests[0] == f"/api/topics/{text_id}/reading?view=text&include_tags=false"

                direct = browser.new_page()
                direct.on("request", record)
                requests.clear()
                direct.goto(base + f"/#topics/{topic_id}")
                direct_frame = direct.frame_locator(".interactive-page-frame")
                expect(direct_frame.locator("h1")).to_have_text("Local page")
                expect(direct.locator(".topic-tag-bar .fg-tag-pill")).to_have_count(2)
                assert f"{prefix}/reading?view=auto&include_tags=true" in requests
                assert not any(path in {"/api/topics", "/api/topics/navigation", f"{prefix}/content"} for path in requests)
                requests.clear()
                direct.get_by_role("button", name="编辑主题", exact=True).click()
                expect(direct.locator("#topic-content")).to_have_value("Published Markdown")
                assert f"{prefix}/reading?view=text&include_tags=false" in requests
                direct.get_by_role("button", name="取消", exact=True).click()
                expect(direct_frame.locator("h1")).to_have_text("Local page")
                with direct.expect_request(lambda request: urlsplit(request.url).path == f"{prefix}/sources"):
                    direct_frame.get_by_role("button", name="Source").click()
                expect(direct).to_have_url(f"{base}/#journal/{source_id}")
            finally:
                browser.close()
    finally:
        web.stop()