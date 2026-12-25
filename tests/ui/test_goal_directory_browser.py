"""Browser coverage for goal cards, their todo actions and scroll-linked directory."""

import asyncio
import json
from pathlib import Path
import sys

import pytest
from playwright.sync_api import expect, sync_playwright

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig
from siada.services.proactive.interactive_pages import InteractivePages
from siada_ui.acp_host import BrowserAcpHost


def test_goal_filter_panel_combines_dates_and_sharing(tmp_path, monkeypatch):
    monkeypatch.setattr(InteractivePages, "start", lambda _worker: None)
    services = ProactiveWebServices(tmp_path, enable_cloud=False)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=services)
    web.start()
    try:
        status = web.wait_for_listener()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 1000, "height": 720})
            page.set_default_timeout(5000)
            page.add_init_script("window.siadaDesktop = { conversationOptions: async () => ({}) };")
            page.route("**/api/status", lambda route: route.fulfill(
                json={**status, "todo_collaboration_enabled": True},
            ))
            page.goto(f"{status['url']}/#goals")
            trigger = page.get_by_role("button", name="筛选目标")
            panel = page.locator("#fg-filter-panel")
            for width, mode in ((1000, "light"), (390, "dark")):
                page.set_viewport_size({"width": width, "height": 720})
                page.emulate_media(color_scheme=mode)
                trigger.click()
                panel.locator("label").filter(has_text="已收到").click()
                panel.get_by_text("近7天").click()
                assert panel.evaluate("e => e.getBoundingClientRect().left >= 0 && e.getBoundingClientRect().right <= innerWidth")
                panel.screenshot(path=tmp_path / f"filters-{mode}.png")
                with page.expect_request(lambda r: "/api/goals?" in r.url) as request:
                    panel.get_by_role("button", name="筛选", exact=True).click()
                assert "collaboration=received&updated_from=" in request.value.url
                assert "&updated_to=" in request.value.url
                expect(trigger).to_have_text("2")
                expect(page.locator("#fg-list-results")).to_have_attribute("aria-busy", "false")
                trigger.click()
                panel.get_by_text("重置").click()
                expect(trigger).to_have_text("")
                expect(page.locator("#fg-list-results .fg-empty")).to_contain_text("从一件在意的事开始")
            page.route(lambda url: "/api/goals?" in url, lambda route: route.fulfill(json={
                "items": [], "total": 0, "tags": [
                    {"id": 1, "name": "产品设计"}, {"id": 2, "name": "技术研发"}, {"id": 3, "name": "个人成长"},
                ],
            }))
            page.set_viewport_size({"width": 1440, "height": 1000})
            page.emulate_media(color_scheme="light")
            page.reload()
            trigger.click()
            panel.screenshot(path=tmp_path / "filter-default.png")
            panel.get_by_text("开始日期").click()
            panel.get_by_label("上个月", exact=True).click()
            day = panel.locator(".calendar-day").nth(24)
            start = day.get_attribute("data-value")
            day.click()
            panel.get_by_label("下个月", exact=True).click()
            day = panel.locator(".calendar-day").nth(3)
            end = day.get_attribute("data-value")
            day.click()
            panel.get_by_text(end, exact=True).click()
            panel.screenshot(path=tmp_path / "filter-calendar.png")
            panel.locator("summary").click()
            expect(panel.locator("#goal-calendar")).to_be_hidden()
            search = panel.get_by_label("搜索标签")
            expect(search).to_be_focused()
            panel.screenshot(path=tmp_path / "filter-tags.png")
            search.fill("研发")
            expect(panel.locator("[data-filter-tag]:visible")).to_have_count(1)
            panel.get_by_role("button", name="技术研发").click()
            queries = []
            page.on("request", lambda req: queries.append(req.url) if "/api/goals?" in req.url else None)
            panel.get_by_text("进行中", exact=True).click()
            panel.get_by_text("最近创建").click()
            expect(trigger).to_have_text("")
            assert not queries
            expect(page.locator("#fg-list-results")).not_to_have_attribute("aria-busy", "true")
            with page.expect_request(lambda r: "/api/goals?" in r.url) as applied:
                panel.get_by_role("button", name="筛选", exact=True).click()
            assert f"tag_id=2&updated_from={start}&updated_to={end}" in applied.value.url
            assert "lifecycle=active" in applied.value.url and "sort=created" in applied.value.url
            assert queries == [applied.value.url]
            expect(page.locator("#fg-list-results")).to_have_attribute("aria-busy", "false")
            trigger.click()
            panel.get_by_text(start, exact=True).click()
            panel.get_by_text("清除此日期").click()
            with page.expect_request(lambda r: "/api/goals?" in r.url) as single:
                panel.get_by_role("button", name="筛选", exact=True).click()
            assert "updated_from" not in single.value.url
            assert f"tag_id=2&updated_to={end}" in single.value.url
            browser.close()
    finally:
        web.stop()


