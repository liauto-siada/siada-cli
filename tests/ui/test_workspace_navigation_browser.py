"""Browser coverage for returning to the exact source of in-app navigation."""

import asyncio
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeout, expect, sync_playwright

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig
from siada.services.proactive.tags import TagService
from siada.utils import DirectoryUtils
from siada_ui.acp_host import BrowserAcpHost
from tests.services.proactive.test_reviews import ready

ROOT = Path(__file__).resolve().parents[2]
REVIEW_DAY = "2026-10-20"
TALK = "#talk/navigation-fixture"
REVIEW = f"#reviews/daily/{REVIEW_DAY}"
NOTEBOOK = "#topics/tags"

# Notebook, review and goal pages can scroll at the document level, while the
# conversation and Journal list have independent scroll containers.
SOURCE_POSITION = """(link, align = null) => {
    const root = document.scrollingElement;
    let scroller = link.parentElement;
    while (scroller && scroller !== root) {
        const scrollable = ['auto', 'scroll', 'overlay'].includes(getComputedStyle(scroller).overflowY);
        if (scrollable && scroller.scrollHeight > scroller.clientHeight) break;
        scroller = scroller.parentElement;
    }
    scroller ??= root;
    const viewportTop = scroller === root ? 0 : scroller.getBoundingClientRect().top;
    if (align !== null) scroller.scrollTop += link.getBoundingClientRect().top - viewportTop - align;
    return {top: scroller.scrollTop, offset: link.getBoundingClientRect().top - viewportTop};
}"""


def paragraphs(label, count):
    return "\n\n".join(f"{label} {index + 1:02d}。这是为验证返回时的滚动位置准备的合成文本。"
                       for index in range(count))


def seed_workspace(services):
    store = services.runtime.storage
    entries = [ready(store, f"导航随手记 {index:02d}\n\n" + paragraphs("记录片段", 3), REVIEW_DAY)
               for index in range(18)]
    goals = [store.create("goals", {"title": f"导航目标 {index:02d}", "content": "用于验收返回来源的合成目标。"})
             for index in range(18)]
    tags = TagService(store)
    tag = tags.execute({"operation": "create", "name": "导航标签"})["tag"]
    topics = []
    for index in range(72):
        topic = store.create("topics", {"name": f"导航主题 {index:02d}"})
        tags.execute({
            "operation": "link", "tag_id": tag["id"], "application_type": "topic", "application_id": topic["id"],
        })
        topics.append(topic)

    entry = entries[8]["id"]
    topic = topics[36]
    store.publish_file(
        "topics", topic["id"], "content",
        f"# 导航验收主题\n\n**合成正文**来自[这条记录](#journal/{entry})。\n\n" + paragraphs("主题正文", 10),
        topic_name=topic["name"],
    )
    store.relate({"application_type": "topic", "application_id": topics[-1]["id"], "entry_id": entry})
    review_prose = "\n\n".join([
        paragraphs("回顾前部", 16),
        f"[第一处原文](#journal/{entry})",
        paragraphs("回顾中部", 20),
        f"[第二处原文](#journal/{entry})",
        paragraphs("回顾尾部", 16),
    ])
    with store.transaction() as db:
        db.write("UPDATE topics SET updated_at=?", (f"{REVIEW_DAY} 12:00:00",))
        services.reviews._write(db, {
            "review_type": "daily", "start_date": REVIEW_DAY, "end_date": REVIEW_DAY,
        }, review_prose, [entry])
    return entry, goals[8]["id"], topic["id"], tag["id"]


