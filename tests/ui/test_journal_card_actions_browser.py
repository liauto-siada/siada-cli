"""Browser coverage for the icon-only actions on journal timeline cards."""

import asyncio

from playwright.sync_api import expect, sync_playwright

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig


def test_journal_card_actions_are_icon_only(tmp_path):
    services = ProactiveWebServices(tmp_path, enable_cloud=False)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=services)
    web.start()
    try:
        status = web.wait_for_listener()
        entry_id = asyncio.run_coroutine_threadsafe(
            services.journal.save_raw_note("card-actions", "todo：深色模式测试"), web._loop,
        ).result(10)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 860})
            page.goto(status["url"] + "/#journal")
            card = page.locator(f'.journal-card[data-entry-id="{entry_id}"]')
            expect(card).to_be_visible()
            expect(card.locator(".journal-card-meta .icon-link")).to_have_count(0)
            actions = card.locator(".journal-card-actions > button")
            expect(actions).to_have_count(3)
            for index, label in enumerate(["标为重要", "编辑这条记录", "删除这条记录"]):
                button = actions.nth(index)
                expect(button).to_have_attribute("aria-label", label)
                assert button.inner_text().strip() == ""
                box = button.bounding_box()
                assert box and (round(box["width"]), round(box["height"])) == (29, 29)
            actions.nth(0).hover()
            expect(actions.nth(0).locator(".capture-tooltip")).to_have_text("标为重要")
            expect(actions.nth(0).locator(".capture-tooltip")).to_have_css("opacity", "1")
            card.locator(".journal-card-body").click()
            page.wait_for_url(f"**/#journal/{entry_id}")
            browser.close()
    finally:
        web.stop()