def test_todo_collaboration_from_goal_list(tmp_path, monkeypatch):
    monkeypatch.setattr(InteractivePages, "start", lambda _worker: None)
    services = ProactiveWebServices(tmp_path, enable_cloud=False)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=services)
    todo = {
        "id": 17, "parent_id": 7, "title": "交接测试待办", "content": "复核结果", "status": "todo",
        "row_version": 1, "source_type": "self_created", "collaboration_status": 0,
    }
    goal = {"id": 7, "title": "测试目标", "content": "", "lifecycle": "active", "row_version": 1}
    requests = []

    def share(route):
        if route.request.method == "DELETE":
            requests.append(route.request.post_data_json)
            todo.update(collaborator="", collaboration_status=0, row_version=3)
            route.fulfill(json={"id": 17, "collaborator": "", "collaboration_status": 0})
            return
        requests.append(route.request.post_data_json)
        if len(requests) == 1:
            route.fulfill(status=409, json={"code": "collaboration_todo_moved", "message": "请重试"})
        else:
            todo.update(collaborator="bob-2", collaboration_status=1, row_version=2)
            route.fulfill(json={"id": 17, "collaborator": "bob-2", "collaboration_status": 1})

    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page()
            page.add_init_script("window.siadaDesktop = { conversationOptions: async () => ({}) };")
            page.route("**/api/status", lambda route: route.fulfill(
                json={**status, "todo_collaboration_enabled": True},
            ))
            page.route(lambda url: "/api/goals?" in url, lambda route: route.fulfill(json={
                "items": [{"goal": goal, "todos": [todo], "todo_total": 1, "todo_done": 0}],
                "total": 1, "tags": [],
            }))
            page.route("**/api/progress/17/collaboration", share)
            page.route("**/api/collaborators/search?*", lambda route: route.fulfill(json={
                "items": [{"user_id": "bob-2", "name": "Bob"}],
            }))
            page.set_default_timeout(5000)
            page.goto(f"{status['url']}/#goals")
            more = page.get_by_role("button", name="更多待办操作：交接测试待办")
            more.click()
            expect(page.get_by_role("button", name="删除：交接测试待办")).to_be_visible()
            page.get_by_role("button", name="编辑：交接测试待办").click()
            title = page.get_by_role("textbox", name="标题")
            expect(title).to_have_value("交接测试待办")
            title.fill("交接测试待办@bo")
            expect(page.get_by_role("option", name="Bob · bob-2")).to_be_visible()
            title.press("Enter")
            expect(title).to_have_value("交接测试待办")
            expect(page.get_by_role("button", name="保存并发送")).to_be_visible()
            page.get_by_role("button", name="取消", exact=True).click()
            expect(more).to_be_focused()
            page.get_by_role("button", name="发送：交接测试待办").click()
            dialog = page.get_by_role("dialog", name="发起待办协作")
            account = dialog.get_by_label("发送给")
            expect(dialog.get_by_role("button", name="发送")).to_be_disabled()
            account.fill("@bo")
            dialog.get_by_role("option", name="Bob · bob-2").click()
            dialog.get_by_role("button", name="发送").click()
            expect(dialog.get_by_role("alert")).to_have_text("请重试")
            expect(dialog.locator(".collaborator-selected")).to_contain_text("bob-2")
            dialog.get_by_role("button", name="发送").click()
            expect(dialog).to_have_count(0)
            badge = page.get_by_role("img", name="已发送给 bob-2")
            expect(badge).to_have_text("bob-2")
            revoke = page.get_by_role("button", name="撤回：交接测试待办")
            expect(revoke).to_have_class("icon-button fg-tip fg-revoke")
            expect(revoke.locator(".capture-tooltip")).to_have_text("撤回发送给 bob-2")
            box = revoke.bounding_box()
            assert box and (round(box["width"]), round(box["height"])) == (29, 29)
            revoke.click()
            expect(badge).to_have_count(0)
            expect(page.get_by_role("button", name="发送：交接测试待办")).to_be_focused()
            assert requests == [{"target_user_id": "bob-2"}] * 2 + [{"expected_row_version": 2}]
            page.get_by_role("button", name="折叠目标目录").click()
            page.emulate_media(color_scheme="dark")
            page.set_viewport_size({"width": 390, "height": 800})
            creates = []

            def create_todo(route):
                creates.append(route.request.post_data_json)
                route.fulfill(status=201, json={"progress": {"id": 99}})

            page.route("**/api/goals/7/progress", create_todo)
            page.route("**/api/progress/99/collaboration", share)
            page.locator('.fg-card-add-todo [data-action="fg-add-progress"]').click()
            title.fill("新建测试")
            content = page.locator('.fg-card-editor textarea[name="content"]')
            content.fill("正文 @bo")
            option = page.get_by_role("option", name="Bob · bob-2")
            expect(option).to_be_visible()
            box = option.bounding_box()
            assert 0 <= box["x"] < box["x"] + box["width"] <= 390
            option.click()
            expect(content).to_have_value("正文 ")
            with page.expect_response("**/api/progress/99/collaboration"):
                page.get_by_role("button", name="保存并发送").click()
            assert len(creates) == 1 and "target_user_id" not in creates[0]
            assert requests[-1] == {"target_user_id": "bob-2"}
            browser.close()
    finally:
        web.stop()


