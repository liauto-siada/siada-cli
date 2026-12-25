"""Shipped UI and real HTTP/SQLite/Chromium, replacing only the page model boundary."""

import asyncio
import html
import re
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
from playwright.sync_api import expect, sync_playwright

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig


def test_interactive_topic_review_source_navigation_and_sandbox(tmp_path, monkeypatch):
    from siada.services.proactive import interactive_pages
    decision = AsyncMock(return_value={"should_update": True, "reason": "Comparison helps understanding."})
    monkeypatch.setattr(interactive_pages, "decide_interactive_page", decision)

    async def model_code(workspace, data):
        record = data["application"]["sources"][0]
        (workspace / "page.css").write_text("body{font:16px sans-serif;margin:20px}button{min-height:44px}")
        (workspace / "page.js").write_text(
            "document.querySelector('#expand').onclick=()=>document.querySelector('#details').hidden=false;"
            "window.failForDiagnostics=()=>{throw new Error('Synthetic script failure')}")
        (workspace / "index.html").write_text(
            '<!doctype html><html><head><link rel="stylesheet" href="page.css">'
            '<script src="page.js" defer></script></head><body><h1>理解经历的变化</h1>'
            '<button id="expand">展开变化</button><p id="details" hidden>从阅读转向提问</p>'
            f'<button data-source-id="{record["id"]}">查看依据</button>'
            f'<p>{html.escape(record["content"])}</p>'
            "<script>window.failInlineForDiagnostics=()=>{throw new Error('Synthetic inline failure')}</script>"
            '</body></html>')
    monkeypatch.setattr(interactive_pages, "generate_interactive_page", model_code)
    service = ProactiveWebServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=service)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status

        async def seed():
            runtime, store = service.runtime, service.runtime.storage
            record = await runtime.call(store.create, "entries", {
                "content": "昨天阅读，今天尝试提问。", "occurred_time": "2026-11-01 12:00:00"})
            topic = await runtime.call(store.create, "topics", {"name": "阅读方法"})
            await runtime.call(store.relate, {"application_type": "topic", "application_id": topic["id"],
                                             "entry_id": record["id"]})
            await runtime.call(store.publish_file, "topics", topic["id"], "content", "# 阅读方法\n\n原有主题正文")
            review = await runtime.call(store.save_review, {
                "review_type": "daily", "start_date": "2026-11-01", "end_date": "2026-11-01",
                "content": "# 阅读尝试\n\n原有回顾正文",
            }, [record["id"]])
            async with asyncio.timeout(5):
                while not all([(await runtime.call(store.get, table, object_id))["has_interactive_page"]
                               for table, object_id in (("topics", topic["id"]), ("reviews", review["id"]))]):
                    await asyncio.sleep(0.01)
            return record["id"], topic["id"], review["id"]

        record_id, topic_id, review_id = asyncio.run_coroutine_threadsafe(seed(), web._loop).result(8)
        url = status["url"]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(f"{url}/#topics/{topic_id}")
                frame = page.frame_locator(".interactive-page-frame")
                expect(frame.locator("h1")).to_have_text("理解经历的变化")
                page.locator('.interactive-page-frame[data-ready="true"]').wait_for()
                frame.locator("#expand").click()
                expect(frame.locator("#details")).to_be_visible()
                assert page.locator(".interactive-page-frame").get_attribute("sandbox") == "allow-scripts"
                inner = next(item for item in page.frames if item != page.main_frame)
                assert inner.evaluate("(()=>{try{return parent.document.body.tagName}catch(e){return e.name}})()") == "SecurityError"
                assert inner.evaluate("fetch('/api/status').then(()=>false,()=>true)") is True
                topic = httpx.get(f"{url}/api/topics/{topic_id}").json()
                response = httpx.get(url + topic["interactive_page_url"])
                assert response.status_code == 200
                assert "sandbox allow-scripts" in response.headers["content-security-policy"]
                assert "connect-src 'none'" in response.headers["content-security-policy"]
                page.get_by_role("link", name="显示原文字").click()
                expect(page.locator(".topic-reading-content")).to_contain_text("原有主题正文")
                assert page.url.endswith(f"#topics/{topic_id}/text")
                page.goto(f"{url}/#topics/{topic_id}")
                page.locator('.interactive-page-frame[data-ready="true"]').wait_for()
                frame.locator('[data-source-id]').click()
                expect(page).to_have_url(f"{url}/#journal/{record_id}")
                expect(page.locator("body")).to_contain_text("昨天阅读")
                page.goto(f"{url}/#reviews/daily/2026-11-01")
                expect(frame.locator("h1")).to_have_text("理解经历的变化")
                page.get_by_role("link", name="显示原文字").click()
                expect(page.locator(".review-main")).to_contain_text("原有回顾正文")
                page.set_viewport_size({"width": 390, "height": 844})
                page.goto(f"{url}/#topics/{topic_id}")
                expect(frame.locator("h1")).to_have_text("理解经历的变化")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert not errors, errors
                page.screenshot(path=str(tmp_path / "interactive-mobile.png"), full_page=True)
                diagnostics = []
                page.on("console", lambda message: diagnostics.append(message.text)
                        if message.type == "error" else None)
                inner = next(item for item in page.frames if item != page.main_frame)
                inner.evaluate("""() => {
                    const error = new Error('Synthetic extension failure');
                    error.stack = 'Error: Synthetic extension failure\\n'
                        + '    at connect (chrome-extension://example/inpage.js:7:42)';
                    void Promise.reject(error);
                }""")
                expect(page.locator(".interactive-page-frame")).to_have_attribute(
                    "data-error-origin", "extension")
                expect(page.locator(".interactive-page-frame")).not_to_have_attribute("data-failed", "true")
                expect(page.locator(".interactive-page-status")).to_be_hidden()
                expect(page.locator(".interactive-page-frame")).to_have_attribute(
                    "data-error", re.compile("Synthetic extension failure"))
                inner.evaluate("setTimeout(window.failForDiagnostics, 0)")
                expect(page.locator(".interactive-page-frame")).to_have_attribute(
                    "data-error", re.compile("Script error"))
                detail = page.locator(".interactive-page-frame").evaluate(
                    "frame => JSON.parse(frame.dataset.error)")
                # Opaque sandbox origins mask errors from external scripts.
                assert detail["message"] == "Script error."
                inner.evaluate("setTimeout(window.failInlineForDiagnostics, 0)")
                expect(page.locator(".interactive-page-frame")).to_have_attribute(
                    "data-error", re.compile("Synthetic inline failure"))
                detail = page.locator(".interactive-page-frame").evaluate(
                    "frame => JSON.parse(frame.dataset.error)")
                assert detail["kind"] == "error"
                assert detail["message"] == "Uncaught Error: Synthetic inline failure"
                assert detail["filename"] and detail["line"] > 0 and detail["column"] > 0
                assert "Synthetic inline failure" in detail["stack"]
                expect(page.locator(".interactive-page-status")).to_be_visible()
                inner.evaluate("void Promise.reject(new Error('Synthetic promise failure'))")
                expect(page.locator(".interactive-page-frame")).to_have_attribute(
                    "data-error", re.compile("Synthetic promise failure"))
                detail = page.locator(".interactive-page-frame").evaluate(
                    "frame => JSON.parse(frame.dataset.error)")
                assert detail["kind"] == "unhandledrejection"
                assert detail["message"] == "Synthetic promise failure"
                assert "Synthetic promise failure" in detail["stack"]
                assert sum("[Siada interactive page]" in message for message in diagnostics) >= 4
            finally:
                browser.close()
    finally:
        web.stop()