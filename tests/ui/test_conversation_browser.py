"""Shipped product page, real WebSocket host and real ACP SDK subprocess."""

import asyncio
import json
import sys
import re
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright, expect

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig
from siada.services.file_session import FileSession
from siada.services.proactive.interactive_pages import InteractivePages
from siada.session.ownership import SessionOwnershipManager
from siada.utils import DirectoryUtils
from siada_ui.acp_host import BrowserAcpHost

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def isolate_saved_sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(DirectoryUtils, "get_global_temp_dir", lambda: str(tmp_path / "saved-sessions"))


def test_desktop_scroll_dismisses_file_error_without_rewriting_scroll_button(tmp_path, monkeypatch):
    monkeypatch.setattr(InteractivePages, "start", lambda _worker: None)
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    host = BrowserAcpHost(
        command=(sys.executable, str(ROOT / "tests/ui/fixtures/acp_agent.py")),
        workspace=tmp_path,
    )
    monkeypatch.setattr("siada_ui.acp_host.BrowserAcpHost", lambda: host)
    history = tmp_path / "scroll-session.json"
    history.write_text(json.dumps({"cwd": str(tmp_path), "messages": [
        {"role": "user", "content": "Test scroll"},
        {"role": "assistant", "content": "\n\n".join(
            [f"History paragraph {index}" for index in range(80)] + ["[Result](heatmap.png)"]
        )},
    ]}))
    (tmp_path / "scroll-session.active").touch()
    data = tmp_path / "data"
    web = ProactiveWebRuntime(ClientConfig(True, 0), data, services=ProactiveWebServices(data))
    web.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 860, "height": 650})
            page.add_init_script("""window.siadaDesktop = {
                conversationOptions: async () => ({ clientName: 'siada-desktop' }),
                fileAction: async () => { throw new Error('文件不在当前会话工作目录内或不可读取。'); },
            };""")
            page.goto(web.wait_for_listener()["url"] + "/#talk/scroll-session")
            feed = page.get_by_role("log", name="对话消息")
            menu = feed.get_by_role("button", name="heatmap.png 的更多打开方式")
            menu.scroll_into_view_if_needed(timeout=5000)
            menu.click()
            toast = page.locator("#toast")
            expect(toast).to_have_class("toast visible")
            expect(toast).to_have_text("文件不在当前会话工作目录内或不可读取。")

            feed.hover(position={"x": 140, "y": 110})
            top_before = feed.evaluate("feed => feed.scrollTop")
            page.mouse.wheel(0, -450)
            jump = page.get_by_role("button", name="跳到最新消息")
            expect(jump).to_be_visible()
            assert feed.evaluate("feed => feed.scrollTop") < top_before
            expect(toast).to_have_class("toast", timeout=1000)
            expect(page.locator(".conversation-room-header")).to_have_css("backdrop-filter", "none")
            assert feed.evaluate("""feed => {
                const fade = getComputedStyle(feed.parentElement, '::before');
                return fade.blockSize === '40px' && fade.backdropFilter === 'none' &&
                    fade.maskImage.startsWith('linear-gradient(');
            }""")
            # Continued scrolling should not rewrite the already-visible jump button.
            jump.evaluate("""button => {
                window.jumpMutations = 0;
                new MutationObserver(records => window.jumpMutations += records.length)
                    .observe(button, {attributes: true, attributeFilter: ['hidden']});
            }""")
            assert feed.evaluate("""async feed => {
                feed.scrollTop -= 220;
                await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
                return window.jumpMutations;
            }""") == 0
            jump.click()
            expect(jump).to_be_hidden()
            assert feed.evaluate("feed => Math.abs(feed.scrollHeight - feed.clientHeight - feed.scrollTop) <= 1")
            browser.close()
    finally:
        web.stop()


def test_conversation_refresh_preserves_ime_composition(tmp_path, monkeypatch):
    monkeypatch.setattr(InteractivePages, "start", lambda _worker: None)
    host = BrowserAcpHost(
        command=(sys.executable, str(ROOT / "siada_app/acp-fixture.py")),
        workspace=tmp_path,
    )
    monkeypatch.setattr("siada_ui.acp_host.BrowserAcpHost", lambda: host)
    data = tmp_path / "data"
    services = ProactiveWebServices(data, enable_cloud=False)
    web = ProactiveWebRuntime(ClientConfig(True, 0), data, services=services)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 980, "height": 640})
            page.goto(status["url"] + "/#talk")
            field = page.locator("#talk-input")
            expect(page.get_by_role("button", name="添加附件")).to_be_enabled()
            field.fill("你好，")
            field.evaluate("field => field.dataset.originalEditor = ''")
            original = page.locator("#talk-input[data-original-editor]")
            cdp = page.context.new_cdp_session(page)
            cdp.send("Input.imeSetComposition", {
                "text": "xiang y", "selectionStart": 7, "selectionEnd": 7,
            })
            expect(field).to_have_value("你好，xiang y")
            expect(field).to_have_attribute("data-composing", "")
            # Crossing this breakpoint refreshes the full conversation view.
            page.evaluate("""() => {
                matchMedia('(min-width: 821px)').addEventListener('change', () => {
                    document.documentElement.dataset.breakpointCrossed = '';
                }, { once: true });
            }""")
            page.set_viewport_size({"width": 800, "height": 640})
            expect(page.locator("html")).to_have_attribute("data-breakpoint-crossed", "")
            expect(original).to_be_focused()
            field.dispatch_event("keydown", {"key": "Enter", "bubbles": True, "cancelable": True})
            expect(field).to_have_value("你好，xiang y")
            cdp.send("Input.insertText", {"text": "想要"})
            expect(field).to_have_value("你好，想要")
            expect(original).to_have_count(0)
            expect(field).to_be_focused()
            field.press("Enter")
            expect(page.locator("#conversation-feed")).to_contain_text("你好，想要 [fixture-standard]")
            browser.close()
    finally:
        web.stop()


def test_pasted_conversation_files_join_draft_and_reach_acp(tmp_path, monkeypatch):
    monkeypatch.setattr(InteractivePages, "start", lambda _worker: None)
    host = BrowserAcpHost(
        command=(sys.executable, str(ROOT / "siada_app/acp-fixture.py")),
        workspace=tmp_path,
    )
    monkeypatch.setattr("siada_ui.acp_host.BrowserAcpHost", lambda: host)
    data = tmp_path / "data"
    services = ProactiveWebServices(data, enable_cloud=False)
    web = ProactiveWebRuntime(ClientConfig(True, 0), data, services=services)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page()
            prompts = []

            def record_frame(payload):
                message = json.loads(payload)
                if message.get("method") == "session/prompt":
                    prompts.append(message["params"]["prompt"])

            page.on("websocket", lambda socket: socket.on("framesent", record_frame))
            page.goto(status["url"] + "/#talk")
            editor = page.locator("#talk-input")
            expect(page.get_by_role("button", name="添加附件")).to_be_enabled()
            editor.fill("Fixture file attachments")
            assert editor.evaluate("""editor => {
                const clipboard = new DataTransfer();
                clipboard.setData("text/plain", "plain text");
                return editor.dispatchEvent(new ClipboardEvent("paste", {
                    clipboardData: clipboard, bubbles: true, cancelable: true,
                }));
            }""")
            image = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/"
                     "x8AAwMCAO+jf2sAAAAASUVORK5CYII=")
            for name, mime, data in (
                ("image.png", "image/png", image),
                ("notes.txt", "", "Rml4dHVyZSBkb2N1bWVudCBjb250ZW50"),
                ("sample.pdf", "application/pdf", "JVBERi1maXh0dXJl"),
            ):
                assert not editor.evaluate("""(editor, [name, mime, data]) => {
                    const clipboard = new DataTransfer();
                    const bytes = Uint8Array.from(atob(data), char => char.charCodeAt(0));
                    clipboard.items.add(new File([bytes], name, { type: mime }));
                    return editor.dispatchEvent(new ClipboardEvent("paste", {
                        clipboardData: clipboard, bubbles: true, cancelable: true,
                    }));
                }""", [name, mime, data])
                expect(page.get_by_role("button", name=f"移除 {name}")).to_be_visible()
            image_button = page.get_by_role("button", name="预览 image.png")
            image_button.hover()
            hint = page.get_by_role("tooltip")
            expect(hint.get_by_role("img", name="image.png")).to_be_visible()
            expect(page.get_by_role("dialog", name="image.png")).to_have_count(0)
            assert not prompts
            hint.hover()
            expect(hint.get_by_role("img", name="image.png")).to_be_visible()
            editor.hover()
            expect(hint).to_have_count(0)
            image_button.click()
            preview = page.get_by_role("dialog", name="image.png")
            picture = preview.get_by_role("img", name="image.png")
            expect(picture).to_be_visible()
            assert picture.evaluate("image => image.naturalWidth") == 1
            page.keyboard.press("Escape")
            expect(preview).to_have_count(0)
            expect(image_button).to_be_focused()

            notes_button = page.get_by_role("button", name="预览 notes.txt")
            page.keyboard.press("Tab")
            page.keyboard.press("Tab")
            expect(notes_button).to_be_focused()
            expect(hint.locator("pre")).to_have_text("Fixture document content")
            page.keyboard.press("Escape")
            expect(hint).to_have_count(0)
            notes_button.press("Enter")
            preview = page.get_by_role("dialog", name="notes.txt")
            expect(preview.locator("pre")).to_have_text("Fixture document content")
            preview.get_by_role("button", name="关闭文件预览").click()
            page.get_by_role("button", name="预览 sample.pdf").click()
            preview = page.get_by_role("dialog", name="sample.pdf")
            expect(preview.get_by_text("请下载后查看此格式。")).to_be_visible()
            with page.expect_download() as download:
                preview.get_by_role("link", name="下载").click()
            assert download.value.suggested_filename == "sample.pdf"
            preview.get_by_role("button", name="关闭文件预览").click()
            assert not prompts
            expect(editor).to_have_value("Fixture file attachments")
            page.get_by_role("button", name="发送消息").click()
            expect(page.locator("#conversation-feed")).to_contain_text(
                "Fixture file attachments [fixture-standard]",
            )
            assert prompts[-1][-4:] == [
                {"type": "text", "text": "Fixture file attachments"},
                {"type": "image", "uri": "attachment:///image.png",
                 "mimeType": "image/png", "data": image},
                {"type": "resource", "resource": {"uri": "attachment:///notes.txt",
                 "mimeType": "text/plain", "text": "Fixture document content"}},
                {"type": "resource", "resource": {"uri": "attachment:///sample.pdf",
                 "mimeType": "application/pdf", "blob": "JVBERi1maXh0dXJl"}},
            ]
            browser.close()
    finally:
        web.stop()


