"""Navigate shipped pages through real HTTP, SQLite and Chrome."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from playwright.sync_api import expect, sync_playwright

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig
from siada.services.proactive.tags import TagService


@pytest.mark.parametrize("desktop", [False, True], ids=["web", "desktop"])
def test_workspace_rail_keeps_conversation_dimensions_across_pages(tmp_path, desktop):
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
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.set_default_timeout(3500)
                if desktop:
                    page.add_init_script("window.siadaDesktop = {conversationOptions: async () => ({})}")
                page.goto(status["url"] + "/#talk")
                rail = page.locator(".workspace-rail")
                nav = rail.get_by_role("navigation", name="主导航")
                expect(nav.get_by_role("link", name="对话")).to_have_attribute("aria-current", "page")
                grip = rail.get_by_role("button", name="调整主导航宽度")
                grip.dispatch_event("keydown", {"key": "ArrowRight"})
                expect(rail).to_have_css("width", "192px")
                measure = """() => {
                    const rail = document.querySelector(".workspace-rail");
                    return {
                        bounds: rail.getBoundingClientRect().toJSON(),
                        wordmark: rail.querySelector(".workspace-wordmark")?.getBoundingClientRect().toJSON(),
                        firstLink: rail.querySelector('a[href="#talk"]').getBoundingClientRect().toJSON(),
                        firstIcon: rail.querySelector('a[href="#talk"] svg').getBoundingClientRect().toJSON(),
                        firstLabel: rail.querySelector('a[href="#talk"] .siada-journal-nav-label').getBoundingClientRect().toJSON(),
                        background: getComputedStyle(rail).background,
                    };
                }"""
                conversation_rail = page.evaluate(measure)
                if desktop:
                    assert conversation_rail["wordmark"]["x"] == 13
                    assert conversation_rail["wordmark"]["y"] == 40
                    assert conversation_rail["firstIcon"]["x"] == 10
                    assert conversation_rail["firstLink"]["y"] == 80
                    assert (
                        conversation_rail["firstIcon"]["x"] - conversation_rail["firstLink"]["x"]
                        == conversation_rail["firstLabel"]["x"]
                        - (conversation_rail["firstIcon"]["x"] + conversation_rail["firstIcon"]["width"])
                        == 5
                    )
                    header = page.locator(".conversation-room-header")
                    fold = page.locator(".conversation-sidebar-top button")
                    expect(header).to_have_css("height", "40px")
                    fold_box = fold.bounding_box()
                    fold_center = fold_box["y"] + fold_box["height"] / 2
                    for selector in (".conversation-navigation button", "h1",
                                     ".conversation-connection", ".conversation-fullscreen-toggle"):
                        for control in header.locator(selector).all():
                            box = control.bounding_box()
                            assert box["y"] + box["height"] / 2 == pytest.approx(fold_center)

                for label in ("随手记", "目标", "回顾", "笔记本", "对话"):
                    link = nav.get_by_role("link", name=label, exact=True)
                    link.click()
                    expect(link).to_have_attribute("aria-current", "page")
                    assert page.evaluate(measure) == conversation_rail
            finally:
                browser.close()
    finally:
        web.stop()


@pytest.mark.parametrize("count", [0, 1, 10, 11])
def test_tag_topic_navigation_limits_and_details(tmp_path, monkeypatch, count):
    from siada.services.proactive import interactive_pages

    monkeypatch.setattr(interactive_pages, "decide_interactive_page",
                        AsyncMock(return_value={"should_update": False, "reason": "Text is enough."}))
    service = ProactiveWebServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=service)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status

        def seed():
            store = service.runtime.storage
            tags = TagService(store)
            labels = [tags.execute({"operation": "create", "name": f"标签 {i + 1:02}"})["tag"]
                      for i in range(count)]
            goal_tag = tags.execute({"operation": "create", "name": "仅关联目标"})["tag"]
            tags.execute({"operation": "create", "name": "未关联"})
            goal = store.create("goals", {"title": "Goal"})
            tags.execute({"operation": "link", "tag_id": goal_tag["id"],
                          "application_type": "goal", "application_id": goal["id"]})
            topics = [store.create("topics", {"name": f"主题 {i + 1:02}"}) for i in range(count)]
            for topic in topics:
                tags.execute({"operation": "link", "tag_id": labels[0]["id"],
                              "application_type": "topic", "application_id": topic["id"]})
            for label, topic in zip(labels[1:], topics[1:]):
                tags.execute({"operation": "link", "tag_id": label["id"],
                              "application_type": "topic", "application_id": topic["id"]})
            if topics:
                store.publish_file("topics", topics[-1]["id"], "content", "# Existing detail\n\nSaved body.")
            with store.transaction() as db:
                db.write("UPDATE tags SET updated_at='2026-01-01 00:00:00'")
                db.write("UPDATE topics SET updated_at='2026-02-01 00:00:00'")
                db.write("UPDATE application_tag_relations SET create_time='2026-02-01 00:00:00'")
                if labels:
                    db.write("UPDATE tags SET updated_at='2026-03-01 00:00:00' WHERE id=?", (labels[0]["id"],))
                db.write("UPDATE tags SET updated_at='2026-04-01 00:00:00' WHERE name IN ('仅关联目标', '未关联')")
            return goal_tag, topics

        goal_tag, topics = asyncio.run_coroutine_threadsafe(
            service.runtime.call(seed), web._loop).result(8)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(status["url"] + "/#journal")
                menu = page.locator('[data-action="fp-toggle-navigation"]')
                expect(menu).to_have_attribute("aria-expanded", "false")
                if count == 1:
                    nav = page.get_by_role("navigation", name="主导航", exact=True)
                    expect(nav.locator(".siada-journal-nav-primary")).to_have_text(["对话", "随手记"])
                    expect(nav.locator(".siada-journal-nav-secondary")).to_have_text(["目标", "回顾", "笔记本"])
                    expect(menu).to_have_css("padding-inline-start", "26px")
                    nav.get_by_role("button", name="收起随手记导航").click()
                    expect(menu).to_be_hidden()
                    nav.get_by_role("button", name="展开随手记导航").click()
                    expect(menu).to_be_visible()
                    grip = page.get_by_role("button", name="调整主导航宽度")
                    seam = grip.bounding_box()
                    page.mouse.move(seam["x"] + 4, seam["y"] + 400)
                    page.mouse.down()
                    page.mouse.move(seam["x"] - 60, seam["y"] + 400)
                    page.mouse.up()
                    expect(menu).to_be_hidden()
                    grip.press("ArrowRight")
                    for _ in range(5):
                        grip.press("ArrowRight")
                    expect(menu).to_be_visible()
                menu.click()
                expect(page.locator('[data-action="fp-toggle-tag"]')).to_have_count(min(count, 10))
                tree = page.locator(".topic-nav-tree")
                expect(tree.get_by_text("仅关联目标", exact=True)).to_have_count(0)
                expect(tree.get_by_text("未关联", exact=True)).to_have_count(0)
                expect(tree.locator(':scope > a[href="#topics/tags"]')).to_have_count(int(count > 10))
                if count:
                    tag = page.locator('[data-action="fp-toggle-tag"]').first
                    topic_links = tree.locator('a.siada-journal-nav-topic[href^="#topics/"]:not([href^="#topics/tag/"])')
                    all_topics = tree.get_by_role("link", name="查看所有主题")
                    expect(tag).to_contain_text("标签 01")
                    tag.click()
                    expect(topic_links).to_have_count(min(count, 10))
                    expect(tag).to_have_css("padding-inline-start", "40px")
                    expect(topic_links.first).to_have_css("padding-inline-start", "52px")
                    expect(topic_links.first).to_have_text(f"主题 {count:02}")
                    expect(all_topics).to_have_count(int(count > 10))
                    topic_links.first.click()
                    expect(page.locator(".topic-reading-content")).to_contain_text("Saved body.")
                    expect(page).to_have_url(status["url"] + f"/#topics/{topics[-1]['id']}")
                    expect(menu).to_have_attribute("aria-current", "page")
                    page.locator('[data-action="fp-edit"]').click()
                    draft = page.locator('[name="content"]')
                    editor = page.locator(".topic-content-editor .CodeMirror")
                    editor.evaluate('(element) => element.CodeMirror.setValue("Unsaved topic text")')
                    menu.click()
                    menu.click()
                    tag.click()
                    tag.click()
                    expect(draft).to_have_value("Unsaved topic text")
                    if count > 10:
                        all_topics.click()
                        expect(page.locator(".topic-tag-group .topic-title-link")).to_have_count(count)
                        expect(page.locator("h1")).to_have_text("标签 01")
                        tree.locator(':scope > a[href="#topics/tags"]').click()
                    else:
                        page.goto(status["url"] + "/#topics/tags")
                    expect(page.locator(".topic-tag-group")).to_have_count(count)
                    expect(page.locator(".topic-tag-group .topic-title-link")).to_have_count(2 * count - 1)
                    page.reload()
                    expect(page.locator(".topic-tag-group")).to_have_count(count)
                else:
                    expect(tree).to_contain_text("还没有标签")
                    menu.click()
                    expect(tree).to_be_hidden()
                page.goto(status["url"] + f"/#topics/tag/{goal_tag['id']}")
                expect(page.locator(".topic-tag-group")).to_contain_text("还没有主题")
                # The mobile entry exposes the same full index.
                page.set_viewport_size({"width": 390, "height": 844})
                page.locator('.workspace-mobile-nav a[href="#topics/tags"]').click()
                expect(page.locator(".topic-tag-page")).to_be_visible()
                expect(page.locator(".topic-tag-group")).to_have_count(count)
                expect(page.locator(".topic-tag-page").get_by_text("仅关联目标", exact=True)).to_have_count(0)
                expect(page.locator(".topic-tag-page").get_by_text("未关联", exact=True)).to_have_count(0)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                # Read failure is visible and retry recovers the real index.
                page.route("**/api/topics/navigation", lambda route: route.fulfill(
                    status=503, content_type="application/json", body='{"message":"Index unavailable"}'))
                page.reload()
                expect(page.locator("main [role=alert]")).to_contain_text("Index unavailable")
                page.unroute("**/api/topics/navigation")
                page.locator('main [data-action="fp-reload"]').click()
                expect(page.locator(".topic-tag-page")).to_be_visible()
                expect(page.locator(".topic-tag-group")).to_have_count(count)
                assert not errors, errors
            finally:
                browser.close()
    finally:
        web.stop()