"""Browser coverage for Journal image preview dismissal and focus."""

import asyncio
from base64 import b64decode

from playwright.sync_api import expect, sync_playwright

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig
from siada.services.proactive.models import NoteAttachment


def test_journal_image_preview_restores_focus_and_closes_on_navigation(tmp_path):
    services = ProactiveWebServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=services)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        image = NoteAttachment(
            kind="image", name="fixture.png", media_type="image/png",
            data=b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jf2sAAAAASUVORK5CYII="
            ),
        )
        entry_id = asyncio.run_coroutine_threadsafe(
            services.journal.save_raw_note("image-preview-fixture", "Image preview fixture", image),
            web._loop,
        ).result(10)
        journal_hash = f"#journal/{entry_id}"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page()
            page.goto(status["url"] + "/#goals")
            page.wait_for_selector(".main-nav")
            page.evaluate("hash => location.hash = hash", journal_hash)
            expect(page).to_have_url(status["url"] + "/" + journal_hash)

            thumbnail = page.get_by_role("button", name="放大查看fixture.png")
            preview = page.locator(".journal-image-dialog")
            close = preview.get_by_role("button", name="关闭图片预览")
            expect(thumbnail).to_be_visible()

            thumbnail.press("Enter")
            expect(close).to_be_focused()
            page.keyboard.press("Escape")
            expect(preview).to_have_count(0)
            expect(thumbnail).to_be_focused()

            thumbnail.click()
            expect(preview).to_be_visible()
            page.mouse.click(5, 5)
            expect(preview).to_have_count(0)
            expect(thumbnail).to_be_focused()

            thumbnail.click()
            expect(close).to_be_focused()
            close.click()
            expect(preview).to_have_count(0)
            expect(thumbnail).to_be_focused()

            thumbnail.click()
            expect(preview).to_be_visible()
            page.go_back()
            expect(page).to_have_url(status["url"] + "/#goals")
            expect(preview).to_have_count(0)
            expect(page.locator("#main-content")).to_be_focused()

            page.go_forward()
            expect(page).to_have_url(status["url"] + "/" + journal_hash)
            expect(preview).to_have_count(0)
            thumbnail.click()
            expect(preview).to_be_visible()
            page.keyboard.press("Meta+k")
            expect(page).to_have_url(status["url"] + "/#talk")
            expect(preview).to_have_count(0)
            expect(page.locator("#talk-input")).to_be_focused()
    finally:
        web.stop()