@pytest.mark.parametrize(("action", "lifecycle", "badge"), [
    ("完成目标", "completed", "已完成"),
], ids=["complete"])
def test_goal_lifecycle_update_keeps_detail_mounted(tmp_path, action, lifecycle, badge):
    services = ProactiveWebServices(tmp_path, enable_cloud=False)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=services)

    def seed_goal():
        store = services.runtime.storage
        goal = store.create("goals", {"title": "整项目标状态测试", "lifecycle": "active"})
        store.create("goal_progress", {
            "parent_id": goal["id"], "progress_type": "todo", "title": "保留这条待办",
        }, expected_versions={("goals", goal["id"]): goal["row_version"]})
        return goal["id"]

    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        goal_id = asyncio.run_coroutine_threadsafe(services.runtime.call(seed_goal), web._loop).result(10)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 1024, "height": 680})
            page.add_init_script("window.siadaDesktop = { conversationOptions: async () => ({}) };")
            page.goto(f"{status['url']}/#goals/{goal_id}")
            page.get_by_role("button", name="目标管理", exact=True).click()
            expect(page.locator('[data-action="fg-pause"]')).to_have_count(0)
            control = page.get_by_role("button", name=action, exact=True)
            expect(control).to_be_visible()
            todo = page.get_by_role("checkbox", name="保留这条待办")
            expect(todo).not_to_be_checked()
            evidence = page.locator(".fg-add-evidence")
            evidence.locator("summary").click()
            page.get_by_role("button", name="目标管理", exact=True).click()
            page.evaluate("""() => {
                const detail = document.querySelector('.fg-detail');
                window.goalDetail = detail;
                window.goalDetailUnmounted = false;
                new MutationObserver(() => {
                    if (!detail.isConnected) window.goalDetailUnmounted = true;
                }).observe(document.body, {childList: true, subtree: true});
            }""")
            path = f"{status['url']}/api/goals/{goal_id}"
            def is_save(response):
                return response.url == path and response.request.method == "PATCH"

            if lifecycle == "completed":
                # Reject the first write, then let the retry reach the real SQLite-backed API.
                def reject_once(route):
                    if route.request.method == "PATCH":
                        route.fulfill(status=409, json={"detail": "目标版本已变化"})
                    else:
                        route.fallback()

                page.route(path, reject_once)
                with page.expect_response(is_save) as failure:
                    control.click()
                assert failure.value.status == 409
                expect(control).to_be_enabled()
                expect(page.locator(".fg-detail .fg-status")).to_have_text("进行中")
                page.unroute(path, reject_once)
            with page.expect_response(is_save) as saved:
                control.click()
            result = saved.value.json()
            assert result["goal"]["lifecycle"] == lifecycle
            assert result["todos"][0]["status"] == "todo"
            expect(page.locator(".fg-detail .fg-status")).to_have_text(badge)
            assert page.evaluate("window.goalDetail.isConnected && !window.goalDetailUnmounted")
            expect(evidence).to_have_attribute("open", "")
            expect(todo).not_to_be_checked()
            if lifecycle == "completed":
                expect(control).to_have_count(0)
            page.reload()
            expect(page.locator(".fg-detail .fg-status")).to_have_text(badge)
            expect(todo).not_to_be_checked()
            if lifecycle == "completed":
                page.get_by_role("link", name="所有目标").click()
                expect(page.locator(".fg-direction-card .fg-status")).to_have_text("已完成")
            browser.close()
    finally:
        web.stop()


