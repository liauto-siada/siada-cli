"""Browser coverage for the Journal activity heatmap and timeline tracking."""

import asyncio

from playwright.sync_api import expect, sync_playwright

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig


def test_journal_calendar_counts_and_tracks_timeline(tmp_path):
    services = ProactiveWebServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=services)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status

        def seed_entries():
            store = services.runtime.storage
            for day, count in (
                ("2025-02-07", 1),
                ("2025-02-06", 2),
                ("2025-02-05", 5),
                ("2025-01-30", 22),
            ):
                for number in range(count):
                    entry = store.create("entries", {"content": f"日历浏览器测试 {day} #{number}"})
                    with store.transaction() as db:
                        db.write("UPDATE entries SET create_time=? WHERE id=?", (f"{day} 12:{number:02d}:00", entry["id"]))

        asyncio.run_coroutine_threadsafe(services.runtime.call(seed_entries), web._loop).result(10)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(
                viewport={"width": 1280, "height": 800}, reduced_motion="reduce", color_scheme="light"
            )
            page.goto(status["url"] + "/#journal")
            calendar = page.locator("#journal-sidebar .calendar-card")
            timeline = page.locator(".notebook-index")

            def day_button(day):
                return calendar.locator(f'[data-value="{day}"]')

            def scroll_to_day(day):
                timeline.evaluate("""(list, day) => {
                    const group = list.querySelector(`[data-journal-day="${day}"]`);
                    const inset = parseFloat(getComputedStyle(group.firstElementChild).insetBlockStart) || 0;
                    list.scrollTop += group.getBoundingClientRect().top
                        - list.getBoundingClientRect().top - inset + 2;
                }""", day)

            expect(calendar.locator(".calendar-grid")).to_have_attribute("data-month", "2025-02")
            expect(day_button("2025-02-07")).to_have_attribute("aria-current", "date")
            expect(day_button("2025-02-04")).to_have_attribute("title", "2025-02-04，0 条随手记")
            colors = ("rgb(218, 242, 223)", "rgb(165, 223, 177)", "rgb(98, 185, 121)", "rgb(39, 121, 67)")
            expect(calendar.locator(".calendar-heat-legend")).to_have_count(0)
            for day, level, count in (("2025-02-07", 1, 1), ("2025-02-06", 2, 2), ("2025-02-05", 3, 5)):
                button = day_button(day)
                expect(button).to_have_attribute("data-heat", str(level))
                expect(button).to_have_attribute("title", f"{day}，{count} 条随手记")
                expect(button).to_have_css("background-color", colors[level - 1])
                expect(button).to_have_css("color", "rgb(17, 17, 17)")

            scroll_to_day("2025-02-05")
            expect(day_button("2025-02-05")).to_have_attribute("aria-current", "date")
            scroll_to_day("2025-01-30")
            january = day_button("2025-01-30")
            expect(calendar.locator(".calendar-header strong")).to_have_text("2025 年 1 月")
            expect(january).to_have_attribute("aria-current", "date")
            expect(january).to_have_attribute("data-heat", "4")
            expect(january).to_have_css("background-color", colors[3])
            expect(january).to_have_css("color", "rgb(255, 255, 255)")
            expect(january).to_have_attribute("title", "2025-01-30，22 条随手记")
            expect(timeline.locator('[data-journal-day="2025-01-30"] [data-entry-id]')).to_have_count(12)
            expect(timeline.locator(".active-filter")).to_have_count(0)

            page.emulate_media(color_scheme="dark")
            expect(january).to_have_css("background-color", "rgb(129, 206, 145)")
            expect(january).to_have_css("color", "rgb(16, 45, 24)")
            page.emulate_media(color_scheme="light")

            scroll_top = timeline.evaluate("list => list.scrollTop")
            calendar.get_by_role("button", name="下个月").click()
            expect(calendar.locator(".calendar-header strong")).to_have_text("2025 年 2 月")
            assert timeline.evaluate("list => list.scrollTop") == scroll_top
            scroll_to_day("2025-02-06")
            expect(day_button("2025-02-06")).to_have_attribute("aria-current", "date")
            day_button("2025-02-05").click()
            expect(day_button("2025-02-05")).to_have_attribute("aria-pressed", "true")
            expect(timeline.locator("[data-journal-day]")).to_have_count(1)
            expect(timeline.locator("[data-entry-id]")).to_have_count(5)

            page.set_viewport_size({"width": 600, "height": 800})
            expect(calendar).to_be_hidden()
            page.get_by_role("button", name="展开随手记侧栏").click()
            page.get_by_role("button", name="折叠随手记侧栏").click()
            expect(calendar).to_be_hidden()
            page.get_by_role("button", name="展开随手记侧栏").click()
            expect(day_button("2025-02-05")).to_have_attribute("aria-current", "date")
            expect(day_button("2025-02-05")).to_have_attribute("data-heat", "3")
            browser.close()
    finally:
        web.stop()