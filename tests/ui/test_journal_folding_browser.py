"""Check measured previews and timeline positioning for long notes."""

import asyncio

from playwright.sync_api import expect, sync_playwright

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig


def test_journal_note_folding(tmp_path):
    services = ProactiveWebServices(tmp_path, enable_cloud=False)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=services)
    web.start()
    try:
        status = web.wait_for_listener()

        def save(key, text):
            return asyncio.run_coroutine_threadsafe(
                services.journal.save_raw_note(key, text), web._loop,
            ).result(10)

        short = save("short", "整理下周的阅读计划。")
        long = save("long", "\n\n".join(
            f"第 {i} 天 · 沿河散步，记录沿途的植物和天气变化。" for i in range(1, 41)
        ))
        save("following", "傍晚去图书馆还书。\n\n顺路买一本新的速写本。")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 860})
            page.set_default_timeout(5000)
            page.goto(status["url"] + "/#journal")
            timeline = page.locator(".notebook-index")
            card = timeline.locator(f'[data-entry-id="{long}"]')
            toggle = card.locator(".note-toggle")
            expect(toggle).to_be_visible()
            expect(timeline.locator(f'[data-entry-id="{short}"] .note-toggle')).to_be_hidden()
            expect(card.locator(".journal-card-body")).to_have_count(1)
            card.screenshot(path=tmp_path / "folded.png")
            before = timeline.evaluate("e => e.scrollTop")
            toggle.click()
            expect(toggle).to_have_text("收起全文")
            card.evaluate("e => Promise.all(e.getAnimations({subtree:true}).map(a => a.finished))")
            assert timeline.evaluate("e => e.scrollTop") == before
            toggle.evaluate("e => e.scrollIntoView({block:'center'})")
            assert card.bounding_box()["y"] < timeline.bounding_box()["y"]
            timeline.screenshot(path=tmp_path / "expanded.png")
            toggle.click()
            expect(toggle).to_have_text("展开全文")
            card.evaluate("e => Promise.all(e.getAnimations({subtree:true}).map(a => a.finished))")
            header = timeline.locator(".timeline-date").first.bounding_box()
            assert card.bounding_box()["y"] >= header["y"] + header["height"] - 1
            timeline.screenshot(path=tmp_path / "returned.png")
            page.emulate_media(color_scheme="dark", reduced_motion="reduce")
            page.set_viewport_size({"width": 720, "height": 860})
            body = card.locator(".journal-card-body")
            card.screenshot(path=tmp_path / "dark.png")
            body.evaluate("e => e.textContent = '一行短文字'")
            expect(toggle).to_be_hidden()
            body.evaluate("e => e.textContent = '阅读笔记'.repeat(160)")
            expect(toggle).to_be_visible()
            toggle.press("Enter")
            expect(toggle).to_have_attribute("aria-expanded", "true")
            toggle.press("Space")
            expect(toggle).to_have_attribute("aria-expanded", "false")
            assert page.url.endswith("#journal")
            browser.close()
    finally:
        web.stop()