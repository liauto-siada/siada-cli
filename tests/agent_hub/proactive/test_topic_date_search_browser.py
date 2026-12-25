"""Verify date-linked topic discovery against shipped pages and real storage."""

import asyncio
from datetime import date, timedelta

from playwright.sync_api import expect, sync_playwright

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig


def test_journal_recent_topics_and_date_switching(tmp_path, monkeypatch):
    service = ProactiveWebServices(tmp_path, enable_cloud=False)
    monkeypatch.setattr(service, "start", lambda: service.runtime.start())
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=service)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        today = date.today()
        yesterday = today - timedelta(days=1)
        empty_day = today - timedelta(days=2)

        def seed():
            store = service.runtime.storage
            topics = [store.create("topics", {"name": f"Topic {i:02}"}) for i in range(12)]
            newest = store.create("topics", {"name": "Newest"})
            boundary = store.create("topics", {"name": "Midnight"})
            entry = store.create("entries", {"content": "Selected day's note",
                                            "occurred_time": f"{empty_day} 12:00:00"})
            other = store.create("entries", {"content": "Other day's note",
                                            "important": True,
                                            "occurred_time": f"{today} 12:00:00"})
            undated = store.create("entries", {"content": "Note without an occurrence time"})
            store.relate({"application_type": "topic", "application_id": newest["id"],
                          "entry_id": entry["id"]})
            store.publish_file("topics", topics[-1]["id"], "content", "# Saved topic\n\nExisting body.")
            with store.transaction() as db:
                # Equal timestamps require the existing ID tie-breaker.
                db.write("UPDATE topics SET updated_at=?", (f"{yesterday} 23:59:59",))
                db.write("UPDATE topics SET updated_at=? WHERE id=?", (f"{today} 12:00:00", newest["id"]))
                db.write("UPDATE topics SET updated_at=? WHERE id=?", (f"{today} 00:00:00", boundary["id"]))
                db.write("UPDATE entries SET create_time=? WHERE id=?", (f"{yesterday} 10:00:00", entry["id"]))
                db.write("UPDATE entries SET create_time=? WHERE id=?", (f"{yesterday} 09:00:00", other["id"]))
                db.write("UPDATE entries SET create_time=? WHERE id=?", (f"{today} 11:00:00", undated["id"]))
            return topics

        topics = asyncio.run_coroutine_threadsafe(
            service.runtime.call(seed), web._loop).result(8)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(status["url"] + "/#journal")
                rail = page.locator(".journal-rail .topics-card")
                links = rail.locator(".topic-rail-link")
                expect(rail.locator("h3")).to_have_text("最近在想的事")
                expect(links).to_have_count(10)
                expect(links.first).to_have_text("Newest")
                expect(links.nth(1)).to_have_text("Midnight")
                expect(links.nth(2)).to_have_text("Topic 11")
                expect(page.get_by_role("combobox", name="时间线排序")).to_have_count(0)
                timeline = page.locator("#journal-timeline")
                notes = timeline.locator(".journal-card .journal-card-body")
                expect(timeline.locator(".timeline-day-label")).to_have_text([
                    f"{today.month}月{today.day}日",
                    f"{yesterday.month}月{yesterday.day}日",
                ])
                expect(notes).to_have_text(
                    ["Note without an occurrence time", "Selected day's note", "Other day's note"])
                expect(timeline.locator(".journal-timeline-time")).to_have_text(["11:00", "10:00", "09:00"])

                def select(day):
                    # Use the actual month controls, including month/year boundaries.
                    offset = (day.year - today.year) * 12 + day.month - today.month
                    for _ in range(-offset):
                        page.locator('[data-action="calendar-prev"]').click()
                    calendar_day = page.locator(f'.calendar-day[data-value="{day}"]')
                    count = {yesterday: 2, today: 1}.get(day, 0)
                    today_label = "今天，" if day == today else ""
                    label = f"{day}，{today_label}{count} 条随手记"
                    expect(calendar_day).to_have_attribute("aria-label", label)
                    calendar_day.click()
                    for _ in range(-offset):
                        page.locator('[data-action="calendar-next"]').click()
                    expect(rail.locator("h3")).to_have_text(
                        f"{day.year}年{day.month}月{day.day}日在想的事")

                select(yesterday)
                expect(links).to_have_count(12)
                expect(links.first).to_have_text("Topic 11")
                expect(notes).to_have_text(
                    ["Selected day's note", "Other day's note"])
                links.first.click()
                expect(page).to_have_url(status["url"] + f"/#topics/{topics[-1]['id']}")
                expect(page.locator(".topic-reading-content")).to_contain_text("Existing body.")
                page.locator('.main-nav a[href="#journal"]').click()
                expect(links).to_have_count(12)
                select(today)
                expect(links).to_have_count(2)
                expect(links.first).to_have_text("Newest")
                expect(notes).to_have_text(
                    ["Note without an occurrence time"])
                select(empty_day)
                expect(links).to_have_count(0)
                expect(rail).to_contain_text("这一天没有更新的主题")
                expect(timeline.locator(".journal-card")).to_have_count(0)
                timeline.locator(".active-filter").get_by_role("button", name="清除筛选").click()
                expect(rail.locator("h3")).to_have_text("最近在想的事")
                expect(links).to_have_count(10)

                # Reload failure is explicit, then the retry reads the real endpoint.
                page.route("**/api/topics", lambda route: route.fulfill(
                    status=503, content_type="application/json", body='{"message":"Index unavailable"}'))
                page.reload()
                expect(rail.locator("[role=alert]")).to_contain_text("Index unavailable")
                page.unroute("**/api/topics")
                rail.locator('[data-action="fp-reload"]').click()
                expect(links).to_have_count(10)
                page.set_viewport_size({"width": 390, "height": 844})
                page.get_by_role("button", name="折叠随手记侧栏").click()
                page.get_by_role("button", name="展开随手记侧栏").click()
                select(yesterday)
                expect(links).to_have_count(12)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                expect(notes).to_have_text(["Selected day's note", "Other day's note"])
                assert not errors, errors
            finally:
                browser.close()
    finally:
        web.stop()