@pytest.fixture(scope="module")
def chrome():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture
def workspace(chrome, tmp_path, monkeypatch, request):
    # Run the real HTTP, SQLite and ACP transports without model workers or user state.
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    monkeypatch.setattr("siada.config.conf_store.get_conf_path", lambda: tmp_path / "conf.yaml")
    monkeypatch.setattr("siada.services.session_management.list_acp_sessions", lambda: [])
    monkeypatch.setattr(DirectoryUtils, "get_global_temp_dir", lambda: str(tmp_path))
    host = BrowserAcpHost(command=(sys.executable, str(ROOT / "tests/ui/fixtures/acp_agent.py")), workspace=tmp_path)
    monkeypatch.setattr("siada_ui.acp_host.BrowserAcpHost", lambda: host)
    data = tmp_path / "data"
    services = ProactiveWebServices(data, enable_cloud=False)
    monkeypatch.setattr(services, "start", lambda: services.runtime.start())
    web = ProactiveWebRuntime(ClientConfig(True, 0), data, services=services)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        entry, goal, topic, tag = asyncio.run_coroutine_threadsafe(
            services.runtime.call(seed_workspace, services), web._loop,
        ).result(10)
        (tmp_path / "navigation-fixture.json").write_text(json.dumps({
            "cwd": str(tmp_path),
            "messages": [
                {"role": "user", "content": "这是一段导航验收会话。"},
                {"role": "assistant", "content": "\n\n".join([
                    paragraphs("对话前部", 18),
                    f"＠随手记#{entry}「导航随手记」",
                    paragraphs("对话尾部", 18),
                ])},
            ],
        }), encoding="utf-8")
        (tmp_path / "navigation-fixture.active").touch()

        base = status["url"] + "/"
        context = chrome.new_context(viewport={"width": 1280, "height": 720}, reduced_motion="reduce")
        try:
            local_host = urlsplit(base).netloc
            context.route("**/*", lambda route: (
                route.continue_() if urlsplit(route.request.url).netloc == local_host else route.abort()
            ))
            page = context.new_page()
            page.set_default_timeout(5000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            if getattr(request, "param", "desktop") == "desktop":
                page.add_init_script(
                    "window.siadaDesktop = {conversationOptions: async () => ({ clientName: 'siada-desktop' })}"
                )
            yield page, base, entry, goal, topic, tag
            assert context.pages == [page]
            assert not errors, errors
        finally:
            context.close()
    finally:
        web.stop()


def test_navigation_arrows_stay_in_the_sidebar_across_pages(workspace):
    page, base, entry, goal, topic, tag = workspace
    centers = []
    for route in ("#journal", "#goals", "#reviews", NOTEBOOK, TALK, "#daily-plan", REVIEW,
                  f"#goals/{goal}", f"#journal/{entry}", f"#topics/{topic}", f"#topics/tag/{tag}"):
        page.goto(base + route)
        expect(page.locator("#main-content")).to_be_visible()
        expect(page.locator("#main-content .workspace-history"), route).to_have_count(0)
        expect(page.get_by_role("group", name="浏览历史"), route).to_have_count(1)
        rail_box, back_box, forward_box = workspace_layout(
            page, ".workspace-rail", '.workspace-rail [data-action="workspace-back"]',
            '.workspace-rail [data-action="workspace-forward"]',
        )
        row = []
        for box in (back_box, forward_box):
            assert rail_box["x"] <= box["x"] <= box["x"] + box["width"] <= rail_box["x"] + rail_box["width"]
            row.append((box["x"] + box["width"] / 2, box["y"] + box["height"] / 2))
        assert abs(row[0][1] - row[1][1]) <= 1, (route, row)
        centers.append(row)
    assert all(row == centers[0] for row in centers)


def test_notebook_header_stays_inside_workspace(workspace):
    page, base, *_ = workspace
    page.goto(base + NOTEBOOK)
    heading = page.locator(".notebook-heading")
    expect(heading).to_be_visible()
    for width in (1305, 900):
        page.set_viewport_size({"width": width, "height": 716})
        for scroll in (0, 350):
            page.evaluate("(y) => window.scrollTo({top: y, behavior: 'instant'})", scroll)
            header = heading.bounding_box()
            content = page.locator(".workspace").bounding_box()
            directory = page.locator(".notebook-directory").bounding_box()
            assert header["x"] >= content["x"] - 1
            assert directory["x"] + directory["width"] <= header["x"] + 1


def workspace_layout(page, *selectors):
    return page.wait_for_function("""selectors => {
        const boxes = selectors.map(selector => document.querySelector(selector)?.getBoundingClientRect());
        return boxes.every(box => box?.width && box.height) && boxes.map(box => box.toJSON());
    }""", arg=list(selectors)).json_value()


@pytest.mark.parametrize("workspace", ["browser", "desktop"], indirect=True)
def test_workspace_sidebars_share_layout_and_remember_collapse(workspace, tmp_path):
    page, base, *_ = workspace
    routes = [
        ("#journal", "#journal-sidebar", ".journal-controls", ".journal-toolbar"),
        ("#goals", "#directory-sidebar", ".fg-list-heading", ".journal-toolbar"),
        ("#reviews", "#directory-sidebar", ".review-workspace-heading", ".review-calendar"),
        (NOTEBOOK, "#directory-sidebar", ".notebook-heading", ".notebook-search"),
        ("#daily-plan", "#directory-sidebar", ".review-workspace-heading", ".review-calendar"),
        ("#talk", "#conversation-sessions", ".conversation-room-header", ".conversation-new-session"),
    ]
    for route, sidebar_selector, header_selector, control in routes:
        page.set_viewport_size({"width": 1280, "height": 720})
        page.goto(base + "?layout-test=" + route[1:].replace("/", "-") + route)
        sidebar = page.locator(sidebar_selector)
        header = page.locator(header_selector)
        expect(sidebar.locator(control)).to_be_visible()
        rail, titlebar = workspace_layout(page, sidebar_selector, header_selector)
        assert rail["width"] == 280, (route, rail)
        assert abs(rail["x"] + rail["width"] - titlebar["x"]) <= 1, (route, rail, titlebar)
        assert titlebar["height"] == 48, (route, titlebar)
        screenshot = route[1:].replace("/", "-")
        page.screenshot(path=tmp_path / f"{screenshot}-1280.png", animations="disabled")
        toggle = page.locator(f'[aria-controls="{sidebar_selector[1:]}"]:visible')
        toggle.click()
        expect(sidebar).to_be_hidden()
        expect(toggle).to_be_focused()
        page.reload()
        expect(sidebar).to_be_hidden()
        page.set_viewport_size({"width": 822, "height": 720})
        toggle.click()
        expect(sidebar.locator(control)).to_be_visible()
        expect(sidebar).to_have_css("width", "280px")
        expect(header).to_have_css("height", "48px")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        page.screenshot(path=tmp_path / f"{screenshot}-822.png", animations="disabled")


def test_goal_actions_stay_in_the_directory_sidebar(workspace):
    page, base, *_ = workspace
    page.goto(base + "#journal")
    page.get_by_role("navigation", name="主导航", exact=True).get_by_role(
        "link", name="目标", exact=True,
    ).click()
    sidebar = page.locator("#directory-sidebar")
    toolbar = sidebar.locator(".journal-sidebar-top")
    rail = page.locator(".workspace-rail")
    back = rail.get_by_role("button", name="返回上一处")
    forward = rail.get_by_role("button", name="前往下一处")
    create = toolbar.get_by_role("button", name="新建目标")
    filters = toolbar.get_by_role("button", name="筛选目标")
    expect(page.get_by_role("group", name="浏览历史")).to_have_count(1)
    for width, rail_width in ((1280, 184), (822, 91), (822, 320)):
        page.set_viewport_size({"width": width, "height": 720})
        rail.evaluate(
            "(rail, width) => rail.style.setProperty('--navigation-width', `${width}px`)", rail_width,
        )
        box = toolbar.bounding_box()
        centers = []
        for control in (create, filters):
            rect = control.bounding_box()
            assert rect is not None
            assert box["x"] <= rect["x"]
            assert rect["x"] + rect["width"] <= box["x"] + box["width"]
            centers.append(rect["y"] + rect["height"] / 2)
        assert max(centers) - min(centers) <= 1, (width, rail_width, centers)
        assert all(abs(center - 26) <= 1 for center in centers)
        for arrow in (back, forward):
            rect = arrow.bounding_box()
            assert rect["x"] + rect["width"] <= box["x"]
    filters.click()
    expect(page.locator("#fg-filter-panel")).to_be_visible()
    page.keyboard.press("Escape")
    create.click()
    expect(page.locator(".fg-create-goal-card")).to_be_visible()
    back.click()
    expect(page).to_have_url(base + "#journal")
    forward.click()
    expect(page).to_have_url(base + "#goals")


@pytest.mark.parametrize("color_scheme", ["light", "dark"])
def test_goal_sidebar_actions_use_transparent_backgrounds(workspace, color_scheme):
    page, base, *_ = workspace
    page.emulate_media(color_scheme=color_scheme)
    page.goto(base + "#goals")
    toolbar = page.locator("#directory-sidebar .journal-sidebar-top")
    create = toolbar.get_by_role("button", name="新建目标")
    filter_button = toolbar.get_by_role("button", name="筛选目标")
    for button in (create, filter_button):
        expect(button).to_have_css("background-color", "rgba(0, 0, 0, 0)")


@pytest.mark.parametrize("width", [900, 390])
def test_detail_panel_leaves_navigation_clickable(workspace, width):
    page, base, entry, *_ = workspace
    page.set_viewport_size({"width": width, "height": 720})
    detail = f"#journal/{entry}"
    page.goto(base + detail)
    panel = page.get_by_role("dialog", name="随手记详情")
    expect(panel.locator(".note-body")).to_contain_text("导航随手记 08")
    overlap = panel.evaluate("""(panel, desktop) => {
        const selector = desktop ? '.workspace-rail' : '.workspace-mobile-nav';
        const navigation = document.querySelector(selector).getBoundingClientRect();
        const detail = panel.getBoundingClientRect();
        return desktop ? navigation.right - detail.left : detail.bottom - navigation.top;
    }""", width > 640)
    assert overlap <= 1, (width, overlap)

    back, forward = history_controls(page)
    back.click()
    expect(page).to_have_url(base + "#journal")
    back.click()
    expect(page).to_have_url(base + detail)
    page.keyboard.press("Escape")
    expect(page).to_have_url(base + "#journal")
    if width > 640:
        back.click()
        expect(panel).to_be_visible()
        page.set_viewport_size({"width": 1280, "height": 720})
        page.locator(".journal-entry-panel-backdrop").click(position={"x": 220, "y": 300})
        expect(page).to_have_url(base + "#journal")
    expect(forward).to_be_disabled()


@pytest.mark.parametrize("width", [390, 1440])
def test_notebook_previews_saved_content_and_linked_note(workspace, width):
    page, base, _, _, topic, tag = workspace
    page.set_viewport_size({"width": width, "height": 720})
    page.set_default_timeout(15000)
    network = page.context.new_cdp_session(page)
    network.send("Network.enable")
    network.send("Network.setCacheDisabled", {"cacheDisabled": True})
    network.send("Network.emulateNetworkConditions", {
        "offline": False, "latency": 150, "downloadThroughput": 200_000, "uploadThroughput": 100_000,
    })
    preview_path = "/api/topics/previews"
    preview_requests = []
    single_preview_requests = []

    def track_preview_request(request):
        if request.url.endswith(preview_path):
            preview_requests.append(request.post_data_json)
        elif request.url.endswith("/preview"):
            single_preview_requests.append(request.url)

    page.on("request", track_preview_request)
    page.goto(base + NOTEBOOK, wait_until="commit")
    list_view = page.locator("#notebook-topics")
    fallback = list_view.locator(".topic-title-row").filter(has_text="导航主题 71").locator(".topic-card-preview")
    expect(fallback).to_contain_text("导航随手记 08", timeout=20000)
    expect(list_view.locator(".topic-title-row")).to_have_count(72)
    home_cover = list_view.locator(".notebook-cover").first.bounding_box()
    empty = list_view.locator(".topic-title-row").filter(has_text="导航主题 70")
    expect(empty.locator("[data-topic-preview]")).to_have_count(0)

    preview = list_view.locator(f'[data-topic-preview="{topic}"]')
    assert "合成正文来自这条记录。" in preview.text_content()
    expect(preview).not_to_contain_text("导航验收主题")
    expect(preview.locator("a")).to_have_count(0)
    assert len(preview_requests) == 1
    assert len(set(preview_requests[0]["topicIds"])) == 2
    assert topic in preview_requests[0]["topicIds"]
    assert not single_preview_requests
    expand_directory = page.get_by_role("button", name="展开笔记本目录")
    if expand_directory.is_visible():
        expand_directory.click()
    page.evaluate("""() => {
        const seen = window.tagViews = new Set();
        new MutationObserver(() => {
            if (location.hash.startsWith('#topics/tag/')) seen.add(document.querySelector('#notebook-topics'));
        }).observe(document.querySelector('#app'), { childList: true, subtree: true });
    }""")
    tag_hash = f"#topics/tag/{tag}"
    with page.expect_response(lambda response: response.url.endswith(preview_path)) as refreshed:
        page.locator(f'.notebook-directory a[href="{tag_hash}"]').click()
        expect(page).to_have_url(base + tag_hash)
        assert "合成正文来自这条记录。" in preview.text_content()
    refreshed.value.finished()
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    assert page.evaluate("window.tagViews.size === 1 && !window.tagViews.has(null)")
    covers = list_view.locator(".notebook-cover")
    expect(covers).to_have_count(72)
    first, second = [covers.nth(index).bounding_box() for index in range(2)]
    assert first["width"] == home_cover["width"]
    assert first["height"] == home_cover["height"]
    if width == 1440:
        assert first["y"] == second["y"] and first["x"] < second["x"]
    else:
        assert first["x"] == second["x"] and first["y"] < second["y"]
    assert len(preview_requests) == 2
    assert not single_preview_requests

    if width < 640:
        page.get_by_role("button", name="折叠笔记本目录").click()
    preview.click()
    expect(page).to_have_url(base + f"#topics/{topic}/read/{tag}")
    expect(page.locator(".topic-reading-content")).to_contain_text("合成正文")
    page.locator(".topic-page [data-detail-back]").click()
    expect(page).to_have_url(base + tag_hash)
    expect(preview).to_contain_text("合成正文")


def test_topic_header_keeps_reading_views_and_more_actions_accessible(workspace):
    page, base, _, _, topic, tag = workspace
    tag_hash = f"#topics/tag/{tag}"
    topic_hash = f"#topics/{topic}/read/{tag}"
    frame_path = f"/api/interactive-pages/topic/{topic}/{'a' * 32}/index.html"

    def with_topic_listing(route):
        response = route.fetch()
        payload = response.json()
        listed = next(item for item in payload["items"] if item["id"] == topic)
        listed.update(has_interactive_page=True, interactive_page_url=frame_path)
        route.fulfill(response=response, json=payload)

    def with_topic_reading(route):
        response = route.fetch()
        payload = response.json()
        payload["topic"].update(has_interactive_page=True, interactive_page_url=frame_path)
        route.fulfill(response=response, json=payload)

    page.route("**/api/topics", with_topic_listing)
    page.route(f"**/api/topics/{topic}/reading?*", with_topic_reading)
    page.route(f"**{frame_path}", lambda route: route.fulfill(content_type="text/html", body="<p>合成交互页</p>"))
    page.goto(base + tag_hash)
    page.locator(f'.topic-tag-page a[href="{topic_hash}"]').click()
    panel = page.locator(".topic-detail-page")
    heading = panel.get_by_role("heading", level=1)
    more = panel.get_by_role("button", name="更多主题操作")
    menu = panel.locator("#topic-more-menu")
    views = panel.get_by_role("navigation", name="主题视图")
    expect(views.get_by_role("link", name="交互页")).to_have_attribute("aria-current", "page")
    expect(menu).to_be_hidden()

    for width in (1280, 420):
        page.set_viewport_size({"width": width, "height": 720})
        title_rect, more_rect = heading.bounding_box(), more.bounding_box()
        assert title_rect["x"] + title_rect["width"] <= more_rect["x"]
        assert abs(title_rect["y"] - more_rect["y"]) < 8
        more.focus()
        page.keyboard.press("Enter")
        expect(menu).to_be_visible()
        expect(menu.get_by_role("button")).to_have_text(["导出", "重新生成交互页", "删除主题"])
        menu_rect = menu.bounding_box()
        assert menu_rect["x"] >= 0 and menu_rect["x"] + menu_rect["width"] <= width
        page.keyboard.press("Escape")
        expect(menu).to_be_hidden()
        expect(panel).to_be_visible()

    expect(panel.locator(".topic-tag-bar").get_by_role("link", name="导航标签")).to_be_visible()
    panel.get_by_role("button", name="编辑主题", exact=True).click()
    expect(panel.get_by_role("textbox", name="主题标题")).to_be_focused()
    panel.get_by_role("button", name="取消").click()
    expect(more).to_be_focused()

    views.get_by_role("link", name="原文").click()
    expect(page).to_have_url(base + f"#topics/{topic}/text/{tag}")
    expect(views.get_by_role("link", name="原文")).to_have_attribute("aria-current", "page")
    expect(panel.locator(".topic-reading-content")).to_be_visible()
    views.get_by_role("link", name="交互页").click()
    expect(page).to_have_url(base + topic_hash)
    expect(panel.locator(".interactive-page-frame")).to_be_visible()
    panel.locator("[data-detail-back]").click()
    expect(page).to_have_url(base + tag_hash)


def test_notebook_wraps_tag_groups_and_topic_cards(workspace):
    page, base, *_ = workspace

    def split_navigation_groups(route):
        response = route.fetch()
        navigation = response.json()
        group = navigation["items"][0]
        topics = group["topics"]
        navigation["items"] = [
            {**group, "id": index + 100, "name": f"布局标签 {index + 1}", "topics": [topic]}
            for index, topic in enumerate(topics[:3])
        ] + [{**group, "topics": topics[3:]}]
        route.fulfill(response=response, json=navigation)

    page.route("**/api/topics/navigation", split_navigation_groups)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(base + NOTEBOOK)
    groups = page.locator("#notebook-topics .topic-tag-group")
    expect(groups).to_have_count(4)
    first, second, third = [groups.nth(index).bounding_box() for index in range(3)]
    assert first["y"] == second["y"] == third["y"]
    assert first["x"] + first["width"] <= second["x"]
    assert second["x"] + second["width"] <= third["x"]

    covers = groups.last.locator(".notebook-cover")
    assert covers.nth(0).bounding_box()["y"] == covers.nth(1).bounding_box()["y"]

    page.set_viewport_size({"width": 390, "height": 720})
    first, second = [groups.nth(index).bounding_box() for index in range(2)]
    assert first["y"] + first["height"] <= second["y"]
    assert covers.nth(0).bounding_box()["y"] < covers.nth(1).bounding_box()["y"]
    assert groups.last.evaluate("group => group.scrollWidth <= group.clientWidth")


def test_notebook_searches_topics_from_the_sidebar(workspace):
    page, base, *_ = workspace
    page.goto(base + NOTEBOOK)
    sidebar = page.locator("#directory-sidebar")
    search = sidebar.get_by_role("searchbox", name="搜索主题")
    expect(search).to_be_visible()
    expect(page.get_by_role("combobox", name="筛选标签")).to_have_count(0)
    for width in (1280, 560):
        page.set_viewport_size({"width": width, "height": 720})
        button_box = sidebar.get_by_role("button", name="管理主题").bounding_box()
        search_box = search.bounding_box()
        sidebar_box = sidebar.bounding_box()
        assert button_box["y"] + button_box["height"] <= search_box["y"]
        assert search_box["x"] + search_box["width"] <= sidebar_box["x"] + sidebar_box["width"]

    cards = page.locator("#notebook-topics .topic-title-row:visible")
    search.fill("导航主题 36")
    expect(cards).to_have_count(1)
    expect(cards.first).to_contain_text("导航主题 36")
    search.fill("没有这个主题")
    expect(cards).to_have_count(0)
    expect(page.get_by_text("没有匹配的主题。")).to_be_visible()
    search.clear()
    expect(cards).to_have_count(72)
    expect(page.get_by_text("没有匹配的主题。")).to_be_hidden()


def test_notebook_manages_topics_in_place_and_preserves_the_original_note(workspace):
    page, base, entry, *_ = workspace
    page.goto(base + "#topics")
    expect(page).to_have_url(base + NOTEBOOK)
    manage = page.get_by_role("button", name="管理主题", exact=True)
    done = page.get_by_role("button", name="完成", exact=True)
    remove = page.locator(".topic-row-delete").filter(has_text="删除")
    victim = page.get_by_role("button", name="删除主题：导航主题 71", exact=True)
    expect(manage).to_have_attribute("aria-expanded", "false")
    expect(remove.first).to_be_hidden()
    history_size = page.evaluate("history.length")

    manage.press("Space")
    expect(done).to_have_attribute("aria-expanded", "true")
    expect(done).to_be_focused()
    expect(victim).to_be_visible()
    victim.click()
    confirm = page.get_by_role("dialog", name="删除这个主题？")
    expect(confirm).to_contain_text("导航主题 71")
    expect(confirm).to_contain_text("原始记录仍可在随手记中查看")
    confirm.get_by_role("button", name="取消", exact=True).click()
    expect(victim).to_be_focused()
    victim.click()
    confirm.get_by_role("button", name="确认删除", exact=True).click()
    expect(page.get_by_role("link", name="导航主题 71", exact=True)).to_have_count(0)
    expect(done).to_be_focused()
    expect(remove.first).to_be_visible()
    done.click()
    expect(remove.first).to_be_hidden()
    expect(page).to_have_url(base + NOTEBOOK)
    assert page.evaluate("history.length") == history_size
    assert page.request.get(base + f"api/entries/{entry}").ok


def scroll_to_source(page, selector, index=0):
    link = page.locator(selector).nth(index)
    expect(link).to_be_visible()
    before = link.evaluate(SOURCE_POSITION, 180)
    assert before["top"] > 100, before
    expect(link).to_be_in_viewport(ratio=1)
    return before


def expect_source_position(page, selector, before, index=0):
    link = page.locator(selector).nth(index)
    expect(link).to_be_in_viewport(ratio=1)
    try:
        page.wait_for_function(
            f"""([selector, index, before]) => {{
                const link = document.querySelectorAll(selector)[index];
                if (!link) return false;
                const after = ({SOURCE_POSITION})(link);
                return Math.abs(after.top - before.top) <= 2 && Math.abs(after.offset - before.offset) <= 2;
            }}""",
            arg=[selector, index, before],
            timeout=3000,
        )
    except PlaywrightTimeout as failure:
        raise AssertionError(f"{selector}: expected {before}, found {link.evaluate(SOURCE_POSITION)}") from failure


def history_controls(page):
    controls = page.get_by_role("group", name="浏览历史", exact=True)
    return (
        controls.locator('button[data-action="workspace-back"]'),
        controls.locator('button[data-action="workspace-forward"]'),
    )


def test_workspace_arrows_visit_all_sections_and_discard_old_forward_branch(workspace):
    page, base, entry, *_ = workspace
    page.goto(base + TALK)
    source = f'#conversation-feed a[href="#journal/{entry}"]'
    position = scroll_to_source(page, source)
    navigation = page.get_by_role("navigation", name="主导航", exact=True)
    back, forward = history_controls(page)
    sections = [("随手记", "#journal"), ("目标", "#goals"), ("回顾", "#reviews"), ("笔记本", NOTEBOOK)]

    for label, route in sections:
        link = navigation.get_by_role("link", name=label, exact=True)
        link.click()
        expect(page).to_have_url(base + route)
        expect(link).to_have_attribute("aria-current", "page")
    expect(forward).to_be_disabled()

    for label, route in reversed([("对话", TALK), *sections[:-1]]):
        back.click()
        expect(page).to_have_url(base + route)
        expect(navigation.get_by_role("link", name=label, exact=True)).to_have_attribute("aria-current", "page")
    expect_source_position(page, source, position)
    expect(back).to_be_disabled()

    for _, route in sections:
        forward.click()
        expect(page).to_have_url(base + route)
    back.click()
    expect(page).to_have_url(base + "#reviews")
    expect(forward).to_be_enabled()
    navigation.get_by_role("link", name="随手记", exact=True).click()
    expect(page).to_have_url(base + "#journal")
    expect(forward).to_be_disabled()
    back.click()
    expect(page).to_have_url(base + "#reviews")
    forward.click()
    expect(page).to_have_url(base + "#journal")
    expect(forward).to_be_disabled()


@pytest.mark.parametrize("origin", ["journal", "goals", "notebook", "tag", "conversation", "review", "review-reflow"])
def test_detail_return_restores_the_source_link_and_scroll(workspace, origin):
    page, base, entry, goal, topic, tag = workspace
    note = f"#journal/{entry}"
    goal_detail = f"#goals/{goal}"
    topic_detail = f"#topics/{topic}/read/{tag}"
    cases = {
        "journal": (
            "#journal", f'.notebook-index a[data-card-link][href="{note}"]', note,
        ),
        "goals": (
            "#goals", f'.fg-direction-card a[data-card-link][href="{goal_detail}"]',
            goal_detail,
        ),
        "notebook": (
            NOTEBOOK, f'.topic-tag-page a[href="{topic_detail}"]', topic_detail,
        ),
        "tag": (
            f"#topics/tag/{tag}", f'.topic-tag-page a[href="{topic_detail}"]', topic_detail,
        ),
        "conversation": (
            TALK, f'#conversation-feed a[href="{note}"]', note,
        ),
        "review": (
            REVIEW, f'.review-prose a[href="{note}"]', note,
        ),
    }
    is_review = origin.startswith("review")
    route, selector, detail = cases["review" if is_review else origin]
    page.goto(base + route)
    # Distinguish two references to the same record on the review page.
    index = 1 if is_review else 0
    if is_review:
        expect(page.locator(selector).nth(index)).to_have_text("第二处原文")
    before = scroll_to_source(page, selector, index)
    page.locator(selector).nth(index).click()
    expect(page).to_have_url(base + detail)
    if origin == "review-reflow":
        # Simulate a layout change above the source while the detail is open.
        page.add_style_tag(content=".review-prose > p:first-child { padding-block-end: 240px; }")
        before["top"] += 240
    expect(page.locator(".journal-entry-panel[open] [data-detail-back]")).to_have_count(0)
    back, forward = history_controls(page)
    expect(forward).to_be_visible()
    back.click()
    expect(page).to_have_url(base + route)
    expect_source_position(page, selector, before, index)

    forward.click()
    expect(page).to_have_url(base + detail)
    if origin == "notebook":
        page.locator("#main-content a[data-detail-back]").click()
        expect(page).to_have_url(base + route)