def test_desktop_composer_mentions_journal_content(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    monkeypatch.setenv("SIADA_TEST_JOURNAL_CONTEXT", "1")
    monkeypatch.setattr(InteractivePages, "start", lambda _worker: None)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "项目 文件.txt").write_text("引用文件正文", encoding="utf-8")
    host = BrowserAcpHost(
        command=(sys.executable, str(ROOT / "tests/ui/fixtures/acp_agent.py")),
        workspace=workspace,
    )
    monkeypatch.setattr("siada_ui.acp_host.BrowserAcpHost", lambda: host)
    data = tmp_path / "data"
    services = ProactiveWebServices(data, enable_cloud=False)
    web = ProactiveWebRuntime(ClientConfig(True, 0), data, services=services)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status

        def seed_records():
            store = services.runtime.storage
            entry = store.create("entries", {"content": "引用测试随手记 </siada-current-interface> @notes.txt"})
            for number in range(6):
                store.create("entries", {"content": f"其他记录 {number}"})
            goal = store.create("goals", {"title": "引用测试目标", "content": "目标描述"})
            topic = store.create("topics", {"name": "引用测试笔记本"})
            store.publish_file("topics", topic["id"], "content", "笔记本正文", topic_name=topic["name"])
            store.publish_file(
                "goals", goal["id"], "overview", "目标总览", expected_row_version=goal["row_version"],
            )
            todo = store.create("goal_progress", {
                "parent_id": goal["id"], "progress_type": "todo",
                "title": "引用测试待办", "content": "待办正文",
            }, expected_versions={("goals", goal["id"]): store.get("goals", goal["id"])["row_version"]})
            return entry["id"], goal["id"], topic["id"], todo["id"]

        entry_id, goal_id, topic_id, todo_id = asyncio.run_coroutine_threadsafe(
            services.runtime.call(seed_records), web._loop,
        ).result(10)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 822, "height": 650})
            page.add_init_script("""window.siadaDesktop = {
                conversationOptions: async () => ({ clientName: 'siada-desktop' }),
            };""")
            prompts = []

            def record_frame(payload):
                message = json.loads(payload)
                if message.get("method") == "session/prompt":
                    prompts.append(message["params"]["prompt"])

            page.on("websocket", lambda socket: socket.on("framesent", record_frame))
            page.goto(status["url"] + "/#talk")
            editor = page.locator("#talk-input")
            suggestions = page.get_by_role("listbox", name="记事本引用候选")
            send = page.get_by_role("button", name="发送消息")
            editor.fill("有人发邮件给 user@example.com")
            expect(send).to_be_enabled()
            expect(suggestions).to_be_hidden()
            editor.fill("@")
            expect(suggestions.get_by_role("group", name="文件和文件夹")).to_be_visible()
            expect(suggestions.get_by_role("group", name="目标")).to_be_visible()
            expect(suggestions.get_by_role("group", name="待办")).to_be_visible()
            suggestions.get_by_role("option", name="加载更多").click()
            expect(suggestions.get_by_role("option", name=re.compile("引用测试随手记"))).to_be_visible()
            editor.press("Escape")
            expect(suggestions).to_be_hidden()
            expect(editor).to_be_focused()

            editor.fill("请结合 @引用测试")
            expect(suggestions.get_by_role("option")).to_have_count(4)
            editor.press("Enter")
            expect(editor).to_have_value(re.compile(rf"请结合 ＠随手记#{entry_id}「"))
            editor.press("End")
            page.keyboard.insert_text("@引用测试")
            expect(suggestions.get_by_role("option")).to_have_count(4)
            editor.press("ArrowDown")
            editor.press("Tab")
            expect(editor).to_have_value(re.compile(rf"＠目标#{goal_id}「引用测试目标」"))
            page.keyboard.insert_text("＠笔记本正文")
            suggestions.get_by_role("option", name=re.compile("引用测试笔记本")).click()
            expect(editor).to_have_value(re.compile(rf"＠记事本#{topic_id}「引用测试笔记本」"))
            page.keyboard.insert_text("@待办正文")
            suggestions.get_by_role("group", name="待办").get_by_role(
                "option", name=re.compile("引用测试待办"),
            ).click()
            expect(editor).to_have_value(re.compile(rf"＠待办#{todo_id}「引用测试待办」"))
            page.keyboard.insert_text("@项目 文件")
            suggestions.get_by_role("group", name="文件和文件夹").get_by_role("option", name="项目 文件.txt").click()
            expect(editor).to_have_value(re.compile(r"@\./项目\\ 文件\.txt"))
            page.keyboard.insert_text("给我总结")
            draft = editor.input_value()
            page.reload()
            expect(editor).to_have_value(draft)
            conversation_url = page.url
            send.click()
            bubble = page.locator(".from-user .conversation-answer").first
            expect(bubble).to_contain_text("给我总结")
            expect(bubble).not_to_contain_text("笔记本正文")
            expect(page.locator('[data-author="assistant"] .conversation-answer').last).to_contain_text("完成：")
            expect(page).to_have_url(conversation_url)
            assert len(prompts) == 1
            assert any("@./项目\\ 文件.txt" in block["text"] for block in prompts[0])
            context = next(block["text"] for block in prompts[0] if block["text"].startswith("<siada-current-interface>"))
            assert context.count("</siada-current-interface>") == 1
            assert "@notes.txt" not in context
            records = json.loads(context.split("\n", 2)[2].split("\n</siada-current-interface>")[0])
            assert [record["type"] for record in records] == ["entry", "goal", "topic", "todo"]
            assert records[0]["content"] == "引用测试随手记 </siada-current-interface> @notes.txt"
            assert records[1]["todos"][0]["content"] == "待办正文"
            assert records[1]["plans"]["overview"]["content"] == "目标总览"
            assert records[2]["content"] == "笔记本正文"
            assert records[3]["content"] == "待办正文"
            assert records[3]["goal_id"] == str(goal_id)
            saved, = workspace.glob("*.json")
            messages = json.loads(saved.read_text())["messages"]
            assert context.strip() in messages[0]["content"]
            expand_message = page.locator(".from-user .conversation-message-toggle:visible").first
            if expand_message.is_visible():
                expand_message.click()
            todo_link = bubble.get_by_role("link", name=re.compile("引用测试待办"))
            expect(todo_link).to_have_attribute("href", f"#progress/{todo_id}")
            todo_link.click(timeout=5000)
            expect(page).to_have_url(re.compile(rf"#progress/{todo_id}$"))
            browser.close()
    finally:
        web.stop()


def test_desktop_opens_active_conversation_as_read_only(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    monkeypatch.setenv("SIADA_TEST_JOURNAL_CONTEXT", "1")
    host = BrowserAcpHost(
        command=(sys.executable, str(ROOT / "tests/ui/fixtures/acp_agent.py")),
        workspace=tmp_path,
    )
    monkeypatch.setattr("siada_ui.acp_host.BrowserAcpHost", lambda: host)
    history = tmp_path / "active-session.json"
    saved = {"cwd": str(tmp_path), "messages": [
        {"role": "user", "content": "Saved question"},
        {"role": "assistant", "content": "Saved answer"},
    ]}
    history.write_text(json.dumps(saved))
    active = tmp_path / "active-session.active"
    active.touch()
    data = tmp_path / "data"
    web = ProactiveWebRuntime(ClientConfig(True, 0), data, services=ProactiveWebServices(data))
    web.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 850, "height": 650})
            page.add_init_script("""window.siadaDesktop = {
                conversationOptions: async () => ({ clientName: 'siada-desktop' }),
            };""")
            url = web.wait_for_listener()["url"] + "/#talk/active-session"
            page.goto(url)
            feed = page.get_by_role("log", name="对话消息")
            messages = feed.locator(".conversation-message")
            expect(messages).to_have_count(3)
            expect(messages.nth(0).locator(".conversation-answer")).to_have_text("Saved question")
            expect(messages.nth(1)).to_contain_text("Saved answer")
            notice = messages.nth(2)
            expect(notice).to_have_attribute("data-author", "system")
            expect(notice).to_contain_text("另一个 Siada 进程")
            expect(notice.locator(".conversation-message-main")).to_have_css("padding-inline-start", "12px")
            expect(page.locator(".conversation-room > .content-error")).to_have_count(0)
            expect(page.locator("#talk-input")).to_have_attribute("readonly", "")
            expect(page.get_by_role("button", name="添加附件")).to_be_disabled()
            expect(page).to_have_url(url)

            retry = feed.get_by_role("button", name="重新打开会话")
            saved["messages"].extend([
                {"role": "user", "content": "New saved question"},
                {"role": "assistant", "content": "New saved answer"},
            ])
            history.write_text(json.dumps(saved))
            retry.click()
            expect(feed.get_by_text("New saved answer", exact=True)).to_be_visible()
            expect(retry).to_be_enabled()
            expect(messages).to_have_count(5)
            assert json.loads(history.read_text()) == saved

            active.unlink()
            retry.click()
            expect(messages).to_have_count(4)
            expect(page.locator("#talk-input")).to_be_editable()
            editor = page.locator("#talk-input")
            editor.fill("Continue here")
            page.get_by_role("button", name="发送消息").click()
            expect(feed.get_by_text("完成：Continue here", exact=True)).to_be_visible()
            expect(page).to_have_url(url)
            browser.close()
    finally:
        web.stop()