@pytest.mark.parametrize("desktop", [False, True], ids=["browser", "desktop-bridge"])
def test_goal_todo_copy_pastes_the_implementation_prompt(tmp_path, monkeypatch, desktop):
    fixture = Path(__file__).resolve().parents[2] / "siada_app" / "acp-fixture.py"
    host = BrowserAcpHost(command=(sys.executable, str(fixture)), workspace=tmp_path)
    monkeypatch.setattr("siada_ui.acp_host.BrowserAcpHost", lambda: host)
    monkeypatch.setattr(InteractivePages, "start", lambda _worker: None)
    services = ProactiveWebServices(tmp_path / "data", enable_cloud=False)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path / "data", services=services)
    todos = [
        ("检查中文 <&> 🌿", "  第一行\n\n- 第二行 `code`\n  ", "  第一行\n\n- 第二行 `code`"),
        ("检查单行", "保留完整说明。", "保留完整说明。"),
        ("检查空说明", " \n ", ""),
    ]

    def seed_goal():
        store = services.runtime.storage
        goal = store.create("goals", {"title": "复制待办测试目标"})
        for title, content, _ in todos:
            store.create("goal_progress", {
                "parent_id": goal["id"], "progress_type": "todo", "title": title, "content": content,
            }, expected_versions={("goals", goal["id"]): store.get("goals", goal["id"])["row_version"]})

    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        asyncio.run_coroutine_threadsafe(services.runtime.call(seed_goal), web._loop).result(10)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page()
            if desktop:
                page.add_init_script("""() => {
                    const clipboard = navigator.clipboard;
                    const writeText = clipboard.writeText.bind(clipboard);
                    clipboard.writeText = async () => { throw new DOMException('Denied', 'NotAllowedError'); };
                    window.siadaDesktop = { conversationOptions: async () => ({}), copyCode: writeText };
                }""")
            url = status["url"] + "/#goals"
            prompts = []

            def record_frame(payload):
                message = json.loads(payload)
                if message.get("method") == "session/prompt":
                    prompts.append(message["params"]["prompt"])

            page.on("websocket", lambda socket: socket.on("framesent", record_frame))
            for title, _, description in todos:
                page.goto(url)
                page.get_by_role("button", name=f"更多待办操作：{title}", exact=True).click()
                copy = page.get_by_role("button", name=f"复制：{title}", exact=True)
                expect(copy).to_be_visible()
                page.evaluate("""() => {
                    const field = document.createElement('textarea');
                    field.id = 'paste-check';
                    document.body.append(field);
                }""")
                copy.click()
                toast = page.locator("#toast.visible")
                expect(toast).to_have_text("已复制待办。")
                field = page.locator("#paste-check")
                field.press("ControlOrMeta+v")
                expected = f"实现“{title}”待办事项"
                if description:
                    expected += f"\n\n待办说明：\n{description}"
                expect(field).to_have_value(expected)
                pasted = field.input_value()
                assert pasted == expected
                field.evaluate("field => field.remove()")
                toast.get_by_role("button", name="关闭提示").click()

                page.get_by_role("button", name=f"实现：{title}", exact=True).click()
                expect(page.locator('[data-author="assistant"] .conversation-answer').last).to_contain_text(
                    f"实现“{title}”待办事项",
                )
                assert prompts.pop(0)[-1] == {"type": "text", "text": pasted}
                assert not prompts
            browser.close()
    finally:
        web.stop()


