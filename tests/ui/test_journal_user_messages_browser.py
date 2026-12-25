"""Exercise the real inbox page and daemon routes with a synthetic cloud transport."""

from urllib.parse import parse_qs, urlsplit

import httpx
from playwright.sync_api import expect, sync_playwright

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config import config_loader
from siada.config.config_loader import ClientConfig
from siada.services.proactive.db.journal_db import CloudJournalDBService
from siada.services.proactive.interactive_pages import InteractivePages
from siada.services.proactive.models import ProactiveError
from siada.services.proactive.storage import ProactiveStorage


def test_inbox_routes_are_disabled_in_open_source(tmp_path, monkeypatch):
    monkeypatch.setattr(config_loader, "_HAS_INTERNAL", False)
    monkeypatch.setattr(config_loader, "TODO_COLLABORATION_SUPPORTED", False)
    monkeypatch.setattr(InteractivePages, "start", lambda _worker: None)
    config = ClientConfig(True, 0, enable_cloud=True)
    web = ProactiveWebRuntime(config, tmp_path, services=ProactiveWebServices(tmp_path))
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"] and not status["todo_collaboration_enabled"]
        with httpx.Client(base_url=status["url"], headers={"Origin": status["url"]}) as client:
            for response in (
                client.get("/api/journal/messages/unread-count"),
                client.get("/api/journal/messages"),
                client.put("/api/journal/messages/1/read", json={}),
            ):
                assert response.status_code == 403
                assert response.json()["code"] == "messages_unavailable"
    finally:
        web.stop()


def test_inbox_reads_messages_and_handles_recalled_todo(tmp_path, monkeypatch):
    monkeypatch.setattr(config_loader, "_HAS_INTERNAL", True)
    monkeypatch.setattr(config_loader, "TODO_COLLABORATION_SUPPORTED", True)
    monkeypatch.setattr(InteractivePages, "start", lambda _worker: None)
    common = {"sender_user_id": "alice", "recipient_user_id": "bob", "sent_at": "2026-12-18T04:00:00.000Z"}
    rows = [
        {**common, "id": 3, "read_status": 0, "message_type": "todo_share",
         "message_body": {"entity_id": 7, "entity_message": "核对计划", "entity_status": "available"}},
        {**common, "id": 2, "read_status": 0, "message_type": "text", "message_body": {"text": "<b>周报</b>"}},
        {**common, "id": 1, "read_status": 0, "message_type": "todo_share", "sent_at": "2026-12-17T15:59:00Z",
         "message_body": {"entity_id": 9, "entity_message": "旧待办", "entity_status": "unavailable"}},
    ]
    writes = []

    def cloud_request(method, path, body):
        url = urlsplit(path)
        if path == "/messages/unread-count":
            return {"unread_count": sum(row["read_status"] == 0 for row in rows)}
        if url.path == "/messages":
            unread = parse_qs(url.query)["filter"] == ["unread"]
            return {"items": [row for row in rows if not unread or not row["read_status"]], "next_cursor": None}
        if method == "PUT":
            assert body == {}
            message_id = int(path.split("/")[2])
            writes.append(message_id)
            next(row for row in rows if row["id"] == message_id)["read_status"] = 1
            return {"id": message_id, "read_status": 1}
        if path == "/execute":
            if body["resultMode"] == "one" and "goal_progress" in body["sql"]:
                rows[0]["message_body"]["entity_status"] = "unavailable"
                return {"row": None}
            return {"rows": [], "value": 0, "row": None}
        raise ProactiveError("not_found", "Fixture route unavailable.", 404)

    monkeypatch.setattr(ProactiveStorage, "_open_journal_db", lambda _store: CloudJournalDBService(cloud_request))
    config = ClientConfig(True, 0, enable_cloud=True)
    services = ProactiveWebServices(tmp_path, enable_cloud=True)
    web = ProactiveWebRuntime(config, tmp_path, services=services)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"] and status["todo_collaboration_enabled"]
        with httpx.Client(base_url=status["url"], headers={"Origin": status["url"]}) as client:
            assert client.put("/api/journal/messages/1/read", json={"user_id": "alice"}).status_code == 422
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page()
            page.add_init_script("""window.siadaDesktop = {
                conversationOptions: async () => ({}),
                account: async () => ({ username: 'bob' }),
            };""")
            page.goto(status["url"] + "/#journal")
            footer = page.locator(".workspace-rail-bottom")
            expect(footer.get_by_role("button", name="bob")).to_be_visible()
            expect(page.locator(".main-nav [data-message-link]")).to_have_count(0)
            bell = footer.get_by_role("link", name="消息，3 条未读")
            expect(bell.locator("svg")).to_be_visible()
            expect(bell.locator("[data-message-count]")).to_have_css("color", "rgb(179, 38, 54)")
            bell.click()
            expect(page.get_by_text("旧待办", exact=True)).to_be_visible()
            expect(page.locator(".jm-day")).to_have_count(2)
            expect(page.locator(".jm-day time")).to_have_text(["12:00", "12:00", "23:59"])
            old = page.locator(".journal-message").filter(has_text="旧待办")
            read = old.get_by_role("button", name="标记已读")
            for width, mode in [(480, "dark"), (1280, "light")]:
                page.set_viewport_size({"width": width, "height": 800})
                page.emulate_media(color_scheme=mode)
                old.hover()
                expect(read).to_have_css("opacity", "1")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                page.screenshot(path=tmp_path / f"messages-{mode}.png")
            read.focus()
            read.press("Enter")
            expect(page.locator(".journal-message-filters [data-message-count]")).to_have_text("2")
            expect(read).to_have_count(0)
            expect(page.locator(".journal-message").filter(has_text="旧待办").get_by_role("link")).to_have_count(0)
            page.get_by_role("navigation", name="消息筛选").get_by_role("link", name="未读").click()
            expect(page.get_by_text("旧待办", exact=True)).to_have_count(0)
            page.get_by_text("<b>周报</b>", exact=True).click()
            expect(page.get_by_role("dialog").get_by_text("<b>周报</b>", exact=True)).to_be_visible()
            page.keyboard.press("Escape")
            expect(footer.get_by_role("link", name="消息，1 条未读")).to_be_visible()
            link = page.get_by_role("link", name="打开待办")
            expect(link).to_have_attribute("href", "#progress/7")
            page.get_by_role("link", name="打开待办").click()
            expect(page.locator("#toast.visible")).to_contain_text("待办已不可用")
            expect(page.get_by_text("消息已全部读完")).to_be_visible()
            expect(footer.get_by_role("link", name="消息", exact=True).locator("[data-message-count]")).to_be_hidden()
            page.get_by_role("navigation", name="消息筛选").get_by_role("link", name="全部消息").click()
            expect(page.get_by_text("核对计划", exact=True)).to_be_visible()
            expect(page.get_by_role("link", name="打开待办")).to_have_count(0)
            assert writes == [1, 2, 3]
            browser.close()
    finally:
        web.stop()