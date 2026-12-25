"""Verify the shipped Journal layout and status updates."""

import asyncio
import shutil
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig


def test_journal_composer_width_and_rail_order(tmp_path):
    if not (shutil.which("google-chrome") or
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome").is_file()):
        pytest.skip("Chrome is required")
    web = ProactiveWebRuntime(
        ClientConfig(True, 0), tmp_path, services=ProactiveWebServices(tmp_path),
    )
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page(
                    viewport={"width": 1280, "height": 900}, reduced_motion="no-preference",
                )
                page.goto(status["url"] + "/#journal")
                composer = page.locator(".journal-composer")
                sidebar = page.locator("#journal-sidebar")
                rail = sidebar.locator(".journal-rail")
                results = page.locator(".journal-results")
                expect(rail).to_be_visible()
                expect(composer).to_be_visible()
                assert composer.bounding_box()["width"] == pytest.approx(results.bounding_box()["width"])
                assert composer.bounding_box()["x"] == pytest.approx(results.bounding_box()["x"])
                assert sidebar.bounding_box()["x"] + sidebar.bounding_box()["width"] <= composer.bounding_box()["x"]
                expected_order = ["calendar-card", "topics-card"]
                card_order = "(cards) => cards.map(card => [...card.classList].find(name => name !== 'card'))"
                assert rail.locator(":scope > .card").evaluate_all(card_order) == expected_order
                calendar = rail.locator(".calendar-card").bounding_box()
                search = page.locator(".journal-search-box")
                filter_button = page.get_by_role("button", name="筛选笔记类型")
                box = search.bounding_box()
                assert box["y"] > filter_button.bounding_box()["y"]
                assert box["x"] == pytest.approx(calendar["x"])
                assert box["width"] == pytest.approx(calendar["width"])
                search.locator("input").focus()
                assert search.bounding_box()["width"] == pytest.approx(box["width"])

                page.set_viewport_size({"width": 390, "height": 844})
                page.get_by_role("button", name="折叠随手记侧栏").click()
                expect(rail).to_be_hidden()
                assert composer.evaluate("""element => {
                    const grid = element.parentElement;
                    const style = getComputedStyle(grid);
                    const availableWidth = grid.clientWidth
                        - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
                    return Math.abs(element.getBoundingClientRect().width - availableWidth) <= 1;
                }""")
                editor = composer.locator("[data-capture-editor]")
                footer = composer.locator(".capture-footer")
                empty_height = editor.bounding_box()["height"]
                empty_footer_top = footer.bounding_box()["y"]
                editor.focus()
                assert editor.bounding_box()["height"] == empty_height
                editor.press_sequentially("First line")
                for text in ("Second line", "Third line"):
                    editor.press("Enter")
                    editor.press_sequentially(text)
                three_line_height = editor.bounding_box()["height"]
                assert three_line_height > empty_height
                assert footer.bounding_box()["y"] - empty_footer_top == pytest.approx(
                    three_line_height - empty_height,
                )
                expect(composer.get_by_role("button", name="保存", exact=True)).to_be_in_viewport()

                editor.fill("自动折行" * 16)
                assert editor.bounding_box()["height"] > empty_height
                editor.fill("长文本" * 320)
                capped_height = editor.bounding_box()["height"]
                assert three_line_height < capped_height < 200
                assert editor.evaluate("element => element.scrollHeight > element.clientHeight")
                editor.select_text()
                editor.press("Backspace")
                assert editor.bounding_box()["height"] == empty_height
                assert footer.bounding_box()["y"] == empty_footer_top
                page.get_by_role("button", name="展开随手记侧栏").click()
                expect(rail).to_be_visible()
                assert rail.locator(":scope > .card").evaluate_all(card_order) == expected_order
            finally:
                browser.close()
    finally:
        web.stop()


@pytest.mark.parametrize("view", ["list", "detail"])
def test_journal_status_polls_after_save_until_all_notes_are_done(tmp_path, monkeypatch, view):
    if not (shutil.which("google-chrome") or
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome").is_file()):
        pytest.skip("Chrome is required")

    finish_recording = Event()
    finish_generation = Event()

    async def recording_model(*args, **kwargs):
        assert await asyncio.to_thread(finish_recording.wait, 20)
        return {"occurred_time": None}

    async def production_model(*args, **kwargs):
        assert await asyncio.to_thread(finish_generation.wait, 20)
        return {}

    class JournalServices(ProactiveWebServices):
        def start(self):
            self.journal.model = recording_model
            self.production.agent = production_model
            self.runtime.start()

    monkeypatch.setattr(
        "siada.services.proactive.business_services.journal.get_conf_value", lambda *args: False,
    )
    service = JournalServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=service)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        storage = service.runtime.storage
        status_route = "/api/entries/generation-status"

        def set_status(entry_id, value):
            with storage.transaction() as db:
                db.write("UPDATE entries SET application_generation_status=? WHERE id=?", (value, entry_id))

        def is_status_response(response):
            return urlsplit(response.url).path == status_route and response.ok

        with sync_playwright() as playwright, playwright.chromium.launch(channel="chrome", headless=True) as browser:
            page = browser.new_page(color_scheme="light" if view == "list" else "dark")
            requests = []
            page.on("request", lambda request: requests.append(urlsplit(request.url).path))
            page.goto(status["url"] + "/#journal")
            composer = page.locator(".journal-composer")
            editor = composer.locator("[data-capture-editor]")
            expect(composer).to_be_visible()
            page.wait_for_timeout(2500)
            assert status_route not in requests

            editor.fill("Synthetic note")
            with page.expect_response(is_status_response) as first_poll:
                composer.get_by_role("button", name="保存", exact=True).click()
            entries = first_poll.value.json()["entries"]
            assert len(entries) == 1
            entry_id = next(iter(entries))
            assert entries[entry_id] == "pending"
            card = page.locator(f'article[data-entry-id="{entry_id}"]')
            badge = f'[data-entry-generation-id="{entry_id}"]'
            expect(card.locator(badge)).to_have_text("未生成")

            editor.fill("Keep my next draft")
            finish_recording.set()
            expect(card.locator(badge)).to_have_text("生成中")
            expect(editor).to_be_focused()
            expect(editor).to_have_text("Keep my next draft")

            target = card
            if view == "detail":
                card.locator("[data-card-link]").click()
                target = page.locator(".journal-record-detail")
                target.get_by_role("button", name="编辑").click()
                editor = target.locator("[data-capture-editor]")
                editor.fill("Keep my note edit")
            expect(target.locator(badge)).to_have_text("生成中")
            draft = editor.inner_text()
            editor.press("Home")
            editor.press("ArrowRight")
            editor.evaluate("""element => {
                window.pollEditor = element;
                window.pollForm = element.closest('form');
                window.pollCaret = getSelection().anchorOffset;
            }""")
            expect(target.locator(".journal-application-links")).to_have_count(0)

            note_id = int(entry_id)
            goal = storage.create("goals", {"title": "Generated goal"})
            topic = storage.create("topics", {"name": "Generated topic"})
            storage.relate({"application_type": "goal", "application_id": goal["id"], "entry_id": note_id},
                           expected_versions={("goals", goal["id"]): goal["row_version"]})
            storage.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": note_id})
            other_id = storage.create("entries", {"content": "Another note outside the detail view"})["id"]
            requests.clear()
            finish_generation.set()
            with page.expect_response(
                lambda response: is_status_response(response)
                and response.json()["entries"].get(entry_id) == "completed",
            ) as unfinished_poll:
                expect(target.locator(badge)).to_be_hidden()
            payload = unfinished_poll.value.json()
            assert payload["unfinished"] is True
            assert set(payload["application_references"]) == {entry_id}
            goal_link = target.get_by_role("link", name="目标 · Generated goal")
            topic_link = target.get_by_role("link", name="笔记本 · Generated topic")
            expect(goal_link).to_be_visible()
            expect(goal_link).to_have_attribute("href", f"#goals/{goal['id']}")
            expect(topic_link).to_be_visible()
            expect(topic_link).to_have_attribute("href", f"#topics/{topic['id']}")
            expect(editor).to_be_focused()
            expect(editor).to_have_text(draft)
            assert editor.evaluate("""element => element === window.pollEditor
                && element.closest('form') === window.pollForm
                && getSelection().anchorOffset === window.pollCaret""")
            assert not {"/", "/api/entries", f"/api/entries/{entry_id}"} & set(requests)
            with page.expect_response(is_status_response) as completed_poll:
                set_status(other_id, "completed")
            assert completed_poll.value.json()["unfinished"] is False
            request_count = requests.count(status_route)
            page.wait_for_timeout(2500)
            assert requests.count(status_route) == request_count

            page.goto(status["url"] + "/#journal")
            editor = composer.locator("[data-capture-editor]")
            expect(editor).to_be_visible()
            editor.fill("A new save restarts polling")
            finish_recording.clear()
            with page.expect_response(is_status_response) as restarted_poll:
                composer.get_by_role("button", name="保存", exact=True).click()
            assert restarted_poll.value.json()["unfinished"] is True
    finally:
        finish_recording.set()
        finish_generation.set()
        web.stop()