def test_user_message_uses_theme_colors_and_collapses_when_it_wraps(tmp_path, monkeypatch):
    host = BrowserAcpHost(
        command=(sys.executable, str(ROOT / "siada_app/acp-fixture.py")),
        workspace=tmp_path,
    )
    monkeypatch.setattr("siada_ui.acp_host.BrowserAcpHost", lambda: host)
    data = tmp_path / "data"
    web = ProactiveWebRuntime(ClientConfig(True, 0), data, services=ProactiveWebServices(data))
    web.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 1000, "height": 650})
            cdp = page.context.new_cdp_session(page)

            def set_sidebar_theme(scheme):
                cdp.send("Emulation.setEmulatedMedia", {"features": [
                    {"name": "prefers-color-scheme", "value": scheme},
                    {"name": "prefers-reduced-transparency", "value": "reduce"},
                ]})

            set_sidebar_theme("light")
            page.add_init_script("""window.siadaDesktop = {
                conversationOptions: async () => ({ clientName: 'siada-desktop' }),
            };""")
            page.goto(web.wait_for_listener()["url"] + "/#talk")
            editor = page.locator("#talk-input")
            send = page.get_by_role("button", name="发送消息")
            bubbles = page.locator(".from-user .conversation-message-main")
            sidebar = page.locator(".workspace-rail")

            def prompt(value):
                editor.fill(value)
                send.click()
                expect(bubbles.last).to_contain_text(value.splitlines()[0])
                expect(page.locator('[data-action="ac-cancel"]')).to_be_hidden()

            prompt("分析当前项目")
            expect(bubbles.first.locator(".conversation-message-toggle")).to_be_hidden()
            expect(bubbles.first).to_have_css("background-color", "rgb(242, 239, 235)")
            expect(sidebar).to_have_css("background-color", "rgb(236, 236, 241)")

            line = "请先分析当前项目的目录结构，再检查现有测试覆盖的范围。"
            prompt("\n".join([line] * 6))
            bubble = bubbles.last
            toggle = bubble.locator(".conversation-message-toggle")
            expect(toggle).to_be_hidden()
            page.set_viewport_size({"width": 375, "height": 650})
            expect(toggle).to_have_text("展开全文")
            expect(toggle).to_be_visible()
            answer = bubble.locator(".conversation-answer")
            assert answer.evaluate("""el => el.scrollHeight > el.clientHeight &&
                Math.abs(el.clientHeight - parseFloat(getComputedStyle(el).lineHeight) * 6) < 1""")
            toggle.press("Enter")
            expect(toggle).to_have_attribute("aria-expanded", "true")
            assert answer.evaluate("el => el.scrollHeight === el.clientHeight")
            toggle.click()
            expect(toggle).to_have_attribute("aria-expanded", "false")
            page.set_viewport_size({"width": 1000, "height": 650})
            expect(toggle).to_be_hidden()
            prompt("\n".join([
                "帮我分析当前项目，先从目录结构开始。",
                "梳理客户端、服务端和本地工具的入口。",
                "看一下各模块之间如何传递消息。",
                "列出运行和测试常用的命令。",
                "找出已有测试覆盖的主要场景。",
                "给我一份按模块组织的阅读顺序。",
                "最后说明哪些结论还需要实测。",
            ]))
            expect(toggle).to_be_visible()
            bubble.evaluate("el => el.scrollIntoView({ block: 'center', behavior: 'instant' })")
            page.screenshot(path=tmp_path / "siada-user-message-preview.png")
            set_sidebar_theme("dark")
            expect(bubble).to_have_css("background-color", "rgb(43, 43, 39)")
            expect(sidebar).to_have_css("background-color", "rgb(36, 38, 49)")
            browser.close()
    finally:
        web.stop()


def test_recent_refresh_arrow_orbits_a_fixed_track(tmp_path, monkeypatch):
    host = BrowserAcpHost(
        command=(sys.executable, str(ROOT / "siada_app/acp-fixture.py")),
        workspace=tmp_path,
    )
    monkeypatch.setattr("siada_ui.acp_host.BrowserAcpHost", lambda: host)
    data = tmp_path / "data"
    web = ProactiveWebRuntime(ClientConfig(True, 0), data, services=ProactiveWebServices(data))
    web.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 822, "height": 650}, reduced_motion="no-preference")
            page.goto(web.wait_for_listener()["url"] + "/#talk")
            refresh = page.get_by_role("button", name="刷新历史")
            expect(refresh).to_be_enabled()
            toolbar_icons = page.locator(
                ".conversation-history-header :is(.conversation-search-trigger, "
                ".conversation-view-trigger, .conversation-refresh-trigger) > svg"
            )
            centers = toolbar_icons.evaluate_all("""icons => icons.map(icon => {
                const {x, y, width, height} = icon.getBBox();
                return new DOMPoint(x + width / 2, y + height / 2).matrixTransform(icon.getScreenCTM()).y;
            })""")
            assert len(centers) == 3
            assert max(centers) - min(centers) < 0.5
            assert refresh.evaluate("""button => {
                button.click();
                const active = document.querySelector(".conversation-refresh-trigger");
                const track = active.querySelector("circle");
                const arrow = active.querySelector(".conversation-refresh-arrow");
                const [animation] = arrow.getAnimations();
                animation.currentTime = animation.effect.getTiming().duration / 4;
                const tip = new DOMPoint(20, 12).matrixTransform(arrow.getScreenCTM());
                const expected = new DOMPoint(12, 20).matrixTransform(track.getScreenCTM());
                return track.getAnimations().length === 0 && Math.hypot(tip.x - expected.x, tip.y - expected.y) < 0.05;
            }""")
            expect(refresh).to_be_enabled()
            page.emulate_media(reduced_motion="reduce")
            assert refresh.evaluate("""button => {
                button.click();
                const active = document.querySelector(".conversation-refresh-trigger");
                return active.getAttribute("aria-busy") === "true" &&
                    active.querySelector(".conversation-refresh-arrow").getAnimations().length === 0;
            }""")
            expect(refresh).to_be_enabled()
            browser.close()
    finally:
        web.stop()


