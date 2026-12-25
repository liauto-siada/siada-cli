"""Formal topic and observation journeys through shipped pages and real HTTP."""

import asyncio
import json
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from websockets.sync.client import connect

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig
from tests.services.proactive.test_production import mark_finalized


def test_browser_topics_observation_calibration_and_source_links(tmp_path, monkeypatch):
    from siada.services.proactive import interactive_pages

    monkeypatch.setattr(interactive_pages, "decide_interactive_page",
                        AsyncMock(return_value={"should_update": False, "reason": "Text is enough."}))
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if not chrome.is_file():
        pytest.skip("Chrome is required")
    service = ProactiveWebServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=service)
    process = None
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status

        async def seed():
            store = service.runtime.storage
            entries = [await service.runtime.call(store.create, "entries", {"content": text})
                       for text in ("昨天逐段复述阅读内容。", "今天尝试用问题连接阅读内容。")]
            def mark_ready():
                for entry in entries:
                    mark_finalized(store, entry)
            await service.runtime.call(mark_ready)
            async def agent(task, snapshot, read):
                if task["strategy"] != "TopicStrategy":
                    return {}
                # Subsequent user choices are tested without reclassification.
                if snapshot["topics"]:
                    return {}
                from tests.services.proactive.production_helpers import save_topic
                return await save_topic(read, entries, "阅读", "# 阅读\n\n两次真实尝试。")
            service.production.agent = agent
            await service.production.trigger("record_persisted", {"type": "user_note", "content": [
                {key: entries[0][key] for key in ("id", "record_type", "content", "tags")}]})
            async with asyncio.timeout(4):
                while not service.topics.listing()["items"] or any(
                    r["status"] in {"queued", "running"} for r in service.production._runs.values()):
                    await asyncio.sleep(0.01)
            return entries, service.topics.listing()["items"][0]["id"]

        entries, topic_id = asyncio.run_coroutine_threadsafe(seed(), web._loop).result(6)
        profile = tmp_path / "browser"
        process = subprocess.Popen([
            str(chrome), "--headless=new", "--no-first-run", "--no-default-browser-check",
            "--disable-background-networking", f"--user-data-dir={profile}",
            "--remote-debugging-port=0", "about:blank",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 10
        while not (profile / "DevToolsActivePort").exists():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        port = (profile / "DevToolsActivePort").read_text().splitlines()[0]
        tab = next(t for t in httpx.get(f"http://127.0.0.1:{port}/json/list").json() if t["type"] == "page")
        with connect(tab["webSocketDebuggerUrl"]) as socket:
            sequence = 0
            def command(method, params=None):
                nonlocal sequence
                sequence += 1
                socket.send(json.dumps({"id": sequence, "method": method, "params": params or {}}))
                while True:
                    response = json.loads(socket.recv(timeout=10))
                    if response.get("id") == sequence:
                        assert "error" not in response, response
                        return response.get("result", {})
            def evaluate(expression):
                result = command("Runtime.evaluate", {
                    "expression": expression, "returnByValue": True, "awaitPromise": True,
                })
                assert "exceptionDetails" not in result, result
                return result["result"].get("value")
            def wait(expression):
                deadline = time.monotonic() + 6
                while not evaluate(expression):
                    assert time.monotonic() < deadline, evaluate("document.body.innerText")
                    time.sleep(0.02)
            def navigate(hash_value, selector):
                evaluate(f"location.hash={json.dumps(hash_value)}")
                wait(f"!!document.querySelector({json.dumps(selector)})")
            def fill(selector, value):
                evaluate(f"document.querySelector({json.dumps(selector)}).value={json.dumps(value)}")
            def submit(kind):
                evaluate(f"document.querySelector('[data-form=\"fp-{kind}\"]').requestSubmit()")

            command("Page.enable")
            command("Page.navigate", {"url": status["url"] + "/#home"})
            wait("!!document.querySelector('.workspace-mobile-nav')")
            assert evaluate("!document.querySelector('.discoveries-section, a[href^=\"#insights/\"]')")
            navigate("journal", f'.topic-rail-link[href="#topics/{topic_id}"]')
            assert evaluate("document.querySelector('.topic-rail-link').innerText") == "阅读"
            assert evaluate("!document.querySelector('.topics-card button')")
            assert evaluate("!document.querySelector('.topics-card').innerText.includes('查看主题')")
            assert evaluate("getComputedStyle(document.querySelector('.topic-rail-link')).borderWidth") == "0px"
            evaluate("document.querySelector('.topic-rail-link').click()")
            wait("!!document.querySelector('.topic-reading-content')")
            assert evaluate("document.title") == "Siada · 主题"
            assert evaluate("!!document.querySelector('.main-nav a[href=\"#topics/tags\"][aria-current=page]')")
            assert evaluate("!document.querySelector('[data-form=fp-rename], [data-form=fp-merge]')")
            assert evaluate("document.querySelector('.topic-reading-content').innerText.includes('两次真实尝试')")
            assert evaluate("document.querySelector('.topic-reading-content > h2').textContent") == "主题正文"
            history = "document.querySelector('details.topic-history')"
            assert evaluate(f"!{history}.open")
            evaluate(f"{history}.querySelector('summary').click()")
            assert evaluate(f"{history}.innerText.includes('较早的一次') && {history}.innerText.includes('全部记录')")
            assert evaluate(f"!!document.querySelector('a[href=\"#journal/{entries[0]['id']}\"]')")
            navigate(f"journal/{entries[0]['id']}", ".journal-record-detail")
            assert evaluate(f"!!document.querySelector('.journal-application-links a[href=\"#topics/{topic_id}\"]')")
            assert not evaluate("!!document.querySelector('a[href^=\"#topics/link/\"]')")
            navigate(f"topics/{topic_id}", ".topic-reading-content")
            production_runs_before = tuple(service.production._runs)
            manual_agent = AsyncMock(side_effect=AssertionError("Manual topic saves must not call the model"))
            service.production.agent = manual_agent
            assert evaluate("!document.querySelector('.page-heading').innerText.includes('管理主题')")
            evaluate("document.querySelector('[data-action=fp-edit]').click()")
            wait("!!document.querySelector('.topic-content-editor .CodeMirror')")
            assert evaluate("location.hash") == f"#topics/{topic_id}"
            assert evaluate("document.querySelector('.CodeMirror-scroll').clientHeight >= 460")
            assert evaluate(f"!{history}.open && !{history}.closest('form')")
            fill('[data-form=fp-save-content] [name=name]', "未保存的标题")
            evaluate("document.querySelector('.CodeMirror').CodeMirror.setValue('未保存的正文')")
            evaluate("document.querySelector('[data-action=fp-cancel-edit]').click()")
            assert evaluate("location.hash") == f"#topics/{topic_id}"
            assert evaluate("document.querySelector('h1').innerText") == "阅读"
            assert evaluate("document.querySelector('.topic-reading-content').innerText.includes('两次真实尝试')")
            assert evaluate("!document.querySelector('.topic-inline-editor')")
            assert evaluate("document.activeElement.dataset.action") == "fp-edit"
            assert service.topics.content(topic_id)["content"] == "# 阅读\n\n两次真实尝试。"
            evaluate("document.querySelector('[data-action=fp-edit]').click()")
            wait("!!document.querySelector('.topic-content-editor .CodeMirror')")
            assert evaluate("document.querySelector('#topic-content').value.includes('两次真实尝试')")
            fill('[data-form=fp-save-content] [name=name]', "阅读与理解")
            evaluate("document.querySelector('.topic-content-editor .CodeMirror').CodeMirror.execCommand('selectAll')")
            evaluate("document.querySelector('.topic-content-editor .CodeMirror').CodeMirror.focus()")
            command("Input.insertText", {"text": "# 阅读与理解\n\n用户手动修改的正文。"})
            wait("document.querySelector('#topic-content').value.includes('用户手动修改')")
            submit("save-content")
            wait("document.querySelector('h1')?.innerText==='阅读与理解'")
            assert evaluate("document.querySelector('.topic-reading-content').innerText.includes('用户手动修改')")
            assert service.topics.content(topic_id)["content"] == "# 阅读与理解\n\n用户手动修改的正文。"
            assert tuple(service.production._runs) == production_runs_before
            manual_agent.assert_not_awaited()
            navigate("journal", f'.topic-rail-link[href="#topics/{topic_id}"]')
            assert evaluate("document.querySelector('.topic-rail-link').innerText") == "阅读与理解"
            evaluate("document.querySelector('.topics-card a[href=\"#topics\"]').click()")
            wait("!!document.querySelector('.topic-title-list')")
            assert evaluate("location.hash") == "#topics"
            assert evaluate("document.querySelector('.topic-title-link').innerText") == "阅读与理解"
            assert evaluate("document.querySelectorAll('.topic-title-row button').length") == 1
            assert evaluate("!document.querySelector('main form, .topic-preview-card')")
            assert evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            navigate(f"topics/{topic_id}/edit", ".topic-title-list")
            wait("location.hash === '#topics'")
            new_topic = asyncio.run_coroutine_threadsafe(
                service.runtime.call(service.runtime.storage.create, "topics", {"name": "新的主题"}),
                web._loop,
            ).result(6)
            new_id = new_topic["id"]
            navigate(f"topics/link/{entries[0]['id']}", "[data-form=fp-link]")
            fill('[data-form=fp-link] [name=topic_id]', str(new_id))
            submit("link")
            wait(f"!!document.querySelector('a[href=\"#topics/{new_id}\"]')")
            assert service.journal.detail(entries[0]["id"])["topic"]["id"] == new_id
            assert service.topics.detail(new_id)["entryCount"] == 1
            assert service.topics.detail(topic_id)["entryCount"] == 1
            navigate(f"topics/link/{entries[0]['id']}", "[data-form=fp-link]")
            fill('[data-form=fp-link] [name=topic_id]', "")
            submit("link")
            wait("!!document.querySelector('.journal-record-detail')")
            assert not evaluate(f"!!document.querySelector('.journal-application-links a[href=\"#topics/{new_id}\"]')")
            assert service.journal.detail(entries[0]["id"])["topic"] is None
            command("Emulation.setDeviceMetricsOverride", {
                "width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True})
            navigate(f"topics/{new_id}", ".topic-reading-content")
            assert evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert evaluate("!document.querySelector('[data-form=fp-rename], [data-form=fp-merge]')")
            assert evaluate("!!document.querySelector('.workspace-mobile-nav a[href=\"#topics/tags\"][aria-current=page]')")
            evaluate("document.querySelector('[data-action=fp-edit]').click()")
            wait("!!document.querySelector('.topic-content-editor .CodeMirror')")
            assert evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert evaluate("document.querySelector('.CodeMirror-scroll').clientHeight >= 460")
            assert evaluate("""(() => {
                const body = document.querySelector('.topic-content-editor').getBoundingClientRect();
                const cancel = document.querySelector('[data-action=fp-cancel-edit]').getBoundingClientRect();
                const save = document.querySelector('.topic-editor-actions [type=submit]').getBoundingClientRect();
                return cancel.left >= body.left && cancel.right <= save.left && save.right <= body.right;
            })()""")
            command("Page.navigate", {"url": status["url"] + f"/?desktop=main#topics/{topic_id}"})
            wait(f"!!{history}")
            assert evaluate(f"!{history}.open && getComputedStyle({history}).borderTopWidth === '1px'")
            evaluate("document.querySelector('[data-action=fp-edit]').click()")
            wait("!!document.querySelector('.topic-content-editor .CodeMirror')")
            assert evaluate("document.querySelector('.CodeMirror-scroll').clientHeight >= 460")
            assert evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            evaluate("document.querySelector('[data-action=fp-cancel-edit]').click()")
            assert evaluate("!!document.querySelector('.topic-reading-content')")
            command("Page.navigate", {"url": status["url"] + "/#topics"})
            wait("!!document.querySelector('.topic-title-list')")
            assert evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert evaluate("document.querySelectorAll('.topic-title-row').length") == 2
            assert evaluate("""(() => {
                const row = document.querySelector('.topic-title-row');
                return row.querySelector('button').getBoundingClientRect().left >=
                    row.querySelector('a').getBoundingClientRect().right;
            })()""")
            evaluate(f"document.querySelector('[data-topic-id=\"{new_id}\"]').click()")
            wait("document.querySelector('#dialog[open]')?.innerText.includes('新的主题')")
            evaluate("document.querySelector('[data-action=topic-delete-confirm]').click()")
            wait("document.querySelectorAll('.topic-title-row').length === 1")
            assert service.topics.detail(topic_id)["entryCount"] == 1
            navigate(f"topics/{topic_id}/text", ".topic-reading-content")
            evaluate("document.querySelector('[data-action=fp-delete]').click()")
            wait("document.querySelector('#dialog[open]')?.innerText.includes('原始记录仍可在随手记中查看')")
            assert evaluate("document.activeElement.innerText") == "取消"
            evaluate("document.activeElement.click()")
            wait("!document.querySelector('#dialog[open]')")
            assert service.topics.detail(topic_id)["entryCount"] == 1
            evaluate("document.querySelector('[data-action=fp-delete]').click()")
            evaluate("document.querySelector('[data-action=topic-delete-confirm]').click()")
            wait("!!document.querySelector('.topic-list-empty')")
            assert evaluate("location.hash") == "#topics"
            assert service.topics.listing()["items"] == []
            assert httpx.get(status["url"] + f"/api/topics/{topic_id}/content").status_code == 404
            assert service.runtime.storage.get("entries", entries[0]["id"])["content"] == entries[0]["content"]
            assert service.runtime.storage.get("entries", entries[1]["id"])["content"] == entries[1]["content"]
            navigate(f"journal/{entries[1]['id']}", ".journal-record-detail")
            assert not evaluate("!!document.querySelector('a[href^=\"#topics/link/\"]')")
            assert service.journal.detail(entries[1]["id"])["topic"] is None
            command("Emulation.setDeviceMetricsOverride", {
                "width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True})
            navigate("topics", ".topic-list-empty")
            assert evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    finally:
        if process:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        web.stop()