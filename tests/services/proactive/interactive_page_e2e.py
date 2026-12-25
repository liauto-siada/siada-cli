"""Opt-in real-model page generation with isolated synthetic notebook data."""

import asyncio
import json
import logging
import tempfile
from pathlib import Path
from time import perf_counter

import pytest
from playwright.sync_api import expect, sync_playwright

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig


def run_all():
    logging.basicConfig(level=logging.INFO)
    started = perf_counter()
    data_root = Path(tempfile.mkdtemp(prefix="siada-interactive-e2e-"))
    service = ProactiveWebServices(data_root)
    web = ProactiveWebRuntime(ClientConfig(True, 0), data_root, services=service)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status

        async def prepare():
            runtime, store = service.runtime, service.runtime.storage
            entries = []
            for day, text in (
                ("01", "我先用逐页阅读的方式学新知识。读完以后能复述句子，但遇到新问题不知道怎么使用。"),
                ("03", "我改成先列问题，再带着问题阅读。更容易判断哪些内容有用，但仍然缺少实践。"),
                ("05", "我用一个小项目验证读到的知识。遇到问题再回到资料中找答案，发现有些原先理解需要修正。"),
            ):
                entries.append(await runtime.call(store.create, "entries", {
                    "content": text, "occurred_time": f"2026-11-{day} 12:00:00"}))
            topic = await runtime.call(store.create, "topics", {"name": "学习方法从阅读到实践"})
            for entry in entries:
                await runtime.call(store.relate, {"application_type": "topic", "application_id": topic["id"],
                                                 "entry_id": entry["id"]})
            await runtime.call(store.publish_file, "topics", topic["id"], "content",
                "# 学习方法从阅读到实践\n\n"
                "学习方式经历了三个阶段：逐页阅读、带问题阅读、用项目验证。"
                "每次变化都回应了前一种方式暴露的问题：能复述但不会用，能筛选但缺少验证，"
                "再通过实践发现并修正理解。\n\n"
                + "\n".join(f"[阶段 {index} 的依据](#journal/{entry['id']})" for index, entry in enumerate(entries, 1)))
            async with asyncio.timeout(600):
                while True:
                    current = await runtime.call(store.get, "topics", topic["id"])
                    cached = service.interactive_pages.state.get(f"topic:{topic['id']}", {})
                    if current["has_interactive_page"]:
                        return current, cached
                    if cached.get("error"):
                        raise AssertionError(f"Page production failed: {cached['error']}")
                    if cached.get("handled_hash") and not cached.get("decision", {}).get("should_update"):
                        raise AssertionError(f"Sample rejected: {cached['decision']}")
                    await asyncio.sleep(0.2)

        topic, cache = asyncio.run_coroutine_threadsafe(prepare(), web._loop).result(620)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(f"{status['url']}/#topics/{topic['id']}")
                frame = page.frame_locator(".interactive-page-frame")
                expect(frame.locator("body")).to_contain_text("阅读", timeout=15000)
                page.locator('.interactive-page-frame[data-ready="true"]').wait_for()
                inner = next(item for item in page.frames if item != page.main_frame)
                source_count = frame.locator('[data-source-id], a[href^="#journal/"]').count()
                assert source_count, "The real generated page must link to original evidence."
                controls = frame.locator("button:not([data-source-id]), input, select, details summary")
                assert controls.count(), "The real generated page must have interactive controls."
                # A real click runs generated JavaScript. Review the result and exported screenshots
                # for semantic usefulness; the generic runner cannot infer every intended interaction.
                control = controls.first
                control.click()
                assert not errors, errors
                assert inner.evaluate("document.documentElement.scrollWidth <= innerWidth")
                page.screenshot(path=str(data_root / "desktop.png"), full_page=True)
                page.set_viewport_size({"width": 390, "height": 844})
                assert inner.evaluate("document.documentElement.scrollWidth <= innerWidth")
                page.screenshot(path=str(data_root / "mobile.png"), full_page=True)
                source = frame.locator('[data-source-id], a[href^="#journal/"]').first
                source_id = source.get_attribute("data-source-id") or source.get_attribute("href")[9:]
                source.click()
                expect(page).to_have_url(f"{status['url']}/#journal/{source_id}")
            finally:
                browser.close()
        print(json.dumps({"passed": True, "cases": 1, "seconds": round(perf_counter() - started, 2),
                          "data_root": str(data_root), "code": str(data_root / "proactive" / cache["folder"]),
                          "decision": cache["decision"]}, ensure_ascii=False), flush=True)
    finally:
        web.stop()


@pytest.mark.e2e
def test_real_interactive_page():
    run_all()


if __name__ == "__main__":
    run_all()