def test_desktop_recent_conversations_filter_and_navigate(tmp_path, monkeypatch):
    config_path = tmp_path / "conf.yaml"
    monkeypatch.setattr("siada.config.conf_store.get_conf_path", lambda: config_path)
    config_path.write_text("llm_config:\n  provider: default\n", encoding="utf-8")
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if not chrome.is_file():
        pytest.skip("Chrome is required")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    host = BrowserAcpHost(
        command=(sys.executable, str(ROOT / "siada_app/acp-fixture.py")),
        workspace=workspace,
    )
    monkeypatch.setattr("siada_ui.acp_host.BrowserAcpHost", lambda: host)
    data = tmp_path / "data"
    web = ProactiveWebRuntime(ClientConfig(True, 0), data, services=ProactiveWebServices(data))
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=str(chrome), headless=True,
                ignore_default_args=["--hide-scrollbars"],
            )
            page = browser.new_page(viewport={"width": 822, "height": 650})
            sent_methods = []
            page.on("websocket", lambda socket: socket.on(
                "framesent", lambda payload: sent_methods.append(json.loads(payload).get("method"))
            ))
            page.add_init_script("""((workspace) => {
              let finishVoice;
              window.siadaDesktop = {
                conversationOptions: async () => ({ workspace, clientName: 'siada-desktop' }),
                voiceInput: async (action) => {
                  if (action === 'start') return new Promise(resolve => { finishVoice = resolve; });
                  finishVoice(action === 'finish' ? '语音测试' : null);
                },
              };
            })(""" + json.dumps(str(workspace)) + ");")
            page.goto(status["url"] + "/#talk")
            recent = page.get_by_role("navigation", name="最近会话")
            expect(recent.get_by_text("Fixture history", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="语音输入不可用")).to_be_disabled()
            config_path.write_text("llm_config:\n  provider: li\n", encoding="utf-8")
            page.evaluate("window.dispatchEvent(new Event('focus'))")
            expect(page.get_by_role("button", name="开始录音")).to_be_enabled()
            expect(recent.get_by_text("Fixture CLI", exact=True)).to_be_visible()
            expect(recent.get_by_text("Fixture empty", exact=True)).to_have_count(0)
            expect(recent.get_by_text("Fixture Lark", exact=True)).to_have_count(0)
            field = page.locator("#talk-input")
            commands = page.get_by_role("listbox", name="指令候选")
            command_menu = page.locator("#conversation-command-list")
            composer = page.locator(".conversation-composer")
            expect(page.get_by_text("可用命令", exact=True)).to_have_count(0)
            expect(commands).to_be_hidden()
            field.fill("/")
            expect(commands.get_by_role("option")).to_have_count(15)
            menu_box, composer_box = command_menu.bounding_box(), composer.bounding_box()
            assert menu_box["x"] == pytest.approx(composer_box["x"], abs=1)
            assert menu_box["width"] == pytest.approx(composer_box["width"], abs=1)
            assert menu_box["y"] + menu_box["height"] == pytest.approx(composer_box["y"] - 4, abs=1)
            expect(command_menu).to_have_attribute("data-overflow-below", "")
            scrollbar = commands.evaluate("""list => {
                const rail = getComputedStyle(list, '::-webkit-scrollbar');
                const track = getComputedStyle(list, '::-webkit-scrollbar-track');
                const thumb = getComputedStyle(list, '::-webkit-scrollbar-thumb');
                return [list.offsetWidth - list.clientWidth, rail.width, track.marginBlockStart,
                    track.marginBlockEnd, thumb.borderLeftWidth, thumb.backgroundClip];
            }""")
            assert scrollbar == [6, "6px", "12px", "12px", "2px", "content-box"]
            for scheme, color in (("dark", "rgb(84, 85, 87)"), ("light", "rgb(229, 229, 229)")):
                page.emulate_media(color_scheme=scheme)
                assert commands.evaluate(
                    "list => getComputedStyle(list, '::-webkit-scrollbar-thumb').backgroundColor"
                ) == color
            list_box = commands.bounding_box()
            rail_x = list_box["x"] + list_box["width"] - 3
            page.mouse.move(rail_x, list_box["y"] + 26)
            page.mouse.down()
            page.mouse.move(rail_x, list_box["y"] + list_box["height"] - 20, steps=8)
            page.mouse.up()
            expect(command_menu).not_to_have_attribute("data-overflow-below", "")
            assert commands.evaluate("list => list.scrollTop > 0")
            expect(field).to_be_focused()
            page.mouse.move(list_box["x"] + list_box["width"] / 2, list_box["y"] + 50)
            page.mouse.wheel(0, -800)
            expect(command_menu).to_have_attribute("data-overflow-below", "")
            field.fill("")
            field.fill("/")
            field.press("ArrowUp")
            expect(commands.get_by_role("option", selected=True)).to_contain_text("/status")
            expect(command_menu).not_to_have_attribute("data-overflow-below", "")
            commands.get_by_role("option", name="/compact Fixture compact").hover()
            expect(commands.get_by_role("option", selected=True)).to_contain_text("/compact")
            field.press("ArrowUp")
            expect(commands.get_by_role("option", selected=True)).to_contain_text("/help")
            field.press("Escape")
            expect(commands).to_be_hidden()
            expect(field).to_have_value("/")
            field.press("ArrowDown")
            expect(commands).to_be_hidden()
            field.fill("/cmpt")
            expect(commands.get_by_role("option", selected=True)).to_have_text("/compact Fixture compact")
            expect(command_menu).not_to_have_attribute("data-overflow-below", "")
            field.dispatch_event("compositionstart")
            expect(commands).to_be_hidden()
            field.dispatch_event("keydown", {"key": "Enter", "isComposing": True})
            expect(field).to_have_value("/cmpt")
            field.dispatch_event("compositionend")
            expect(commands).to_be_visible()
            field.press("Enter")
            expect(field).to_have_value("/compact ")
            expect(commands).to_be_hidden()
            field.fill("/st")
            field.press("Tab")
            expect(field).to_have_value("/status ")
            expect(field).to_be_focused()
            field.fill("/hel")
            commands.get_by_role("option").click()
            expect(field).to_have_value("/help ")
            expect(field).to_be_focused()
            field.fill("/missing")
            expect(commands).to_be_hidden()
            field.fill("text /help")
            expect(commands).to_be_hidden()
            field.fill("/")
            expect(commands).to_be_visible()
            page.locator(".conversation-room-title h1").click()
            expect(commands).to_be_hidden()
            expect(field).to_have_value("/")
            assert "session/prompt" not in sent_methods
            field.fill("")
            mic = page.get_by_role("button", name="开始录音")
            expect(mic).to_be_enabled()
            expect(page.get_by_role("button", name="发送消息")).to_be_hidden()
            field.fill("原有草稿")
            mic.click()
            expect(page.locator(".conversation-mic.is-recording")).to_be_visible()
            page.get_by_role("button", name="结束录音").click()
            expect(field).to_have_value("原有草稿语音测试")
            expect(page.get_by_role("button", name="发送消息")).to_be_enabled()
            assert "session/prompt" not in sent_methods
            field.fill("")
            sidebar = page.locator("#conversation-sessions")
            new_session = sidebar.get_by_role("button", name="新会话")
            collapse = sidebar.get_by_role("button", name="折叠会话栏")
            back = page.get_by_role("button", name="返回上一处")
            conversation_tab = page.locator(".workspace-rail").get_by_role("link", name="对话", exact=True)
            wordmark = page.locator(".workspace-rail > .workspace-wordmark")
            expect(wordmark).to_have_text("Siada")
            expect(wordmark.locator("a, button, img, svg")).to_have_count(0)
            assert wordmark.evaluate("element => element.tabIndex === -1")
            assert wordmark.bounding_box()["y"] < conversation_tab.bounding_box()["y"]
            expect(page.locator(".conversation-room-header")).to_have_css("-webkit-app-region", "drag")
            for control in (collapse, back, page.get_by_role("button", name="全屏", exact=True),
                            sidebar.get_by_role("button", name="调整历史对话宽度")):
                expect(control).to_have_css("-webkit-app-region", "no-drag")
            assert sidebar.evaluate("el => getComputedStyle(el, '::before').webkitAppRegion") == "drag"
            for control, reference in ((collapse, back), (new_session, conversation_tab)):
                actual_box, reference_box = control.bounding_box(), reference.bounding_box()
                actual_center = actual_box["y"] + actual_box["height"] / 2
                reference_center = reference_box["y"] + reference_box["height"] / 2
                assert abs(actual_center - reference_center) < 1, (actual_center, reference_center)
            rail = page.locator(".workspace-rail")
            expand = page.get_by_role("button", name="展开会话栏")
            fullscreen = page.get_by_role("button", name="全屏", exact=True)
            exit_fullscreen = page.get_by_role("button", name="退出全屏", exact=True)
            fullscreen.click()
            expect(rail).to_be_hidden()
            expect(sidebar).to_be_hidden()
            expect(exit_fullscreen).to_be_focused()
            assert expand.bounding_box()["x"] == 80
            expand.click()
            assert collapse.bounding_box()["x"] == 80
            collapse.click()
            expect(expand).to_be_focused()
            expand.press("Escape")
            expect(rail).to_be_visible()
            expect(sidebar).to_be_visible()
            expect(fullscreen).to_be_focused()
            collapse.click()
            fullscreen.click()
            expect(sidebar).to_be_hidden()
            assert expand.bounding_box()["x"] == 80
            expand.click()
            exit_fullscreen.click()
            expect(rail).to_be_visible()
            expect(sidebar).to_be_hidden()
            rail_box = rail.bounding_box()
            assert expand.bounding_box()["x"] == rail_box["x"] + rail_box["width"] + 24
            expand.click()
            refresh = sidebar.get_by_role("button", name="刷新历史")
            for removed in ("插件", "自动化任务", "更多"):
                expect(sidebar.get_by_text(removed, exact=True)).to_have_count(0)
            expect(sidebar.get_by_role("button", name="设置工作目录")).to_have_count(0)
            expect(recent.get_by_role("link").first).to_have_attribute("aria-current", "page")
            expect(recent.get_by_role("link").first).to_have_text("新会话")
            for reduced_motion in ("no-preference", "reduce"):
                page.emulate_media(reduced_motion=reduced_motion)
                previous_lists = sent_methods.count("session/list")
                expect(refresh).to_be_enabled()
                assert page.evaluate("""() => {
                    const selector = '.conversation-refresh-trigger';
                    const button = document.querySelector(selector);
                    button.focus();
                    button.click();
                    const active = document.querySelector(selector);
                    active.click();
                    const icon = active.querySelector('svg');
                    return {
                        busy: active.getAttribute('aria-busy') === 'true',
                        trackAnimations: icon.querySelector('circle').getAnimations().length,
                        arrowAnimations: icon.querySelector('g').getAnimations().length,
                    };
                }""") == {
                    "busy": True,
                    "trackAnimations": 0,
                    "arrowAnimations": int(reduced_motion == "no-preference"),
                }
                expect(refresh).to_be_enabled()
                expect(refresh).to_be_focused()
                assert sent_methods.count("session/list") == previous_lists + 1
            page.emulate_media(reduced_motion="no-preference")
            expect(recent.locator('[aria-current="page"]')).to_have_text("Current fixture")
            history_frame = sidebar.locator(".conversation-history-list-frame")
            expect(history_frame).to_have_attribute("data-overflow-below", "")
            assert recent.evaluate("list => list.offsetWidth - list.clientWidth") == 6
            for scheme, color in (("dark", "rgb(84, 85, 87)"), ("light", "rgb(229, 229, 229)")):
                page.emulate_media(color_scheme=scheme)
                assert recent.evaluate(
                    "list => getComputedStyle(list, '::-webkit-scrollbar-thumb').backgroundColor"
                ) == color
            history_box = recent.bounding_box()
            rail_x = history_box["x"] + history_box["width"] - 3
            page.mouse.move(rail_x, history_box["y"] + 26)
            page.mouse.down()
            page.mouse.move(rail_x, history_box["y"] + history_box["height"] - 20, steps=8)
            page.mouse.up()
            expect(history_frame).not_to_have_attribute("data-overflow-below", "")
            assert recent.evaluate("list => list.scrollTop > 0")
            expect(new_session).to_be_in_viewport()
            page.mouse.move(history_box["x"] + history_box["width"] / 2, history_box["y"] + 50)
            page.mouse.wheel(0, -1000)
            expect(history_frame).to_have_attribute("data-overflow-below", "")
            search_trigger = page.get_by_role("button", name="搜索会话")
            history_search = page.get_by_role("searchbox", name="搜索会话")
            recent_toggle = sidebar.get_by_role("button", name="最近", exact=True)
            expect(recent_toggle).to_have_attribute("aria-expanded", "true")
            recent_toggle.press("Enter")
            expect(recent_toggle).to_be_focused()
            expect(recent_toggle).to_have_attribute("aria-expanded", "false")
            expect(recent).to_be_hidden()
            expect(new_session).to_be_visible()
            search_trigger.click()
            expect(recent).to_be_visible()
            page.locator(".conversation-room-header h1").click()
            expect(recent).to_be_hidden()
            recent_toggle.click()
            expect(recent).to_be_visible()
            expect(search_trigger).to_have_attribute("aria-expanded", "false")
            expect(history_search).to_be_hidden()
            search_trigger.click()
            expect(history_search).to_be_focused()
            expect(sidebar.get_by_role("heading", name="最近", exact=True)).to_be_hidden()
            search_box = history_search.bounding_box()
            new_box = new_session.bounding_box()
            assert search_box["height"] == 32
            assert (search_box["x"], search_box["width"]) == (new_box["x"], new_box["width"])
            page.locator(".conversation-room-header h1").click()
            expect(history_search).to_be_hidden()
            search_trigger.press("Enter")
            expect(search_trigger).to_have_attribute("aria-expanded", "true")
            expect(history_search).to_be_focused()
            history_search.fill("fixture cli")
            expect(recent.get_by_text("Fixture CLI", exact=True)).to_be_visible()
            expect(recent.get_by_text("Fixture history", exact=True)).to_have_count(0)
            expect(history_frame).not_to_have_attribute("data-overflow-below", "")
            assert recent.evaluate("list => list.offsetWidth - list.clientWidth") == 6
            page.locator(".conversation-room-header h1").click()
            expect(history_search).to_have_value("fixture cli")
            history_search.press("ArrowDown")
            expect(recent.get_by_role("link")).to_be_focused()
            recent.get_by_role("link").press("Escape")
            expect(search_trigger).to_be_focused()
            expect(history_search).to_be_hidden()
            expect(recent.get_by_text("Fixture history", exact=True)).to_be_visible()
            search_trigger.click()
            expect(history_search).to_have_value("")
            search_trigger.click()
            expect(history_search).to_be_hidden()
            page.mouse.move(800, 620)
            source = page.get_by_role("button", name=re.compile("^会话视图："))
            menu = page.locator("#conversation-view-menu")
            workspace_grouping = menu.get_by_role("menuitemradio", name="按工作区")
            flat_grouping = menu.get_by_role("menuitemradio", name="单列表")
            time_desc = menu.get_by_role("menuitemradio", name="按时间（倒序）")
            time_asc = menu.get_by_role("menuitemradio", name="按时间（正序）")
            all_sources = menu.get_by_role("menuitemradio", name="全部来源")
            desktop_source = menu.get_by_role("menuitemradio", name="Desktop 来源")
            cli_source = menu.get_by_role("menuitemradio", name="CLI 来源")
            expect(source).to_have_accessible_name("会话视图：全部来源")
            expect(source).to_have_css("opacity", "1")
            source.click()
            expect(source).to_have_attribute("aria-expanded", "true")
            expect(flat_grouping).to_have_attribute("aria-checked", "true")
            expect(time_desc).to_have_attribute("aria-checked", "true")
            expect(time_asc).to_have_attribute("aria-checked", "false")
            expect(all_sources).to_have_attribute("aria-checked", "true")
            trigger_box = source.bounding_box()
            menu_box = menu.bounding_box()
            assert menu_box["y"] >= trigger_box["y"] + trigger_box["height"]
            assert abs(menu_box["x"] - trigger_box["x"]) <= 1
            page.locator(".conversation-room-header h1").click()
            expect(menu).to_be_hidden()

            source.press("ArrowDown")
            expect(workspace_grouping).to_be_focused()
            workspace_grouping.press("ArrowDown")
            expect(flat_grouping).to_be_focused()
            flat_grouping.press("ArrowDown")
            expect(time_desc).to_be_focused()
            time_desc.press("ArrowDown")
            expect(time_asc).to_be_focused()
            time_asc.press("ArrowDown")
            expect(all_sources).to_be_focused()
            all_sources.press("ArrowDown")
            expect(desktop_source).to_be_focused()
            page.locator("[data-input='ac-history-search']").dispatch_event("input")
            expect(menu).to_be_visible()
            expect(desktop_source).to_be_focused()
            desktop_source.press("Tab")
            expect(menu).to_be_hidden()
            expect(refresh).to_be_focused()
            source.press("ArrowDown")
            expect(workspace_grouping).to_be_focused()
            workspace_grouping.press("End")
            expect(cli_source).to_be_focused()
            cli_source.press("Escape")
            expect(menu).to_be_hidden()
            expect(source).to_be_focused()
            expect(recent).to_be_visible()
            source.press("Enter")
            expect(workspace_grouping).to_be_focused()
            workspace_grouping.press("Enter")
            expect(menu).to_be_hidden()
            groups = recent.locator(".conversation-history-group")
            expect(groups).to_have_count(2)
            expect(recent.get_by_role("link")).to_have_count(0)
            cli_workspace = groups.first.get_by_role("button")
            desktop_workspace = groups.nth(1).get_by_role("button")
            expect(cli_workspace).to_have_attribute("aria-expanded", "false")
            expect(desktop_workspace).to_have_attribute("aria-expanded", "false")
            search_trigger.click()
            history_search.fill("fixture cli")
            expect(recent.get_by_role("link")).to_have_text("Fixture CLI")
            history_search.press("ArrowDown")
            expect(recent.get_by_role("link")).to_be_focused()
            recent.get_by_role("link").press("Escape")
            expect(cli_workspace).to_have_attribute("aria-expanded", "false")
            cli_workspace.press("Space")
            expect(cli_workspace).to_be_focused()
            expect(groups.first.get_by_role("link")).to_have_text("Fixture CLI")
            expect(desktop_workspace).to_have_attribute("aria-expanded", "false")
            desktop_workspace.click()
            cli_workspace.click()
            expect(groups.first.get_by_role("link")).to_have_count(0)
            expect(desktop_workspace).to_have_attribute("aria-expanded", "true")
            cli_workspace.click()
            desktop_rows = groups.nth(1).get_by_role("link")
            expect(desktop_rows.first).to_have_text("Current fixture")
            expect(desktop_rows.last).to_have_text("Fixture history")
            source.click()
            time_asc.click()
            expect(groups.first.get_by_role("link").first).to_have_text("Fixture history")
            expect(groups.last.get_by_role("link")).to_have_text("Fixture CLI")
            expect(source).to_be_focused()
            source.click()
            expect(workspace_grouping).to_have_attribute("aria-checked", "true")
            flat_grouping.click()
            expect(groups).to_have_count(0)
            expect(recent.get_by_role("link").first).to_have_text("Fixture history")
            expect(recent.get_by_role("link").last).to_have_text("Fixture CLI")
            source.click()
            time_desc.click()
            expect(recent.get_by_role("link").first).to_have_text("Fixture CLI")
            source.click()
            workspace_grouping.click()
            source.press("ArrowDown")
            workspace_grouping.press("End")
            cli_source.press("Enter")
            expect(menu).to_be_hidden()
            expect(source).to_be_focused()
            expect(recent.get_by_text("Fixture CLI", exact=True)).to_be_visible()
            expect(recent.get_by_text("Fixture history", exact=True)).to_have_count(0)
            expect(groups).to_have_count(1)
            page.mouse.move(800, 620)
            source.blur()
            expect(source).to_have_css("opacity", "1")
            source.click()
            expect(cli_source).to_have_attribute("aria-checked", "true")
            desktop_source.click()
            source.click()
            time_asc.click()

            recent_toggle.click()
            page.get_by_role("button", name="折叠会话栏").click()
            expect(recent).to_be_hidden()
            expect(page.locator(".workspace-rail")).to_be_visible()
            page.reload()
            expect(page.get_by_role("button", name="展开会话栏")).to_be_visible()
            page.get_by_role("button", name="展开会话栏").click()
            expect(search_trigger).to_be_focused()
            expect(source).to_have_accessible_name("会话视图：Desktop 来源")
            expect(recent_toggle).to_have_attribute("aria-expanded", "false")
            expect(recent).to_be_hidden()
            recent_toggle.click()
            expect(groups).to_have_count(1)
            expect(groups.first.get_by_role("button")).to_have_attribute("aria-expanded", "true")
            source.click()
            expect(workspace_grouping).to_have_attribute("aria-checked", "true")
            expect(time_asc).to_have_attribute("aria-checked", "true")
            expect(desktop_source).to_have_attribute("aria-checked", "true")
            page.locator(".conversation-room-header h1").click()
            expect(page.locator(".conversation-add-file")).to_be_enabled()
            original_id = page.evaluate("JSON.parse(localStorage.getItem('siada:acp-client')).activeId")
            search_trigger.click()
            history_search.fill("Fixture history")
            recent.get_by_text("Fixture history", exact=True).click()
            expect(history_search).to_be_hidden()
            expect(page.locator("#conversation-feed").get_by_text("Restored fixture answer")).to_be_visible()
            reply = page.locator('[data-author="assistant"] .conversation-message-main').filter(
                has_text="Restored fixture answer",
            )
            for color_scheme in ("light", "dark"):
                page.emulate_media(color_scheme=color_scheme)
                expect(reply).to_have_css("background-color", "rgba(0, 0, 0, 0)")
                expect(reply).to_have_css("border-top-width", "0px")
            page.emulate_media(color_scheme="null")
            page.get_by_role("button", name="返回上一处").click()
            expect(page).to_have_url(re.compile(rf"/#talk/{re.escape(original_id)}$"))
            page.get_by_role("button", name="前往下一处").click()
            expect(page.locator("#conversation-feed").get_by_text("Restored fixture answer")).to_be_visible()
            source.click()
            cli_source.click()
            page.get_by_role("button", name="折叠会话栏").click()
            page.get_by_role("button", name="新对话").click()
            expect(page.locator("#conversation-feed").get_by_text("有什么想聊的？")).to_be_visible()
            expect(page.get_by_role("button", name="返回上一处")).to_be_enabled()
            page.get_by_role("button", name="展开会话栏").click()
            expect(source).to_have_accessible_name("会话视图：CLI 来源")
            expect(recent.get_by_text("Fixture CLI", exact=True)).to_be_visible()
            expect(recent.get_by_text("Fixture history", exact=True)).to_have_count(0)
            for width in (822, 720, 375):
                page.set_viewport_size({"width": width, "height": 650})
                if width < 821:
                    page.get_by_role("button", name="展开会话栏").click()
                box = sidebar.bounding_box()
                assert 0 <= box["x"] < box["x"] + box["width"] <= width
                assert 0 <= box["y"] < box["y"] + box["height"] <= 650
                expect(refresh).to_be_visible()
                if width == 375:
                    source.click()
                    menu_box = menu.bounding_box()
                    assert 0 <= menu_box["x"] < menu_box["x"] + menu_box["width"] <= width
                    assert 0 <= menu_box["y"] < menu_box["y"] + menu_box["height"] <= 650
                    source.press("Escape")
                if width < 821:
                    page.get_by_role("button", name="折叠会话栏").click()
                if width == 375:
                    field.fill("/")
                    expect(commands).to_be_visible()
                    box = commands.bounding_box()
                    assert 0 <= box["x"] < box["x"] + box["width"] <= width
                    assert 0 <= box["y"] < box["y"] + box["height"] <= 650
                    field.press("Shift+Tab")
                    expect(commands).to_be_hidden()
                    expect(field).to_have_value("/")
                    field.fill("")
            page.set_viewport_size({"width": 822, "height": 650})

            model = page.locator('[data-action="ac-models"]')
            model_list = page.get_by_role("group", name="模型列表")
            search = page.get_by_role("searchbox", name="搜索模型")
            editor = page.locator("#talk-input")
            attach = page.get_by_role("button", name="添加附件")
            send = page.get_by_role("button", name="发送消息")
            mic = page.get_by_role("button", name="开始录音")
            composer = page.locator(".conversation-composer")
            expect(composer).to_have_css("border-radius", "28px")
            expect(mic).to_be_visible()
            expect(send).to_be_hidden()
            editor.fill("短草稿")
            expect(send).to_have_text("")
            expect(send).to_have_css("width", "40px")
            expect(editor).to_have_attribute("rows", "1")
            for width in (822, 375):
                page.set_viewport_size({"width": width, "height": 650})
                model.click()
                expect(model_list).to_be_visible()
                attach_box = attach.bounding_box()
                editor_box = editor.bounding_box()
                model_box = model.bounding_box()
                mic_box = mic.bounding_box()
                send_box = send.bounding_box()
                list_box = model_list.bounding_box()
                assert attach_box["x"] + attach_box["width"] <= editor_box["x"]
                assert editor_box["x"] + editor_box["width"] <= model_box["x"]
                assert abs(editor_box["y"] - send_box["y"]) <= 1, (width, editor_box, send_box)
                assert model_box["x"] + model_box["width"] <= mic_box["x"]
                assert mic_box["x"] + mic_box["width"] <= send_box["x"]
                assert abs(model_box["y"] - send_box["y"]) <= 1
                assert list_box["y"] >= 0
                assert list_box["y"] + list_box["height"] <= model_box["y"]
                assert 0 <= list_box["x"] < list_box["x"] + list_box["width"] <= width
                page.locator(".conversation-room-header h1").click()
                expect(model_list).to_be_hidden()
                expect(model).to_have_attribute("aria-expanded", "false")

            editor.fill("第一行")
            editor.press("Shift+Enter")
            editor.press_sequentially("second line")
            expect(editor).to_have_value("第一行\nsecond line")
            expanded_editor = editor.bounding_box()
            assert expanded_editor["height"] > editor_box["height"]
            assert expanded_editor["width"] > editor_box["width"]
            assert expanded_editor["y"] + expanded_editor["height"] < send.bounding_box()["y"]
            assert abs(send.bounding_box()["y"] - send_box["y"]) <= 1
            editor.fill("短草稿")
            expect(composer.locator("[data-stacked]")).to_have_count(0)
            editor.fill("wrap " * 30)
            expect(composer.locator("[data-stacked]")).to_be_visible()

            editor.fill("未发送的草稿")
            model.click()
            search.fill("no-such-model")
            search.press("Enter")
            expect(model_list.get_by_text("没有匹配的模型")).to_be_visible()
            expect(editor).to_have_value("未发送的草稿")
            search.press("Escape")
            expect(model_list).to_be_hidden()
            expect(model).to_be_focused()
            model.click()
            expect(model_list.get_by_role("button", name="Fixture Standard", pressed=True)).to_be_visible()
            search.fill("fixture-fast")
            search.press("Enter")
            expect(model).to_have_text("Fixture Fast")
            expect(model_list).to_be_hidden()
            expect(editor).to_have_value("未发送的草稿")
            page.set_viewport_size({"width": 822, "height": 650})
            previous_url = page.url
            new_session.click()
            expect(page).not_to_have_url(previous_url)
            expect(recent.locator('[aria-current="page"]')).to_have_count(0)
            source.click()
            all_sources.click()
            expect(recent.locator('[aria-current="page"]')).to_have_text("新会话")

            editor.fill("Fixture silence")
            editor.press("Enter")
            stop = page.get_by_role("button", name="停止生成")
            queue_send = page.get_by_role("button", name="排队发送")
            expect(stop).to_be_enabled()
            feed = page.get_by_role("log", name="对话消息")
            waiting = feed.locator(".conversation-waiting")
            expect(feed.locator(":scope > .conversation-waiting:last-child")).to_be_visible()
            expect(waiting.locator(".sr-only")).to_have_text("Siada 正在处理")
            expect(waiting.locator(".sr-only")).to_have_css("position", "absolute")
            expect(page.get_by_text("正在等待 Siada 回复…", exact=True)).to_have_count(0)
            dots = waiting.locator(".conversation-waiting-dots > span")
            expect(dots).to_have_count(3)
            assert dots.evaluate_all("dots => dots.every(dot => dot.getAnimations().length === 1)")
            page.emulate_media(reduced_motion="reduce")
            expect(waiting).to_be_visible()
            assert dots.evaluate_all("dots => dots.every(dot => dot.getAnimations().length === 0)")
            page.emulate_media(reduced_motion="no-preference")
            expect(page.get_by_text("正在执行…", exact=True)).to_have_count(0)
            expect(queue_send).to_be_hidden()
            stop_box = stop.bounding_box()
            editor.fill("Queued from desktop")
            expect(queue_send).to_be_enabled()
            expect(stop).to_be_hidden()
            assert queue_send.bounding_box() == stop_box
            editor.fill(" ")
            expect(stop).to_be_visible()
            expect(queue_send).to_be_hidden()
            editor.fill("Queued from desktop")
            queue_send.click()
            expect(editor).to_have_value("")
            expect(stop).to_be_visible()
            expect(queue_send).to_be_hidden()
            expect(page.get_by_role("region", name="排队消息")).to_contain_text("Queued from desktop")
            stop.click()
            expect(page.locator('[data-author="assistant"]').filter(has_text="Queued from desktop")).to_be_visible()
            expect(stop).to_be_hidden()
            expect(waiting).to_have_count(0)
            expect(page.locator(".conversation-turn-status")).to_have_count(0)

            status_trigger = page.get_by_role(
                "button", name=re.compile(r"^查看会话用量详情，上下文已达自动压缩阈值的 6%"),
            )
            status_details = page.locator("#conversation-status-details")
            expect(status_trigger.locator(":scope > span")).to_have_text(
                ["Ctx 6%", "42 tok/s", "Bal 83.25%", "Hit 76%"],
            )
            expect(status_details).to_be_hidden()
            for width in (822, 375):
                page.set_viewport_size({"width": width, "height": 560})
                status_trigger.focus()
                page.keyboard.press("Enter")
                expect(status_details).to_be_focused()
                expect(status_details).to_contain_text("8.2K / 128K tok")
                expect(status_details.get_by_role("heading")).to_contain_text("Ctx · 上下文占用")
                expect(status_details.locator("dt")).to_have_text([
                    "tok/s · 输出速度", "Bal · 账户剩余额度", "Hit · 缓存命中率", "首 Token 延迟（P90）",
                ])
                expect(status_details).to_contain_text("90% 的已记录模型请求")
                panel_box, trigger_box = status_details.bounding_box(), status_trigger.bounding_box()
                assert 0 <= panel_box["x"] < panel_box["x"] + panel_box["width"] <= width
                assert 0 <= panel_box["y"] < panel_box["y"] + panel_box["height"] < trigger_box["y"]
                page.keyboard.press("Escape")
                expect(status_details).to_be_hidden()
                expect(status_trigger).to_be_focused()
            status_trigger.click()
            expect(status_details).to_be_visible()
            page.locator(".conversation-room-header h1").click()
            expect(status_details).to_be_hidden()
            page.set_viewport_size({"width": 822, "height": 650})

            editor.fill("Fixture wait")
            editor.press("Enter")
            expect(waiting).to_have_text("Siada 正在处理")
            expect(feed.locator(".conversation-progress + .conversation-waiting")).to_be_visible()
            expect(waiting.get_by_text("正在等待 Siada 回复…")).to_have_count(0)
            stop.click()
            expect(waiting).to_have_count(0)
            expect(page.get_by_text("已取消", exact=True)).to_be_visible()
    finally:
        web.stop()


