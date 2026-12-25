"""Browser coverage for copying raw Markdown from a journal entry."""

import asyncio

import pytest
from playwright.sync_api import expect, sync_playwright

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig


@pytest.mark.parametrize("desktop", [False, True], ids=["browser", "desktop-bridge"])
def test_journal_copy_writes_raw_markdown(tmp_path, desktop):
    services = ProactiveWebServices(tmp_path, enable_cloud=False)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=services)
    markdown = "# 中文标题\n\n- **保留格式**\n- `a < b` 🌿"
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        entry_id = asyncio.run_coroutine_threadsafe(
            services.journal.save_raw_note("copy-markdown-fixture", markdown),
            web._loop,
        ).result(10)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(permissions=["clipboard-read", "clipboard-write"])
            if desktop:
                page.add_init_script("""() => {
                    const clipboard = navigator.clipboard;
                    const writeText = clipboard.writeText.bind(clipboard);
                    clipboard.writeText = async () => {
                        throw new DOMException('Denied', 'NotAllowedError');
                    };
                    window.siadaDesktop = { conversationOptions: async () => ({}), copyCode: writeText };
                }""")
            page.goto(f"{status['url']}/#journal/{entry_id}")
            copy_button = page.get_by_role("button", name="复制 Markdown", exact=True)
            copy_button.click()
            expect(page.locator("#toast.visible")).to_have_text("已复制 Markdown")
            assert page.evaluate("navigator.clipboard.readText()") == markdown
    finally:
        web.stop()