def test_goal_directory_tracks_visible_cards_and_filter_results(tmp_path):
    services = ProactiveWebServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=services)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status

        def seed_goals():
            store = services.runtime.storage
            for number in range(22):
                store.create("goals", {
                    "title": f"目录验证目标 {number:02d}",
                    "content": "每个目标使用独立卡片，目录根据卡片在视口内的位置更新标记。",
                })
            with store.transaction() as db:
                db.write("UPDATE goals SET updated_at=? WHERE title=?", ("2090-01-01 00:00:00", "目录验证目标 00"))

        asyncio.run_coroutine_threadsafe(services.runtime.call(seed_goals), web._loop).result(10)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 720}, reduced_motion="reduce")
            page.goto(status["url"] + "/#journal")
            journal_sidebar = page.locator("#journal-sidebar")
            expect(journal_sidebar).to_be_visible()
            journal_bounds = page.wait_for_function("""() => {
                const bounds = document.querySelector("#journal-sidebar")?.getBoundingClientRect();
                return bounds?.width && bounds.toJSON();
            }""").json_value()
            page.goto(status["url"] + "/#goals")
            directory = page.get_by_role("navigation", name="目标目录")
            entries = directory.get_by_role("button")
            count = directory.locator(".goal-directory-count")
            cards = page.locator(".fg-direction-card")
            expect(entries).to_have_count(20)
            expect(entries.first).to_have_text("目录验证目标 00")
            expect(count).to_have_text("20 / 22")
            assert entries.all_text_contents() == cards.locator("h2").all_text_contents()
            sidebar = page.locator("#directory-sidebar")
            expect(sidebar).to_have_css("position", "sticky")
            assert sidebar.bounding_box()["x"] + sidebar.bounding_box()["width"] <= cards.first.bounding_box()["x"]
            search = page.get_by_role("searchbox", name="搜索目标或待办名称")
            for width in (1280, 1024):
                page.set_viewport_size({"width": width, "height": 720})
                bounds = directory.bounding_box()
                search_box = sidebar.locator(".journal-search-box").bounding_box()
                assert abs(bounds["x"] - search_box["x"]) < 1
                assert abs(bounds["width"] - search_box["width"]) < 1
                if width == 1280:
                    assert sidebar.bounding_box()["x"] == journal_bounds["x"]
                    assert sidebar.bounding_box()["width"] == journal_bounds["width"]
                search.focus()
                expect(search).to_be_focused()
                search.blur()
            expect(page.locator("html")).to_have_css("scrollbar-width", "none")
            expect(directory.locator(".goal-directory-scroll")).to_have_css("scrollbar-width", "none")
            expect(entries.first).to_have_attribute("data-visible", "")
            cards.first.hover()
            page.mouse.wheel(0, 250)
            expect(entries.first).not_to_have_attribute("data-visible", "")
            assert page.evaluate("window.scrollY") > 0
            page.evaluate("window.scrollTo(0, 0)")
            expect(entries.first).to_have_attribute("aria-current", "location")

            target = cards.nth(10)
            entries.nth(10).press("Enter")
            expect(target).to_be_focused()
            expect(target).to_be_in_viewport()
            expect(entries.nth(10)).to_have_attribute("aria-current", "location")
            assert page.evaluate("location.hash") == "#goals"
            assert target.bounding_box()["y"] >= page.locator(".fg-list-heading").bounding_box()["height"]
            target.evaluate("card => window.scrollBy(0, card.offsetHeight * 2)")
            expect(entries.nth(10)).not_to_have_attribute("data-visible", "")
            expect(directory.locator("[aria-current]")).to_have_count(1)
            marker = directory.locator(".goal-directory-list")
            expect(marker).to_have_attribute("data-visible", "")
            assert marker.evaluate("list => getComputedStyle(list, '::after').transform") != "none"

            page.get_by_role("button", name="下一页").click()
            expect(entries).to_have_count(2)
            expect(count).to_have_text("2 / 22")
            assert entries.all_text_contents() == cards.locator("h2").all_text_contents()

            page.set_viewport_size({"width": 600, "height": 700})
            page.get_by_role("button", name="筛选目标").click()
            sort = page.get_by_role("group", name="排序方式")
            created = sort.get_by_role("button", name="最近创建")
            expect(sort.get_by_role("button", name="最近更新")).to_have_attribute("aria-pressed", "true")
            created.click()
            expect(created).to_be_focused()
            expect(created).to_have_attribute("aria-pressed", "true")
            page.get_by_role("button", name="筛选", exact=True).click()
            expect(entries).to_have_count(20)
            expect(entries.first).to_have_text("目录验证目标 21")
            assert entries.all_text_contents() == cards.locator("h2").all_text_contents()
            expect(page.locator("#fg-sort-status")).to_have_text("已按最近创建排序，共 22 个目标。")
            directory.locator(".goal-directory-scroll").hover()
            expect(entries.nth(7)).not_to_be_in_viewport()
            page.mouse.wheel(0, 200)
            expect(entries.nth(7)).to_be_in_viewport()
            search.fill("目录验证目标 07")
            expect(entries).to_have_text(["目录验证目标 07"])
            expect(count).to_have_text("1")
            expect(search).to_be_focused()
            expect(directory).to_have_css("position", "static")
            assert sidebar.bounding_box()["y"] < cards.first.bounding_box()["y"]
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
            search.fill("没有这样的目标")
            expect(directory).to_have_count(0)
            browser.close()
    finally:
        web.stop()