def test_desktop_new_conversation_stays_at_top_with_live_status(tmp_path, monkeypatch):
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if not chrome.is_file():
        pytest.skip("Chrome is required")
    project = tmp_path / "chosen-project"
    project.mkdir()
    host = BrowserAcpHost(
        command=(sys.executable, str(ROOT / "siada_app/acp-fixture.py")),
        workspace=tmp_path,
    )
    monkeypatch.setattr("siada_ui.acp_host.BrowserAcpHost", lambda: host)
    data = tmp_path / "data"
    web = ProactiveWebRuntime(ClientConfig(True, 0), data, services=ProactiveWebServices(data))
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=str(chrome), headless=True)
            page = browser.new_page(viewport={"width": 900, "height": 550})
            page.add_init_script("""((project) => { window.siadaDesktop = {
              conversationOptions: async () => ({ clientName: 'siada-desktop' }),
              chooseWorkspace: async () => project,
            }; })(""" + json.dumps(str(project)) + ");")
            page.goto(status["url"] + "/#talk")
            recent = page.get_by_role("navigation", name="最近会话")
            newest = recent.get_by_role("link").first
            expect(newest).to_have_text("新会话")
            old_href = newest.get_attribute("href")
            assert recent.evaluate("list => { list.scrollTop = list.scrollHeight; return list.scrollTop; }") > 0
            page.get_by_role("button", name="新会话", exact=True).click()
            expect(newest).not_to_have_attribute("href", old_href)
            expect(newest).to_have_attribute("aria-current", "page")
            assert recent.evaluate("list => list.scrollTop") == 0

            editor = page.locator("#talk-input")
            row_status = newest.locator(".conversation-history-status")
            workspace_picker = page.locator(".conversation-workspace-trigger")
            workspace_status = page.locator(".conversation-status-workspace")
            expect(workspace_picker).to_be_enabled()
            expect(workspace_picker).to_have_attribute("title", str(tmp_path))
            expect(workspace_status).to_have_count(0)
            workspace_picker.click()
            page.get_by_role("button", name="添加工作区").click()
            expect(workspace_picker).to_have_attribute("title", str(project))
            expect(workspace_status).to_have_count(0)
            editor.fill("Fixture silence")
            expect(workspace_picker).to_be_visible()
            expect(workspace_status).to_have_count(0)
            editor.press("Enter")
            expect(newest).to_have_attribute("aria-current", "page")
            expect(row_status).to_have_text("运行中")
            expect(workspace_picker).to_have_count(0)
            expect(workspace_status).to_be_visible()
            expect(workspace_status).to_have_attribute("title", str(project))
            page.get_by_role("button", name="停止生成").click()
            expect(row_status).to_have_count(0)

            editor.fill("Fixture consent")
            editor.press("Enter")
            expect(row_status).to_have_text("待授权")
            page.get_by_role("button", name="允许本次").click()
            expect(row_status).to_have_count(0)

            editor.fill("Fixture error")
            editor.press("Enter")
            expect(row_status).to_have_text("执行失败")
            page.reload()
            expect(newest).to_have_attribute("aria-current", "page")
            expect(row_status).to_have_text("执行失败")
    finally:
        web.stop()


def test_desktop_recent_list_tracks_cli_turns_without_manual_refresh(tmp_path, monkeypatch):
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if not chrome.is_file():
        pytest.skip("Chrome is required")
    workspace = str(tmp_path)
    session_dir = DirectoryUtils.get_global_sessions_dir(workspace)
    cli = FileSession("cli-session", session_dir, project_root=workspace)
    newer = FileSession("newer-history", session_dir, project_root=workspace)
    asyncio.run(cli.add_items([{"role": "user", "content": "CLI 在终端运行"}]))
    asyncio.run(newer.add_items([{"role": "user", "content": "原来更新的会话"}]))
    host = BrowserAcpHost(
        command=(sys.executable, str(ROOT / "siada_app/acp-fixture.py")), workspace=tmp_path,
    )
    monkeypatch.setattr("siada_ui.acp_host.BrowserAcpHost", lambda: host)
    data = tmp_path / "data"
    web = ProactiveWebRuntime(ClientConfig(True, 0), data, services=ProactiveWebServices(data))
    web.start()
    try:
        status = web.wait_for_listener()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=str(chrome), headless=True)
            page = browser.new_page(viewport={"width": 900, "height": 550})
            page.add_init_script("""window.siadaDesktop = {
              conversationOptions: async () => ({ clientName: 'siada-desktop' }),
            };""")
            page.goto(status["url"] + "/#talk")
            recent = page.get_by_role("navigation", name="最近会话")
            cli_row = recent.locator('a[href="#talk/cli-session"]')
            other_row = recent.locator('a[href="#talk/newer-history"]')
            cli_status = cli_row.locator(".conversation-history-status")
            expect(cli_row).to_have_text("CLI 在终端运行")
            assert cli_row.evaluate("(row, other) => Boolean(row.compareDocumentPosition(other) & 2)",
                                    other_row.element_handle())

            with SessionOwnershipManager.track_cli_turn(cli.session_folder, "cli-turn") as turn:
                expect(cli_status).to_have_text("运行中", timeout=10000)
                assert cli_row.evaluate("(row, other) => Boolean(row.compareDocumentPosition(other) & 4)",
                                        other_row.element_handle())
                turn["status"] = "failed"
            expect(cli_status).to_have_text("执行失败", timeout=10000)

            with SessionOwnershipManager.track_cli_turn(cli.session_folder, "retry"):
                expect(cli_status).to_have_text("运行中", timeout=10000)
            expect(cli_status).to_have_text("已完成", timeout=10000)

            brand_new = FileSession("new-cli-session", session_dir, project_root=workspace)
            new_row = recent.locator('a[href="#talk/new-cli-session"]')
            with SessionOwnershipManager.track_cli_turn(brand_new.session_folder, "first-turn"):
                expect(new_row).to_contain_text("运行中", timeout=10000)
                brand_new.add_items_sync([{"role": "user", "content": "CLI 首条消息"}])
            expect(new_row.locator("strong")).to_have_text("CLI 首条消息", timeout=10000)
            expect(new_row.locator(".conversation-history-status")).to_have_text("已完成", timeout=10000)
            browser.close()
    finally:
        web.stop()


def test_product_conversation_execution_refresh_permission_cancel_and_history(tmp_path, monkeypatch):
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if not chrome.is_file():
        pytest.skip("Chrome is required")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    monkeypatch.setenv("SIADA_TEST_JOURNAL_CONTEXT", "1")
    host = BrowserAcpHost(
        command=(sys.executable, str(ROOT / "tests/ui/fixtures/acp_agent.py")),
        workspace=workspace,
    )
    monkeypatch.setattr("siada_ui.acp_host.BrowserAcpHost", lambda: host)
    services = ProactiveWebServices(tmp_path / "data")
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path / "data", services=services)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=str(chrome), headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            def seed_todo():
                store = services.runtime.storage
                goal = store.create("goals", {"title": "Build a useful tool"})
                todo = store.create("goal_progress", {
                    "parent_id": goal["id"], "progress_type": "todo",
                    "title": "Implement search", "content": "Search saved text and show results.",
                }, expected_versions={("goals", goal["id"]): goal["row_version"]})
                return goal["id"], todo["id"]
            goal_id, todo_id = asyncio.run_coroutine_threadsafe(
                services.runtime.call(seed_todo), web._loop,
            ).result(5)
            send = page.locator('[data-form="ac-prompt"] button[type="submit"]')
            attach = page.get_by_role("button", name="添加附件")
            for count, route in enumerate(("#goals", f"#goals/{goal_id}"), 1):
                page.goto(status["url"] + "/" + route)
                if route == "#goals":
                    todo_title = page.locator(".fg-todo-title")
                    todo_title.hover()
                    expect(todo_title.locator("span").first).to_have_css("cursor", "pointer")
                    expect(todo_title.get_by_role("tooltip")).to_have_text(
                        "Search saved text and show results.",
                    )
                page.locator('[data-action="fg-implement-todo"]').click()
                expect(page).to_have_url(re.compile(r"/#talk/"))
                expect(page.locator("#conversation-feed").get_by_text(
                    "实现“Implement search”待办事项", exact=True,
                )).to_be_visible()
                expect(attach).to_be_enabled(timeout=15000)
                connection = next(iter(host.connections.values()))
                prompts = [frame["message"] for frame in connection.frames
                           if frame["direction"] == "client"
                           and frame["message"].get("method") == "session/prompt"]
                assert len(prompts) == count
                blocks = prompts[-1]["params"]["prompt"]
                assert len(blocks) == 2
                assert "siada-journal skill" in blocks[0]["text"]
                assert blocks[1]["text"] == (
                    "实现“Implement search”待办事项\n\n待办说明：\n"
                    "Search saved text and show results."
                )
                assert "<siada-journal-context>" not in page.locator("body").inner_text()
                assert services.runtime.storage.get("goal_progress", todo_id)["status"] == "todo"
            expect(send).to_be_enabled(timeout=15000)
            assert len(host.connections) == 1
            connection = next(iter(host.connections.values()))
            pid = connection.process.pid

            def prompt(value):
                page.locator("#talk-input").fill(value)
                page.locator("#talk-input").dispatch_event("input")
                send.click()

            prompt("tool")
            expect(page.locator(".conversation-progress summary").first).to_be_visible()
            page.locator(".conversation-progress summary").first.click()
            expect(page.locator('[data-tool-id="write"] summary')).to_have_text("Synthetic file write")
            expect(send).to_be_enabled()
            assert (workspace / "proof.txt").read_text() == "Synthetic tool output"
            page.locator("#talk-input").fill("未发送草稿")
            page.locator("#talk-input").dispatch_event("input")
            page.reload()
            expect(send).to_be_enabled(timeout=15000)
            expect(page.locator("#talk-input")).to_have_value("未发送草稿")
            assert next(iter(host.connections.values())).process.pid == pid
            assert page.locator('[data-tool-id="write"]').count() == 1
            assert "<siada-journal-context>" not in page.locator("body").inner_text()
            prompts = [frame["message"] for frame in connection.frames
                       if frame["direction"] == "client"
                       and frame["message"].get("method") == "session/prompt"]
            assert prompts[-1]["params"]["prompt"] == [{"type": "text", "text": "tool"}]

            tool = page.locator('[data-tool-id="write"]')
            tool.locator("summary").click()
            expect(tool).to_have_attribute("open", "")
            prompt("wait")
            expect(page.locator('[data-action="ac-cancel"]')).to_be_visible()
            expect(tool).to_have_attribute("open", "")
            thought = page.locator(".conversation-message details").filter(has_text="Synthetic reasoning")
            thought.locator("xpath=ancestor::details[contains(@class, 'conversation-progress')]/summary").click()
            thought.locator("summary").click()
            expect(thought).to_have_attribute("open", "")
            page.locator("#talk-input").fill("保留已有结果并补充说明")
            page.locator("#talk-input").press("Control+Enter")
            expect(page.get_by_text("追加指令已接纳", exact=True)).to_be_visible()
            expect(page.get_by_text(re.compile("已应用追加指令：保留已有结果并补充说明"))).to_be_visible()
            expect(page.locator('[data-action="ac-cancel"]')).to_be_visible()
            expect(tool).to_have_attribute("open", "")
            expect(thought).to_have_attribute("open", "")
            page.reload()
            expect(page.locator('[data-action="ac-cancel"]')).to_be_enabled(timeout=15000)
            assert next(iter(host.connections.values())).process.pid == pid
            expect(tool).to_have_attribute("open", "")
            expect(thought).to_have_attribute("open", "")
            assert page.get_by_text("追加指令已接纳", exact=True).count() == 1
            assert sum(f["direction"] == "client" and f["message"].get("method") == "_session/steer"
                       for f in connection.frames) == 1
            page.locator('[data-action="ac-cancel"]').click()
            expect(page.get_by_text("已取消", exact=True)).to_be_visible()
            expect(send).to_be_enabled()

            prompt("permission")
            expect(page.get_by_role("button", name="允许", exact=True)).to_be_visible()
            page.reload()
            expect(page.get_by_role("button", name="允许", exact=True)).to_be_visible(timeout=15000)
            page.get_by_role("button", name="允许", exact=True).click()
            expect(send).to_be_enabled()
            expect(page.get_by_text("完成：permission", exact=True)).to_be_visible()

            prompt("permission")
            expect(page.get_by_role("button", name="允许", exact=True)).to_be_visible()
            page.locator('[data-action="ac-cancel"]').click()
            expect(page.locator('[data-action="ac-cancel"]')).to_have_count(0)
            expect(page.get_by_role("button", name="允许", exact=True)).to_have_count(0)
            page.reload()
            expect(send).to_be_enabled(timeout=15000)
            expect(page.get_by_role("button", name="允许", exact=True)).to_have_count(0)

            prompt("artifacts")
            local_plan = page.get_by_role("link", name="本地方案", exact=True)
            expect(local_plan).to_be_visible()
            expect(send).to_be_enabled()
            conversation_url = page.url
            local_plan.click()
            preview = page.get_by_role("dialog", name="plan.md")
            expect(preview.frame_locator("iframe").locator("body")).to_contain_text("# Synthetic plan")
            assert len(browser.contexts[0].pages) == 1
            expect(page).to_have_url(conversation_url)
            page.keyboard.press("Escape")
            expect(preview).to_have_count(0)
            expect(local_plan).to_be_focused()

            page.get_by_role("link", name="交互页", exact=True).press("Enter")
            preview = page.get_by_role("dialog", name="interactive page.html")
            frame = preview.frame_locator("iframe")
            expect(frame.get_by_role("heading", name="Interactive preview")).to_be_visible()
            expect(frame.get_by_text("Isolated script ran")).to_be_visible()
            with page.expect_download() as artifact_download:
                preview.get_by_role("link", name="下载", exact=True).click()
            assert artifact_download.value.suggested_filename == "interactive page.html"
            preview.get_by_role("button", name="关闭文件预览").click()
            expect(preview).to_have_count(0)

            page.get_by_role("link", name="缺失文件", exact=True).click()
            preview = page.get_by_role("dialog", name="missing.html")
            expect(preview.frame_locator("iframe").locator("body")).to_contain_text("文件不存在")
            preview.get_by_role("button", name="关闭文件预览").click()
            assert page.get_by_role("link", name="外部产物", exact=True).get_attribute("href") == "https://example.invalid/result"
            with page.expect_download() as download_info:
                page.get_by_role("link", name="下载 embedded.md", exact=True).click()
            assert download_info.value.suggested_filename == "embedded.md"

            page.evaluate("""() => {
                window.fileActions = [];
                window.siadaDesktop = {
                    fileAction: async (reference, action) => {
                        window.fileActions.push([new URL(reference, location.href).searchParams.get("path"), action]);
                    },
                };
            }""")
            prompt("artifacts")
            card = page.locator(".conversation-file-card").filter(
                has=page.get_by_role("button", name="interactive page.html", exact=True)
            ).last
            card.get_by_role("button", name="interactive page.html", exact=True).click()
            preview = page.get_by_role("dialog", name="interactive page.html")
            expect(preview.frame_locator("iframe").get_by_text("Isolated script ran")).to_be_visible()
            preview.get_by_role("button", name="关闭文件预览").click()
            page.get_by_role("link", name="交互页", exact=True).last.click()
            card.get_by_role("button", name="用默认应用打开 interactive page.html").click()
            card.get_by_role("button", name="interactive page.html 的更多打开方式").press("Enter")
            card.get_by_role("button", name="interactive page.html", exact=True).click(button="right")
            assert page.evaluate("window.fileActions") == [
                ["interactive page.html", "open"], ["interactive page.html", "open"],
                ["interactive page.html", "menu"], ["interactive page.html", "menu"],
            ]
            page.evaluate("delete window.siadaDesktop")

            first = "#" + page.url.split("#", 1)[1]
            new_session = page.get_by_role("button", name="新会话", exact=True)
            history = page.locator(".conversation-history")
            expect(history).to_be_visible()
            expect(history.get_by_role("heading", name="最近")).to_be_visible()
            expect(page.get_by_text("对话设置", exact=True)).to_have_count(0)
            expect(page.get_by_role("button", name="开始录音")).to_be_disabled()
            page.get_by_role("button", name=re.compile("^会话视图：")).click()
            page.get_by_role("menuitemradio", name="按工作区").click()
            expect(history.get_by_role("heading", name=workspace.name)).to_be_visible()
            workspace_toggle = history.get_by_role("button", name=workspace.name, exact=True)
            expect(workspace_toggle).to_have_attribute("aria-expanded", "false")
            workspace_toggle.click()
            expect(page.get_by_role("button", name="折叠会话栏")).to_be_visible()
            page.get_by_role("button", name="折叠会话栏").click()
            expect(history).to_be_hidden()
            page.get_by_role("button", name="展开会话栏").click()
            expect(history).to_be_visible()
            page.set_viewport_size({"width": 600, "height": 800})
            expect(history).to_be_hidden()
            page.get_by_role("button", name="展开会话栏").click()
            expect(history).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
            page.set_viewport_size({"width": 1440, "height": 1000})
            grip = page.get_by_role("button", name="调整历史对话宽度")
            history_width = history.bounding_box()["width"]
            grip.press("ArrowRight")
            assert history.bounding_box()["width"] > history_width
            new_session.click()
            expect(page).to_have_url(re.compile(r"/#talk/"))
            expect(send).to_be_enabled()
            expect(page.locator(".conversation-message")).to_have_count(0)
            page.locator("#talk-input").fill("第二会话草稿")
            page.locator("#talk-input").dispatch_event("input")
            second = page.url.split("#", 1)[1]
            page.locator(f'.conversation-history a[href="{first}"]').click()
            expect(page.locator(".conversation-progress summary").first).to_be_visible()
            expect(page.locator('[data-tool-id="write"]')).to_have_count(1)
            page.get_by_role("button", name="返回上一处").click()
            expect(page).to_have_url(re.compile(re.escape(f"#{second}") + "$"))
            expect(page.locator("#talk-input")).to_have_value("第二会话草稿")

            prompt('<img src=x onerror="alert(1)">')
            expect(send).to_be_enabled()
            expect(page.locator(".conversation-message img")).to_have_count(0)
            prompt("fail")
            expect(page.locator('[role="alert"]')).to_contain_text("Synthetic task failure")
            expect(send).to_be_enabled()
            prompt("crash")
            expect(page.locator('[data-action="ac-connect"]')).to_be_visible()
            page.locator('[data-action="ac-connect"]').click()
            expect(send).to_be_enabled(timeout=15000)
            expect(page.get_by_text(re.compile("执行进程已重启"))).to_be_visible()
            restored = next(iter(host.connections.values()))
            assert restored.process.pid != pid
            assert not any(f["direction"] == "client" and f["message"].get("method") == "session/prompt"
                           for f in restored.frames)
            expect(page.locator(".conversation-message").last).to_contain_text('<img src=x')
            assert "<siada-journal-context>" not in page.locator("body").inner_text()

            # An empty session has no durable history after its ACP process
            # exits. Reopening its URL must not trigger a reconnect/load loop.
            expect(history).to_be_visible()
            previous_url = page.url
            new_session.click()
            expect(page).not_to_have_url(previous_url)
            expect(send).to_be_enabled()
            empty_url = page.url
            empty_id = empty_url.rsplit("/", 1)[-1]
            page.locator("#talk-input").fill("重启前未发送的草稿")
            page.locator("#talk-input").dispatch_event("input")
            expect(history).to_be_visible()
            web._loop.call_soon_threadsafe(restored.process.kill)
            expect(page.locator('[data-action="ac-connect"]')).to_be_visible()
            page.locator('[data-action="ac-connect"]').click()
            expect(send).to_be_enabled(timeout=15000)
            expect(page).not_to_have_url(empty_url)
            expect(page.get_by_text(re.compile("已不在可恢复的历史中|无法恢复会话|Session not found"))).to_have_count(0)
            assert empty_id not in page.locator("body").inner_text()
            recovered = next(iter(host.connections.values()))
            assert not any(
                f["direction"] == "client"
                and f["message"].get("method") == "session/load"
                and f["message"]["params"]["sessionId"] == empty_id
                for f in recovered.frames
            )
            drafts = page.evaluate("JSON.parse(localStorage.getItem('siada:acp-drafts'))")
            assert drafts[empty_id] == "重启前未发送的草稿"
            assert not errors, errors
            browser.close()
    finally:
        web.stop()
    assert connection.process.returncode is not None