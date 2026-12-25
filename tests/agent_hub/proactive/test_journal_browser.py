"""Exercise the shipped Journal UI against the real daemon HTTP/SSE service."""

import asyncio
import json
import shutil
import subprocess
import threading
import time
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import httpx
from websockets.sync.client import connect

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config import conf_store
from siada.config.config_loader import ClientConfig
from siada.config.desktop_settings import save_settings
from siada.services.proactive.models import ProactiveError


def test_browser_journal_saves_answers_and_restores_drafts(tmp_path, monkeypatch):
    chrome = shutil.which("chromium") or "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    if not Path(chrome).is_file():
        import pytest
        pytest.skip("Chrome is required")
    from siada.services.proactive import production, production_references
    monkeypatch.setattr(production, "run_production_memory_agent",
                        AsyncMock(return_value="No relevant synthetic history."))
    monkeypatch.setattr(production_references, "memory_references", lambda: {})
    monkeypatch.setattr(conf_store, "SIADA_HOME", tmp_path)
    save_settings({"journal.followup_before_save": True})
    services = ProactiveWebServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=services)
    process = None
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        page_response = httpx.get(status["url"] + "/")
        assert page_response.status_code == 200
        assert "text/html" in page_response.headers["content-type"]
        stages = []
        time_ready = asyncio.Event()
        time_fail = [True]
        decision_ready = asyncio.Event()
        decision_started = threading.Event()
        question_ready = asyncio.Event()
        image_decision_ready = asyncio.Event()

        async def model(stage, messages, current_time, *, recent_records=None, on_question_preview=None):
            stages.append(stage)
            if messages[0].get("images"):
                assert all(url.startswith("data:image/png;base64,") for url in messages[0]["images"])
                if stage == "deciding":
                    await image_decision_ready.wait()
                return {
                    "deciding": {"needsQuestion": False},
                    "summary": {"content": "保存了一张示例图片。", "occurred_time": None},
                }[stage]
            if stage == "deciding" and messages[0]["content"] == "双标签页保存":
                decision_started.set()
                await decision_ready.wait()
            if stage == "deciding" and messages[0]["content"] == "写入失败的原文":
                raise RuntimeError("synthetic decision failure")
            if stage == "time":
                await time_ready.wait()
                if time_fail[0]:
                    raise RuntimeError("synthetic time failure")
            if stage == "question":
                if len(messages) > 1:
                    return {"content": "尝试了逐段回忆，理解更清楚。", "occurred_time": None}
                while not services.runtime.events._subscribers:
                    await asyncio.sleep(0.01)
                on_question_preview("这次尝试")
                await question_ready.wait()
            return {
                "deciding": {"needsQuestion": len(messages) == 1 and "尝试" in messages[0]["content"]},
                "question": {"question": "这次尝试具体改变了什么？"},
                "time": {"occurred_time": None},
                "summary": {"content": "尝试了逐段回忆，理解更清楚。", "occurred_time": None},
            }[stage]
        async def configure():
            services.production.agent = AsyncMock(return_value={})
        monkeypatch.setattr("siada.services.proactive.business_services.journal.configured_model", model)
        asyncio.run_coroutine_threadsafe(configure(), web._loop).result(3)
        profile = tmp_path / "browser"
        process = subprocess.Popen([
            chrome, "--headless=new", "--no-first-run", "--no-default-browser-check",
            "--disable-background-networking", f"--user-data-dir={profile}",
            "--remote-debugging-port=0", "about:blank",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 10
        while not (profile / "DevToolsActivePort").exists():
            assert time.monotonic() < deadline, "Chrome did not start"
            time.sleep(0.02)
        debug_port = (profile / "DevToolsActivePort").read_text().splitlines()[0]
        tabs = httpx.get(f"http://127.0.0.1:{debug_port}/json/list").json()
        tab = next(item for item in tabs if item["type"] == "page")
        socket = connect(tab["webSocketDebuggerUrl"])
        with socket:
            sequence = 0
            network_events = []
            def command(method, params):
                nonlocal sequence
                sequence += 1
                socket.send(json.dumps({"id": sequence, "method": method, "params": params}))
                while True:
                    response = json.loads(socket.recv(timeout=10))
                    if response.get("method", "").startswith("Network."):
                        network_events.append(response)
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
                deadline = time.monotonic() + 8
                while not evaluate(expression):
                    assert time.monotonic() < deadline, evaluate("JSON.stringify({url:location.href, html:document.documentElement.outerHTML})")
                    time.sleep(0.02)
            def fill(selector, text):
                evaluate(f"""(() => {{
                    const field = document.querySelector({json.dumps(selector)});
                    field.value = {json.dumps(text)};
                    field.dispatchEvent(new Event('input', {{bubbles:true}}));
                }})()""")
            def assert_creation_time(entry):
                created_at = json.dumps(entry["create_time"].replace(" ", "T"))
                expected = evaluate(f"""import('/data.js').then(({{formatDate, formatTime}}) =>
                    formatDate({created_at}, {{year: 'numeric', weekday: 'long'}}) + ' · ' + formatTime({created_at}))""")
                assert evaluate("document.querySelector('.page-heading p').textContent") == expected
            def open_record(entry_id, expected_text):
                card = f'[data-entry-id="{entry_id}"]'
                point = evaluate(f"""(() => {{
                    const card = document.querySelector({json.dumps(card)});
                    card.scrollIntoView({{block:'center'}});
                    const rect = card.getBoundingClientRect();
                    return {{x:rect.x + 8, y:rect.y + 8, scroll:window.scrollY}};
                }})()""")
                scroll = point.pop("scroll")
                command("Input.dispatchMouseEvent", {
                    "type": "mousePressed", "button": "left", "clickCount": 1, **point,
                })
                command("Input.dispatchMouseEvent", {
                    "type": "mouseReleased", "button": "left", "clickCount": 1, **point,
                })
                wait("!!document.querySelector('.journal-record-detail')")
                assert evaluate("location.hash") == f"#journal/{entry_id}"
                assert expected_text in evaluate("document.querySelector('.journal-record-detail').innerText")
                evaluate("document.querySelector('.back-link').click()")
                wait("!!document.querySelector('#journal-capture')")
                wait(f"Math.abs(window.scrollY - {scroll}) < 2")
                assert evaluate(f"document.activeElement.matches({json.dumps(card + ' [data-card-link]')})")
                evaluate(f"document.querySelector({json.dumps(card + ' [data-card-link]')}).click()")
                wait("!!document.querySelector('.journal-record-detail')")

                # A fresh detail page must not depend on list or calendar reads.
                network_events.clear()
                command("Page.reload", {})
                wait("!!document.querySelector('.journal-record-detail')")
                paths = [event.get("params", {}).get("request", {}).get("url", "")
                         for event in network_events]
                assert any(f"/api/entries/{entry_id}" in path for path in paths)
                assert not any("/api/entries?" in path or "/api/entries/calendar" in path
                               for path in paths), paths
                original_detail = services.journal.detail
                failure = [True]
                def failing_detail(record_id):
                    if record_id == entry_id and failure[0]:
                        failure[0] = False
                        raise ProactiveError("storage_unavailable", "synthetic read failure", 503)
                    return original_detail(record_id)
                async def set_detail(handler):
                    services.journal.detail = handler
                asyncio.run_coroutine_threadsafe(set_detail(failing_detail), web._loop).result(3)
                try:
                    command("Page.reload", {})
                    wait("!!document.querySelector('[data-action=entry-reload]')")
                    assert not evaluate("!!document.querySelector('.journal-record-detail')")
                    assert evaluate("document.body.innerText.includes('synthetic read failure')")
                    evaluate("document.querySelector('[data-action=entry-reload]').click()")
                    wait("!!document.querySelector('.journal-record-detail')")
                    assert expected_text in evaluate("document.querySelector('.journal-record-detail').innerText")
                finally:
                    asyncio.run_coroutine_threadsafe(set_detail(original_detail), web._loop).result(3)
                evaluate("document.querySelector('.back-link').click()")
                wait("!!document.querySelector('#journal-capture')")
                assert evaluate("location.hash") == "#journal"
            command("Page.enable", {})
            command("Network.enable", {})
            wait("document.readyState === 'complete'")
            navigation = command("Page.navigate", {"url": status["url"] + "/#journal"})
            assert "errorText" not in navigation, json.dumps({"navigation": navigation, "events": network_events, "tabs": tabs})
            wait("!!document.querySelector('#journal-capture')")
            assert not evaluate("!!document.querySelector('.journal-composer .capture-options, .journal-composer [data-action=capture-important], .journal-composer [name=important]')")
            assert evaluate("document.querySelector('#journal-capture').rows") == 3
            assert 0 < evaluate("document.querySelector('[data-capture-editor]').getBoundingClientRect().height") <= 115
            assert evaluate("document.querySelector('.journal-composer').getBoundingClientRect().height") <= 220
            assert evaluate("!document.querySelector('[data-action=capture-source]')")
            assert evaluate("!document.querySelector('.capture-markdown-tools [data-value=quote]')")
            assert evaluate("""document.querySelector('.capture-footer .capture-markdown-tools').getBoundingClientRect().top
                >= document.querySelector('[data-capture-editor]').getBoundingClientRect().bottom""")
            bold = "[data-action=capture-format][data-value=bold]"
            evaluate(f"document.querySelector('{bold}').click()")
            assert evaluate(f"document.querySelector('{bold}').getAttribute('aria-pressed')") == "true"
            command("Input.insertText", {"text": "输入时加粗"})
            wait("document.querySelector('[data-capture-editor] strong')?.textContent === '输入时加粗'")
            assert evaluate("document.querySelector('#journal-capture').value") == "**输入时加粗**"
            evaluate(f"document.querySelector('{bold}').click()")
            command("Input.insertText", {"text": "普通文字"})
            wait("document.querySelector('#journal-capture').value === '**输入时加粗**普通文字'")
            for undoing in (True, False):
                evaluate(f"""document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {{
                    key: 'z', code: 'KeyZ', keyCode: 90, bubbles: true, cancelable: true,
                    metaKey: navigator.platform.startsWith('Mac'), ctrlKey: !navigator.platform.startsWith('Mac'),
                    shiftKey: {str(not undoing).lower()}
                }}))""")
                assert evaluate("document.querySelector('#journal-capture').value") == (
                    "**输入时加粗**" if undoing else "**输入时加粗**普通文字"
                )
            command("Page.reload", {})
            wait("document.querySelector('[data-capture-editor] strong')?.textContent === '输入时加粗'")
            assert evaluate("document.querySelector('[data-capture-editor]').textContent") == "输入时加粗普通文字"
            table = "| A | B |\n| --- | --- |\n| 1 | 2 |"
            fill("#journal-capture", table)
            assert evaluate("!document.querySelector('[data-capture-editor]')")
            assert evaluate("document.querySelector('#journal-capture').value") == table
            fill("#journal-capture", "")
            command("Page.reload", {})
            wait("!!document.querySelector('[data-capture-editor]')")
            editor_height = "document.querySelector('[data-capture-editor]').getBoundingClientRect().height"
            empty_height = evaluate(editor_height)
            fill("#journal-capture", "\n\n".join(["A long draft"] * 20))
            assert evaluate(editor_height) > empty_height
            assert evaluate("""(() => {
                const editor = document.querySelector('[data-capture-editor]');
                return editor.scrollHeight > editor.clientHeight
                    && Math.abs(editor.clientHeight - parseFloat(getComputedStyle(editor).maxBlockSize)) < 1;
            })()""")
            fill("#journal-capture", "午休散步二十分钟")
            evaluate("document.querySelector('[data-form=capture]').requestSubmit()")
            wait("document.querySelector('#journal-capture')?.value === '' && document.body.innerText.includes('午休散步二十分钟')")
            assert not evaluate("document.querySelector('#dialog').open")
            assert not evaluate("document.body.innerText.includes('正在整理')")
            assert not evaluate("!!document.querySelector('[data-action=journal-resume]')")
            assert not any("/api/events?" in event.get("params", {}).get("request", {}).get("url", "")
                           for event in network_events)
            ordinary = httpx.get(status["url"] + "/api/entries").json()["items"][0]
            assert ordinary["entry"]["important"] is False
            ordinary_id = ordinary["entry"]["id"]
            assert not evaluate(f"""!!document.querySelector(
                '[data-entry-id="{ordinary_id}"] [data-action="journal-history"]')""")
            run_id = ordinary["recording"]["recordingRunId"]
            async def release_time():
                time_ready.set()
            asyncio.run_coroutine_threadsafe(release_time(), web._loop).result(3)
            wait(f"fetch('/api/recording-runs/{run_id}').then(r=>r.json()).then(r=>r.status==='error')")
            command("Page.reload", {})
            wait("document.body.innerText.includes('原话已保存 · 时间未推断 · 重试')")
            assert not evaluate("document.body.innerText.includes('整理未完成')")
            assert not evaluate("document.querySelector('#dialog').open")
            time_fail[0] = False
            evaluate("document.querySelector('[data-action=journal-retry]').click()")
            wait(f"fetch('/api/recording-runs/{run_id}').then(r=>r.json()).then(r=>r.status==='complete')")
            command("Page.reload", {})
            wait("!!document.querySelector('#journal-capture') && !document.body.innerText.includes('时间未推断')")
            assert not evaluate("document.querySelector('#dialog').open")
            saved = httpx.get(status["url"] + f"/api/entries/{ordinary_id}").json()["entry"]
            assert saved["content"] == "午休散步二十分钟" and saved["record_type"] == "raw"
            assert saved["recording_session_path"] is None and saved["tags"] == []
            entry_url = status["url"] + f"/api/entries/{ordinary_id}"
            metadata = {"tags": ["散步"], "important_meaning": "午间休息", "occurred_time": "2026-10-20 12:00:30"}
            saved = httpx.patch(entry_url, headers={"Origin": status["url"]}, json=metadata).raise_for_status().json()["entry"]
            open_record(ordinary_id, "午休散步二十分钟")
            evaluate(f"location.hash = '#journal/{ordinary_id}'")
            wait("!!document.querySelector('.journal-record-detail')")
            assert_creation_time(saved)
            assert not evaluate("!!document.querySelector('.notebook-history')")
            edit_button = ".journal-record-detail [data-action=entry-edit]"
            assert not evaluate("""!!document.querySelector(`#entry-capture, .notebook-edit, .notebook-original,
                .entry-meaning-card, a[href^="#topics/link/"], a[href^="#reviews/link/"]`)""")
            evaluate(f"document.querySelector('{edit_button}').click()")
            assert evaluate("document.activeElement.matches('.journal-record-detail [data-capture-editor]')")
            assert evaluate("document.activeElement.textContent") == saved["content"]
            assert not evaluate("!!document.querySelector('.journal-record-detail .capture-options')")
            assert evaluate("""(() => {
                const cancel = document.querySelector('[data-action=entry-edit-cancel]').getBoundingClientRect();
                const save = document.querySelector('.entry-edit-actions [type=submit]').getBoundingClientRect();
                return cancel.top === save.top && save.left - cancel.right <= 12 && save.left >= cancel.right;
            })()""")
            fill("#entry-capture", "不保存的修改")
            evaluate("document.querySelector('.journal-record-detail [data-action=capture-important]').click()")
            evaluate("document.querySelector('[data-action=entry-edit-cancel]').click()")
            assert evaluate(f"document.activeElement.matches('{edit_button}')")
            assert evaluate("document.querySelector('.journal-markdown > p').textContent") == saved["content"]
            assert httpx.get(entry_url).json()["entry"] == saved
            evaluate("location.hash = '#journal'")
            card_edit = f'[data-entry-id="{ordinary_id}"] [data-action="entry-edit"]'
            wait(f"!!document.querySelector({json.dumps(card_edit)})")
            evaluate(f"document.querySelector({json.dumps(card_edit)}).click()")
            wait("document.activeElement.matches('[data-capture-editor]')")
            assert evaluate("document.querySelector('#entry-capture').value") == saved["content"]
            assert evaluate("!!document.querySelector('[data-action=capture-source]')")
            assert evaluate("!!document.querySelector('.capture-markdown-tools [data-value=quote]')")
            revised = "# 午休散步\n\n* **二十分钟**\n* 回来后继续工作。\n\n<b>按原样显示</b>"
            fill("#entry-capture", revised.replace("**二十分钟**", "二十分钟"))
            point = evaluate("""(() => {
                const field = document.querySelector('[data-capture-editor]');
                const text = field.querySelector('li p').firstChild;
                field.focus();
                getSelection().setBaseAndExtent(text, 0, text, text.length);
                const button = document.querySelector('.capture-markdown-tools [data-action=capture-format][data-value=bold]');
                button.scrollIntoView({block: 'center'});
                const rect = button.getBoundingClientRect();
                return {x: rect.x + rect.width / 2, y: rect.y + rect.height / 2};
            })()""")
            for event_type in ("mousePressed", "mouseReleased"):
                command("Input.dispatchMouseEvent", {
                    "type": event_type, "button": "left", "clickCount": 1, **point,
                })
            assert evaluate("document.activeElement.matches('[data-capture-editor]')")
            assert evaluate("document.querySelector('#entry-capture').value") == revised
            evaluate("document.querySelector('.journal-record-detail [data-form=capture]').requestSubmit()")
            wait("!document.querySelector('#entry-capture') && !!document.querySelector('.journal-markdown li strong')")
            updated = httpx.get(entry_url).json()["entry"]
            assert updated["content"] == revised
            assert {key: updated[key] for key in metadata} == metadata
            assert updated["important"] == saved["important"]
            command("Page.reload", {})
            wait("document.querySelector('.journal-markdown h2')?.textContent === '午休散步'")
            assert evaluate("document.querySelectorAll('.journal-markdown li').length") == 2
            assert evaluate("document.querySelector('.journal-markdown').textContent.includes('<b>按原样显示</b>')")
            assert not evaluate("!!document.querySelector('.journal-markdown b')")
            evaluate(f"document.querySelector('{edit_button}').click()")
            assert evaluate("document.querySelector('#entry-capture').value") == revised
            evaluate("document.querySelector('[data-action=entry-edit-cancel]').click()")
            evaluate("location.hash = '#journal'")
            wait("!!document.querySelector('#journal-capture')")
            card_body = f'[data-entry-id="{ordinary_id}"] .journal-card-body'
            wait(f"""document.querySelector('{card_body} li strong')?.textContent === '二十分钟'""")
            assert evaluate(f"""document.querySelector('{card_body} h2').textContent""") == "午休散步"
            assert evaluate(f"""document.querySelector('{card_body}').textContent.includes('<b>按原样显示</b>')""")
            assert not evaluate(f"""!!document.querySelector('{card_body} b')""")
            fill("#journal-capture", "未提交的草稿\n\n另一行")
            evaluate("""(() => {
                const field = document.querySelector('[data-capture-editor]');
                field.focus();
                const start = field.firstElementChild.firstChild;
                const end = field.lastElementChild.lastChild;
                getSelection().setBaseAndExtent(start, 0, end, end.length);
            })()""")
            numbers = "[data-action=capture-format][data-value=numbers]"
            evaluate(f"document.querySelector('{numbers}').click()")
            assert evaluate("document.querySelectorAll('[data-capture-editor] ol li').length") == 2
            command("Page.reload", {})
            wait("document.querySelector('#journal-capture')?.value === '1. 未提交的草稿\\n2. 另一行'")
            assert httpx.get(status["url"] + "/api/entries").json()["total"] == 1
            fill("#journal-capture", "尝试新的阅读方法")
            evaluate("document.querySelector('[data-form=capture]').requestSubmit()")
            wait("document.querySelector('[data-question-preview]')?.textContent === '这次尝试'")
            assert evaluate("document.querySelector('#journal-answer').disabled")
            pending_row = "#journal-timeline .journal-timeline-row:has([data-recording-id])"
            assert evaluate(f"""(() => {{
                const row = document.querySelector('{pending_row}');
                const time = row.querySelector('.journal-timeline-time');
                const marker = row.querySelector('.journal-timeline-marker');
                const group = row.closest('[data-journal-day]');
                return group === document.querySelector('[data-entry-id="{ordinary_id}"]').closest('[data-journal-day]')
                    && group.dataset.journalDay === time.dateTime.slice(0, 10)
                    && row === group.querySelector('.journal-timeline-row')
                    && row.querySelectorAll('time').length === 1
                    && marker.classList.contains('is-processing')
                    && getComputedStyle(marker, '::before').borderTopStyle === 'solid'
                    && row.querySelector('.record-format-original').textContent === '正在整理'
                    && !row.querySelector('.record-processing');
            }})()""")
            assert not evaluate("document.body.innerText.includes('待完成的整理')")
            web._loop.call_soon_threadsafe(question_ready.set)
            wait("document.querySelector('#dialog').open && !!document.querySelector('#journal-answer:not([disabled])')")
            assert evaluate("document.querySelector('.journal-question-text').textContent") == "这次尝试具体改变了什么？"
            pending_listing = httpx.get(status["url"] + "/api/entries").json()
            assert pending_listing["total"] == 1
            assert len(pending_listing["pendingRecordings"]) == 1
            assert evaluate("document.querySelectorAll('#journal-timeline [data-entry-id]').length") == 1
            assert evaluate(f"!!document.querySelector('{pending_row} [data-action=journal-resume]')")
            fill("#journal-answer", "暂时没发出的回答")
            evaluate("document.querySelector('[data-action=close-dialog]').click()")
            command("Page.reload", {})
            wait("!!document.querySelector('[data-action=journal-resume]')")
            evaluate("document.querySelector('[data-action=journal-resume]').click()")
            wait("document.querySelector('#journal-answer')?.value === '暂时没发出的回答'")
            fill("#journal-answer", "逐段回忆，更容易理解")
            evaluate("document.querySelector('[data-form=journal-answer]').requestSubmit()")
            wait("!document.querySelector('#dialog').open && document.body.innerText.includes('尝试了逐段回忆')")
            rows = httpx.get(status["url"] + "/api/entries").json()["items"]
            assert len(rows) == 2
            assert not evaluate(f"!!document.querySelector('{pending_row}')")
            assert sum(item["record_type"] == "raw" for item in services.journal.storage.list("entries")) == 1
            organized = next(item["entry"] for item in rows if item["entry"]["record_type"] == "organized")
            assert organized["occurred_time"] is None
            assert organized["tags"] == []
            assert not evaluate(f"""!!document.querySelector(
                '[data-entry-id="{ordinary_id}"] [data-action="journal-history"]')""")
            summary_card = f'[data-entry-id="{organized["id"]}"]'
            assert evaluate(f"document.querySelector('{summary_card} .record-format').textContent") == "总结后的记录"
            summary_button = f'{summary_card} button[data-action="journal-history"]'
            assert evaluate(f"""document.querySelector('{summary_button}')
                .textContent.trim()""") == "查看历史会话"
            detail_requests = (
                f"performance.getEntriesByType('resource').filter(item => "
                f"new URL(item.name).pathname === '/api/entries/{organized['id']}').length"
            )
            prior_requests = evaluate(detail_requests)
            evaluate(f"""document.querySelector('{summary_button}').click()""")
            wait("document.querySelectorAll('#dialog .journal-history-message').length === 3")
            assert evaluate(detail_requests) == prior_requests + 1
            assert evaluate("document.querySelector('#dialog .notebook-history').open")
            evaluate("document.querySelector('#dialog [data-action=close-dialog]').click()")
            open_record(organized["id"], "逐段回忆，更容易理解")
            evaluate(f"location.hash = '#journal/{organized['id']}'")
            wait("document.querySelector('.journal-record-detail')?.innerText.includes('逐段回忆，更容易理解')")
            assert_creation_time(organized)
            assert evaluate("document.body.innerText.includes('尝试新的阅读方法')")
            assert not evaluate("!!document.querySelector('.notebook-original')")
            assert evaluate("document.querySelector('.journal-record-detail > h2').textContent") == "整理后正文"
            assert evaluate("document.querySelector('.journal-markdown').innerText") == organized["content"]
            history = ".journal-record-detail > .notebook-history"
            assert evaluate(f"document.querySelector('{history} > summary').textContent") == "原始聊天记录 · 3 条"
            original_messages = ["尝试新的阅读方法", "这次尝试具体改变了什么？", "逐段回忆，更容易理解"]
            history_messages = f"""Array.from(document.querySelectorAll('{history} .journal-history-message > p'),
                message => message.textContent)"""
            assert evaluate(history_messages) == original_messages
            assert evaluate(f"document.querySelector('{history}').open")
            assert stages == ["deciding", "time", "time", "deciding", "question", "question"]
            command("Emulation.setDeviceMetricsOverride", {
                "width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True,
            })
            evaluate(f"document.querySelector('{edit_button}').click()")
            assert evaluate("document.querySelector('label[for=entry-capture]').textContent") == "整理后正文"
            assert evaluate("document.querySelector('#entry-capture').value") == organized["content"]
            assert not evaluate(f"document.querySelector('{history}').open")
            evaluate(f"document.querySelector('{history} > summary').click()")
            assert evaluate(f"document.querySelector('{history}').open")
            assert evaluate(history_messages) == original_messages
            assert not evaluate(f"!!document.querySelector('{history} textarea, {history} [contenteditable]')")
            assert evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert evaluate("""(() => {
                const actions = document.querySelector('.entry-edit-actions');
                const [cancel, save] = actions.querySelectorAll('button');
                return cancel.offsetTop === save.offsetTop && actions.getBoundingClientRect().right <= innerWidth;
            })()""")
            evaluate("location.hash = '#journal'")
            wait("!!document.querySelector('#journal-capture')")
            assert evaluate("document.querySelector('#journal-capture').getBoundingClientRect().height") <= 110
            assert not evaluate("!!document.querySelector('.journal-composer .capture-options, .journal-composer [data-action=capture-important]')")
            assert evaluate("document.documentElement.scrollWidth <= innerWidth")
            # Every persisted card offers deletion; preview and cancellation do not write.
            wait("document.querySelectorAll('#journal-timeline [data-action=entry-delete]').length === 2")
            evaluate(f"document.querySelector('[data-entry-id=\"{ordinary_id}\"] [data-action=entry-delete]').click()")
            wait("!!document.querySelector('#dialog [data-action=entry-delete-confirm]')")
            assert evaluate("document.querySelector('#dialog').innerText.includes('尚未被应用数据引用')")
            evaluate("document.querySelector('#dialog [data-action=close-dialog]').click()")
            assert httpx.get(status["url"] + f"/api/entries/{ordinary_id}").status_code == 200
            evaluate(f"location.hash = '#journal/{ordinary_id}'")
            wait("!!document.querySelector('.journal-record-detail')")
            assert not evaluate("""!!document.querySelector(`a[href^="#goals/link/"], [data-action=entry-organize]`)""")
            assert evaluate("""(() => {
                const edit = document.querySelector('.journal-record-actions [data-action=entry-edit]');
                const remove = edit.nextElementSibling;
                return remove.matches('[data-action=entry-delete]') && remove.textContent.trim() === '删除'
                    && edit.getBoundingClientRect().top === remove.getBoundingClientRect().top;
            })()""")
            evaluate("document.querySelector('.journal-record-actions [data-action=entry-delete]').click()")
            wait("!!document.querySelector('#dialog [data-action=entry-delete-confirm]')")
            assert httpx.get(status["url"] + f"/api/entries/{ordinary_id}").status_code == 200
            evaluate("document.querySelector('#dialog [data-action=close-dialog]').click()")
            evaluate("location.hash = '#journal'")
            wait("!!document.querySelector('#journal-timeline [data-action=entry-delete]')")

            store = services.journal.storage
            topic = store.create("topics", {"name": "阅读 <方法>"})
            store.relate({"application_type": "topic", "application_id": topic["id"],
                          "entry_id": organized["id"]})
            original_references = services.journal.references
            original_delete = store.delete
            preview_failure = [True]
            delete_failure = [True]
            def failing_references(record_id):
                if preview_failure[0]:
                    preview_failure[0] = False
                    raise ProactiveError("storage_unavailable", "synthetic reference failure", 503)
                return original_references(record_id)
            def failing_delete(table, record_id, **kwargs):
                if table == "entries" and record_id == organized["id"] and delete_failure[0]:
                    delete_failure[0] = False
                    raise ProactiveError("storage_unavailable", "synthetic delete failure", 503)
                return original_delete(table, record_id, **kwargs)
            monkeypatch.setattr(services.journal, "references", failing_references)
            monkeypatch.setattr(store, "delete", failing_delete)
            evaluate(f"location.hash = '#journal/{organized['id']}'")
            wait("!!document.querySelector('.journal-record-actions [data-action=entry-delete]')")
            evaluate("document.querySelector('.journal-record-actions [data-action=entry-delete]').click()")
            wait("document.querySelector('#dialog').innerText.includes('synthetic reference failure')")
            assert not evaluate("!!document.querySelector('#dialog [data-action=entry-delete-confirm]')")
            evaluate("document.querySelector('#dialog [data-action=entry-delete]').click()")
            wait("!!document.querySelector('#dialog [data-action=entry-delete-confirm]')")
            assert evaluate("document.querySelector('#dialog .entry-delete-references').innerText") == "主题：阅读 <方法>"
            assert evaluate("document.querySelector('#dialog .entry-delete-references a').getAttribute('href')") == f"#topics/{topic['id']}"
            assert not evaluate("!!document.querySelector('#dialog 方法')")
            assert evaluate("document.documentElement.scrollWidth <= innerWidth")
            evaluate("document.querySelector('#dialog [data-action=entry-delete-confirm]').click()")
            wait("document.querySelector('#dialog .editor-error')?.innerText === 'synthetic delete failure'")
            assert httpx.get(status["url"] + f"/api/entries/{organized['id']}").status_code == 200
            evaluate("document.querySelector('#dialog [data-action=entry-delete-confirm]').click()")
            wait(f"""location.hash === '#journal' && !document.querySelector('#dialog').open
                && !!document.querySelector('#journal-capture')
                && !document.querySelector('[data-entry-id="{organized['id']}"]')""")
            assert httpx.get(status["url"] + f"/api/entries/{organized['id']}").status_code == 404
            assert store.get("topics", topic["id"])["name"] == topic["name"]
            assert store.related_entries("topic", topic["id"]) == []
            assert httpx.get(status["url"] + "/api/entries").json()["total"] == 1

            # The second tab reads the shared draft without echoing the pending write.
            tab_url = status["url"] + "/#journal"
            second_tab = httpx.put(f"http://127.0.0.1:{debug_port}/json/new?{tab_url.replace('#', '%23')}").json()
            main_socket = socket
            with connect(second_tab["webSocketDebuggerUrl"]) as second_socket:
                try:
                    socket = second_socket
                    wait("!!document.querySelector('#journal-timeline [data-entry-id]')")
                    socket = main_socket
                    evaluate("""window.captureStorageEvents = 0;
                        addEventListener('storage', () => window.captureStorageEvents++);""")
                    fill("#journal-capture", "双标签页保存")
                    evaluate("document.querySelector('[data-form=capture]').requestSubmit()")
                    assert decision_started.wait(5)
                    socket = second_socket
                    wait("document.querySelector('#journal-capture')?.value === '双标签页保存'")
                    socket = main_socket
                    assert evaluate("window.captureStorageEvents") == 0

                    # An independent list refresh can replace the form during the write.
                    evaluate("window.savingButton = document.querySelector('[data-form=capture] button[type=submit]')")
                    fill("[data-input=journal-search]", "")
                    wait("window.savingButton !== document.querySelector('[data-form=capture] button[type=submit]')")
                    assert evaluate("""document.querySelector(
                        '[data-form=capture] button[type=submit]:disabled')?.innerText === '正在保存…'""")
                    evaluate("document.querySelector('[data-form=capture]').requestSubmit()")
                    fill("#journal-capture", "保存期间输入的新草稿")
                    web._loop.call_soon_threadsafe(decision_ready.set)
                    wait("document.querySelector('#journal-timeline').innerText.includes('双标签页保存')")
                    assert evaluate("document.querySelector('#journal-capture').value") == "保存期间输入的新草稿"
                    assert sum(item["content"] == "双标签页保存" for item in store.list("entries")) == 1
                    socket = second_socket
                    wait("document.querySelector('#journal-timeline').innerText.includes('双标签页保存')")

                    socket = main_socket
                    fill("#journal-capture", "~~甲乙~~丙丁")
                    evaluate("""window.activeCapture = document.querySelector('#journal-capture');
                        window.activeCapture.focus();
                        window.activeCapture.setSelectionRange(2, 4, 'backward');""")
                    socket = second_socket
                    wait("document.querySelector('#journal-capture')?.value === '~~甲乙~~丙丁'")
                    fill("#journal-capture", "戊己庚辛")
                    socket = main_socket
                    wait("window.activeCapture !== document.querySelector('#journal-capture')")
                    assert evaluate("""(() => { const field = document.querySelector('#journal-capture');
                        return [field === document.activeElement, field.value, field.selectionStart,
                            field.selectionEnd, field.selectionDirection]; })()""") == [
                        True, "~~甲乙~~丙丁", 2, 4, "backward",
                    ]
                    command("Page.bringToFront", {})
                    evaluate("document.querySelector('[data-input=journal-search]').focus()")
                    wait("document.querySelector('#journal-capture').value === '戊己庚辛'")
                finally:
                    socket = main_socket
                    httpx.get(f"http://127.0.0.1:{debug_port}/json/close/{second_tab['id']}")

            fill("#journal-capture", "~~甲~~乙")
            evaluate("""window.composingCapture = document.querySelector('#journal-capture');
                window.composingCapture.focus();
                window.composingCapture.setSelectionRange(6, 6);""")
            command("Input.imeSetComposition", {"text": "ni", "selectionStart": 2, "selectionEnd": 2})
            assert evaluate("window.composingCapture.value") == "~~甲~~乙ni"
            assert evaluate("""JSON.parse(localStorage.getItem(Object.keys(localStorage)
                .find(key => key.endsWith(':siada-journal')))).journalNotebook.draft""") == "~~甲~~乙"
            network_events.clear()
            fill("[data-input=journal-search]", "搜索不到这条记录")
            deadline = time.monotonic() + 5
            while not any(event["method"] == "Network.responseReceived" and "/api/entries?" in
                          event["params"]["response"]["url"] for event in network_events):
                assert time.monotonic() < deadline
                evaluate("document.readyState")
                time.sleep(0.02)
            assert evaluate("window.composingCapture === document.querySelector('#journal-capture')")
            command("Input.insertText", {"text": "你"})
            wait("window.composingCapture !== document.querySelector('#journal-capture')")
            assert evaluate("document.querySelector('#journal-capture').value") == "~~甲~~乙你"
            fill("[data-input=journal-search]", "")
            wait("!!document.querySelector('#journal-timeline [data-entry-id]')")

            for method, note in (("listing", "落库后列表读取失败"), ("calendar", "落库后日历读取失败")):
                def fail_refresh(*args, **kwargs):
                    raise ProactiveError("storage_unavailable", "synthetic refresh failure", 503)

                with monkeypatch.context() as patch:
                    patch.setattr(services.journal, method, fail_refresh)
                    fill("#journal-capture", note)
                    evaluate("document.querySelector('[data-form=capture]').requestSubmit()")
                    wait("document.querySelector('#toast').innerText.includes('synthetic refresh failure')")
                    assert evaluate("document.querySelector('#toast').innerText.includes('原话已保存')")
                    assert evaluate("document.querySelector('#journal-capture').value") == ""
                    assert sum(item["content"] == note for item in store.list("entries")) == 1
                    visible = evaluate(f"document.querySelector('#journal-timeline').innerText.includes({json.dumps(note)})")
                    assert visible == (method == "calendar")
                command("Page.reload", {})
                wait(f"document.querySelector('#journal-timeline')?.innerText.includes({json.dumps(note)})")
                assert evaluate("document.querySelector('#journal-capture').value") == ""

            fill("#journal-capture", "写入失败的原文")
            evaluate("document.querySelector('[data-form=capture]').requestSubmit()")
            wait("document.querySelector('#toast').innerText.includes('模型处理未完成')")
            assert evaluate("document.querySelector('#journal-capture').value") == "写入失败的原文"
            assert not any(item["content"] == "写入失败的原文" for item in store.list("entries"))

            linked = store.create("entries", {
                "content": "随记的应用数据链接", "occurred_time": "2026-10-20 12:00:00",
            })
            goal = store.create("goals", {"title": "继续探索"})

            def goal_version():
                return {("goals", goal["id"]): store.get("goals", goal["id"])["row_version"]}

            def add_todo(title):
                return store.create("goal_progress", {
                    "progress_type": "todo", "parent_id": goal["id"], "title": title,
                }, expected_versions=goal_version())

            related_titles = ["检查记录链接", "核对来源记录"]
            for title in related_titles:
                todo = add_todo(title)
                store.relate(
                    {"application_type": "todo", "application_id": todo["id"], "entry_id": linked["id"]},
                    expected_versions={**goal_version(), ("goal_progress", todo["id"]): todo["row_version"]},
                )
            for number in range(10):
                add_todo(f"其他待办 {number}")
            goal_only = store.create("entries", {"content": "只关联目标"})
            store.relate({"application_type": "goal", "application_id": goal["id"], "entry_id": goal_only["id"]},
                         expected_versions=goal_version())
            store.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": linked["id"]})
            daily = store.save_review({
                "review_type": "daily", "start_date": "2026-10-20", "end_date": "2026-10-20",
                "content": "日报里的记录",
            }, [linked["id"]])
            weekly = store.save_review({
                "review_type": "weekly", "start_date": "2026-10-19", "end_date": "2026-10-25",
                "content": "周报里的发现", "source_review_ids": [daily["id"]],
            }, [])
            store.save_review({
                "review_type": "monthly", "start_date": "2026-10-01", "end_date": "2026-10-31",
                "content": "月报里的认识", "source_review_ids": [weekly["id"]],
            }, [])
            card = f'[data-entry-id="{linked["id"]}"]'
            command("Page.reload", {})
            wait(f"!!document.querySelector({json.dumps(card + ' .journal-application-links')})")
            assert not evaluate(f"""!!document.querySelector(
                '[data-entry-id="{ordinary_id}"] .journal-application-links')""")
            link_list = ".journal-application-links a"
            goal_url = f"#goals/{goal['id']}"
            goal_only_link = f'[data-entry-id="{goal_only["id"]}"] {link_list}'
            assert evaluate(f"document.querySelector({json.dumps(goal_only_link)}).hash") == goal_url
            goal_target = f"{goal_url}/from-record-{linked['id']}"
            destinations = {
                goal_target: (".fg-detail h1", goal["title"]),
                f"#topics/{topic['id']}": (".topic-page h1", topic["name"]),
                "#reviews/daily/2026-10-20": (".review-prose", "日报里的记录"),
                "#reviews/weekly/2026-10-19": (".review-prose", "周报里的发现"),
                "#reviews/monthly/2026-10-01": (".review-prose", "月报里的认识"),
            }
            for container in (card, ".journal-record-detail"):
                source = "#journal" if container == card else f"#journal/{linked['id']}"
                links = json.dumps(f"{container} {link_list}")
                evaluate(f"location.hash = {json.dumps(source)}")
                wait(f"document.querySelectorAll({links}).length === {len(destinations)}")
                assert set(evaluate(f"[...document.querySelectorAll({links})].map(a => a.hash)")) == set(destinations)
                # Exercise every destination from the list. The detail uses the same links.
                if container != card:
                    continue
                for target, (selector, text) in destinations.items():
                    evaluate(f"[...document.querySelectorAll({links})].find(a => a.hash === {json.dumps(target)}).click()")
                    wait(f"document.querySelector({json.dumps(selector)})?.innerText.includes({json.dumps(text)})")
                    assert evaluate("location.hash") == target
                    if target == goal_target:
                        for reload in (False, True):
                            if reload:
                                command("Page.reload", {})
                            wait("""(() => {
                                const first = document.querySelector('.fg-todo-related');
                                const top = first?.getBoundingClientRect().top;
                                return first === document.activeElement && top >= 0 && top < innerHeight;
                            })()""")
                            assert evaluate("!!document.querySelector('.fg-todo-overflow[open] .fg-todo-related')")
                            assert evaluate("[...document.querySelectorAll('.fg-todo-related strong')]"
                                            ".map(title => title.textContent)") == related_titles[::-1]
                            assert evaluate("""getComputedStyle(document.querySelector('.fg-todo-related')).backgroundColor
                                !== getComputedStyle(document.querySelector('.fg-todo:not(.fg-todo-related)')).backgroundColor""")
                            dismiss_selector = ".fg-add-evidence > summary" if reload else ".fg-heading h1"
                            evaluate(f"document.querySelector({json.dumps(dismiss_selector)}).click()")
                            assert not evaluate("!!document.querySelector('.fg-todo-related')")
                            assert evaluate("!!document.querySelector('.fg-todo-overflow[open]')")
                            evaluate("document.querySelector('[data-action=fg-add-progress]').click()")
                            wait("!!document.querySelector('.fg-edit-form')")
                            assert not evaluate("!!document.querySelector('.fg-todo-related')")
                            assert evaluate("!!document.querySelector('.fg-todo-overflow[open]')")
                    evaluate("history.back()")
                    wait(f"document.querySelectorAll({links}).length === {len(destinations)}")
                evaluate(f"document.querySelector({json.dumps(goal_only_link)}).click()")
                wait("!!document.querySelector('.fg-todo-overflow')")
                assert not evaluate("!!document.querySelector('.fg-todo-related, .fg-todo-overflow[open]')")
                evaluate("history.back()")
                wait(f"document.querySelectorAll({links}).length === {len(destinations)}")

            # A model summary remains searchable by the words of its original entries.
            prefix = "筛选样本"
            today_at_noon = f"{date.today()} 12:00:00"
            original = store.create("entries", {"content": f"{prefix} 原话甲", "important": True})
            other_source = store.create("entries", {
                "content": f"{prefix} 原话乙", "important": True, "occurred_time": today_at_noon,
            })
            store.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": original["id"]})
            today = store.create("entries", {
                "content": f"{prefix} 今日重要", "important": True, "occurred_time": today_at_noon,
            })
            older = store.create("entries", {
                "content": f"{prefix} 旧日重要", "important": True, "occurred_time": "2025-01-01 12:00:00",
            })
            with store.transaction() as db:
                db.write("UPDATE entries SET create_time=? WHERE id=?", ("2025-01-01 13:00:00", older["id"]))
            unmarked = store.create("entries", {"content": f"{prefix} 今日普通"})
            receipt = httpx.post(
                status["url"] + f"/api/entries/{original['id']}/recording",
                headers={"Origin": status["url"]},
                json={"requestId": "organize-filter-sources", "sourceIds": [original["id"], other_source["id"]]},
            ).raise_for_status().json()
            run_path = f"/api/recording-runs/{receipt['runId']}"
            wait(f"fetch({json.dumps(run_path)}).then(r => r.json()).then(run => run.status === 'complete')")
            summary = httpx.get(status["url"] + run_path).raise_for_status().json()["result"]["entry"]
            assert summary["record_type"] == "organized"

            def expect_list(*entries):
                ids = sorted(str(entry["id"]) for entry in entries)
                wait("JSON.stringify([...document.querySelectorAll('#journal-timeline [data-entry-id]')]"
                     f".map(card => card.dataset.entryId).sort()) === JSON.stringify({json.dumps(ids)})"
                     f" && document.querySelector('.journal-count')?.innerText === '共 {len(ids)} 条记录'")

            search_field = "[data-input=journal-search]"
            evaluate("location.hash = '#journal'")
            wait(f"!!document.querySelector('{search_field}')")
            evaluate(f"""window.activeSearch = document.querySelector('{search_field}');
                window.activeSearch.focus();
                window.previousTimeline = document.querySelector('#journal-timeline');""")
            wait("!window.activeSearch.closest('.journal-toolbar').getAnimations().length")
            focused_width = evaluate("window.activeSearch.getBoundingClientRect().width")
            command("Input.insertText", {"text": prefix[0]})
            wait("window.previousTimeline !== document.querySelector('#journal-timeline')")
            assert evaluate("window.activeSearch === document.activeElement")
            assert evaluate("window.activeSearch.getBoundingClientRect().width") == focused_width
            assert evaluate("window.activeSearch.selectionStart") == 1

            network_events.clear()
            command("Input.imeSetComposition", {"text": "xuan", "selectionStart": 4, "selectionEnd": 4})
            assert evaluate("window.activeSearch.value") == f"{prefix[0]}xuan"
            evaluate("new Promise(resolve => setTimeout(resolve, 350))")
            assert not any(event["method"] == "Network.requestWillBeSent"
                           and urlencode({"search": f"{prefix[0]}xuan"}) in event["params"]["request"]["url"]
                           for event in network_events)
            evaluate("window.previousTimeline = document.querySelector('#journal-timeline')")
            command("Input.insertText", {"text": prefix[1:]})
            wait("window.previousTimeline !== document.querySelector('#journal-timeline')")
            expect_list(original, other_source, today, older, unmarked, summary)
            assert evaluate("window.activeSearch === document.activeElement")
            assert evaluate("window.activeSearch.value") == prefix
            assert evaluate("window.activeSearch.getBoundingClientRect().width") == focused_width
            evaluate("window.activeSearch.blur()")
            note_type = "[data-input=journal-type]"
            menu = "#journal-type-menu"
            assert not evaluate(f"document.querySelector('{menu}').matches(':popover-open')")
            evaluate(f"document.querySelector('{note_type}').click()")
            assert evaluate(f"[...document.querySelectorAll('{menu}:popover-open > button')].map(button => button.textContent.trim())") == [
                "全部笔记", "模型已总结", "未被引用", "重要记录",
            ]
            assert evaluate(f"""(() => {{
                const trigger = document.querySelector('{note_type}').getBoundingClientRect();
                const menu = document.querySelector('{menu}').getBoundingClientRect();
                return menu.top > trigger.bottom && Math.abs(menu.left - trigger.left) < 1;
            }})()""")
            command("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape",
                                               "windowsVirtualKeyCode": 27})
            command("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape",
                                               "windowsVirtualKeyCode": 27})
            wait(f"!document.querySelector('{menu}').matches(':popover-open')")
            assert evaluate("!document.querySelector('.notebook-index .journal-controls, .journal-home > .page-heading')")

            def select_type(value):
                item = json.dumps(f'{menu}:popover-open [data-value="{value}"]')
                evaluate(f"document.querySelector('{note_type}').click()")
                evaluate(f"document.querySelector({item}).click()")
                assert not evaluate(f"document.querySelector('{menu}').matches(':popover-open')")

            select_type("summarized")
            expect_list(summary)
            select_type("unlinked")
            expect_list(other_source, today, older, unmarked, summary)
            select_type("important")
            expect_list(original, other_source, today, older, summary)
            evaluate("document.querySelector('.calendar-day.today').click()")
            expect_list(original, other_source, today, summary)
            evaluate("document.querySelector('.active-filter [data-action=clear-journal]').click()")
            expect_list(original, other_source, today, older, unmarked, summary)
            store.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": summary["id"]})
            select_type("unlinked")
            fill(search_field, f"{prefix} 原话甲")
            expect_list(other_source)
            select_type("summarized")
            expect_list(summary)

            for width in (1100, 375, 320):
                command("Emulation.setDeviceMetricsOverride", {
                    "width": width, "height": 850, "deviceScaleFactor": 1, "mobile": False,
                })
                evaluate(f"document.querySelector('{search_field}').blur()")
                search_bounds = """(() => {
                    const rect = document.querySelector('.journal-controls .journal-search-box').getBoundingClientRect();
                    return {width: rect.width, right: rect.right};
                })()"""
                if width > 960:
                    calendar = evaluate("""(() => {
                        const rect = document.querySelector('.calendar-card').getBoundingClientRect();
                        return {width: rect.width, right: rect.right};
                    })()""")
                    idle_width = calendar["width"]
                else:
                    idle_width = evaluate("document.querySelector('.journal-controls').getBoundingClientRect().width * .4")
                wait(f"Math.abs(({search_bounds}).width - {idle_width}) < 1")
                idle_search = evaluate(search_bounds)
                evaluate(f"document.querySelector('{search_field}').focus()")
                if width > 960:
                    assert abs(idle_search["right"] - calendar["right"]) < 1
                    wait(f"Math.abs(({search_bounds}).width - {idle_width * 1.5}) < 1")
                else:
                    wait(f"({search_bounds}).width > {idle_width + 8}")
                assert abs(evaluate(search_bounds)["right"] - idle_search["right"]) < 1
                assert evaluate("""(() => {
                    const tools = document.querySelector('.capture-markdown-tools');
                    const bounds = tools.getBoundingClientRect();
                    return [...tools.querySelectorAll('button')].every(button => {
                        const rect = button.getBoundingClientRect();
                        return rect.top === tools.firstElementChild.getBoundingClientRect().top
                            && rect.left >= bounds.left && rect.right <= bounds.right;
                    });
                })()"""), width
                assert evaluate("""(() => {
                    const controls = document.querySelector('.journal-controls').getBoundingClientRect();
                    const trigger = document.querySelector('.journal-type');
                    const type = trigger.getBoundingClientRect();
                    const count = document.querySelector('.journal-count').getBoundingClientRect();
                    const search = document.querySelector('.journal-controls .journal-search-box').getBoundingClientRect();
                    const composer = document.querySelector('.journal-composer').getBoundingClientRect();
                    return type.width > 0 && search.width > 0
                        && getComputedStyle(trigger).borderTopWidth === '0px'
                        && Math.abs(type.left - controls.left) < 1 && Math.abs(search.right - controls.right) < 1
                        && Math.abs((type.top + type.bottom) - (search.top + search.bottom)) < 1
                        && type.right < count.left && count.right < search.left
                        && controls.bottom < composer.top;
                })()"""), width

            # Select and paste images in the actual composer, then save an image-only note.
            fill("#journal-capture", "")
            assert evaluate("document.querySelector('#journal-capture').placeholder") == (
                "记录的内容会被自动整理成目标或笔记，也可以粘贴图片"
            )
            assert evaluate("!!document.querySelector('button[aria-label=\"上传图片\"] svg')")
            load_image = """async (add, distinct = false) => {
                const canvas = document.createElement('canvas');
                canvas.width = 16;
                canvas.height = 12;
                if (distinct) canvas.getContext('2d').fillRect(0, 0, 1, 1);
                const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/png'));
                const data = new DataTransfer();
                data.items.add(new File([blob], 'example.png', {type: 'image/png'}));
                add(data);
            }"""
            evaluate(f"""({load_image})(data => {{
                const input = document.querySelector('[data-input=capture-images]');
                input.files = data.files;
                input.dispatchEvent(new Event('change', {{bubbles:true}}));
            }})""")
            wait("document.querySelectorAll('.journal-composer .journal-images img').length === 1")
            evaluate(f"""({load_image})(data => document.querySelector('[data-capture-editor]').dispatchEvent(
                new ClipboardEvent('paste', {{bubbles:true, cancelable:true, clipboardData:data}})
            ))""")
            wait("document.querySelector('#toast').textContent.includes('重复图片')")
            assert evaluate("document.querySelectorAll('.journal-composer .journal-images img').length") == 1
            evaluate(f"""({load_image})(data => document.querySelector('[data-capture-editor]').dispatchEvent(
                new DragEvent('drop', {{bubbles:true, cancelable:true, dataTransfer:data}})
            ), true)""")
            wait("document.querySelectorAll('.journal-composer .journal-images img').length === 2")
            evaluate("document.querySelectorAll('[data-action=capture-image-remove]')[0].click()")
            assert evaluate("document.querySelectorAll('.journal-composer .journal-images img').length") == 1
            image_stages = len(stages)
            select_type("")
            fill(search_field, "")
            evaluate("document.querySelector('[data-form=capture]').requestSubmit()")
            raw_listing = "/api/entries?" + urlencode({"search": "图片记录"})
            wait(f"fetch({json.dumps(raw_listing)}).then(r => r.json()).then(result => result.total === 1)")
            original = httpx.get(status["url"] + raw_listing).raise_for_status().json()["items"][0]
            entry_id = original["entry"]["id"]
            assert original["entry"]["record_type"] == "raw"
            wait(f"document.querySelector('[data-entry-id=\"{entry_id}\"] .journal-images img')?.naturalWidth === 16")
            evaluate(f"location.hash = '#journal/{entry_id}'")
            image_selector = ".journal-record-detail > .journal-images img"
            image_loaded = f"document.querySelector({json.dumps(image_selector)})?.naturalWidth === 16"
            wait(image_loaded)
            image_src = evaluate(f"document.querySelector({json.dumps(image_selector)}).getAttribute('src')")
            assert image_src == original["entry"]["images"][0]
            async def release_image_decision():
                image_decision_ready.set()
            asyncio.run_coroutine_threadsafe(release_image_decision(), web._loop).result(3)
            listing = "/api/entries?" + urlencode({"search": "保存了一张示例图片。"})
            wait(f"fetch({json.dumps(listing)}).then(r => r.json()).then(result => result.total === 1)")
            assert stages[image_stages:] == ["deciding", "summary"]
            image_entry = httpx.get(status["url"] + listing).raise_for_status().json()["items"][0]["entry"]
            assert (image_entry["id"], image_entry["record_type"], image_entry["images"]) == (
                entry_id, "organized", [image_src],
            )
            wait("document.querySelector('.journal-record-detail')?.innerText.includes('保存了一张示例图片。')")
            wait(image_loaded)
            command("Page.reload", {})
            wait(image_loaded)
            assert image_src == evaluate(f"document.querySelector({json.dumps(image_selector)}).getAttribute('src')")
            fetched = httpx.get(status["url"] + image_src).raise_for_status()
            assert fetched.headers["content-type"] == "image/png"
            assert fetched.content.startswith(b"\x89PNG\r\n\x1a\n")

            palette = """(() => {
                const button = document.querySelector('.journal-composer .button-primary');
                return [getComputedStyle(document.body).backgroundColor,
                    getComputedStyle(button).backgroundColor, getComputedStyle(button).color];
            })()"""
            evaluate("location.hash = '#journal'")
            wait("!!document.querySelector('.journal-composer .button-primary')")
            browser_palette = evaluate(palette)
            command("Page.navigate", {"url": status["url"] + "/?desktop=main#journal"})
            wait("!!document.querySelector('[data-capture-editor]') && !!document.querySelector('.siada-journal-nav')")
            assert evaluate(palette) == browser_palette
            desktop_card = f'.journal-card[data-entry-id="{entry_id}"]'
            desktop_edit = f"{desktop_card} [data-action=entry-edit]"
            wait(f"!!document.querySelector({json.dumps(desktop_edit)})")
            assert evaluate(f"!!document.querySelector({json.dumps(f'{desktop_card} .journal-card-body')})")
            evaluate(f"""window.desktopCapture = document.querySelector('[data-capture-editor]');
                document.querySelector('{search_field}').focus()""")
            fill(search_field, "nonexistent-search-fixture")
            wait("!!document.querySelector('[data-action=clear-search]') && !document.querySelector('.journal-card[data-entry-id]')")
            assert evaluate(f"document.activeElement.matches('{search_field}')")
            assert evaluate("document.querySelector('[data-capture-editor]') === window.desktopCapture")
            evaluate("document.querySelector('[data-action=clear-search]').click()")
            wait(f"!!document.querySelector({json.dumps(desktop_edit)})")
            desktop_delete = f"{desktop_card} [data-action=entry-delete]"
            assert evaluate(f"!!document.querySelector({json.dumps(desktop_delete)})")
            evaluate(f"document.querySelector({json.dumps(desktop_edit)}).click()")
            wait("document.activeElement.matches('[data-capture-editor]')")
            assert evaluate("document.activeElement.textContent") == image_entry["content"]
            assert evaluate("document.querySelector('label[for=entry-capture]').textContent") == "整理后正文"
            source_messages = evaluate(history_messages)
            assert len(source_messages) == 1
            fill("#entry-capture", "")
            evaluate("document.querySelector('[data-action=capture-format][data-value=heading]').click()")
            command("Input.insertText", {"text": "图片说明"})
            wait("document.querySelector('[data-capture-editor] h2')?.textContent === '图片说明'")
            command("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter",
                                               "windowsVirtualKeyCode": 13})
            evaluate(f"document.querySelector('{bold}').click()")
            command("Input.insertText", {"text": "修改后的文字"})
            wait("document.querySelector('[data-capture-editor] p strong')?.textContent === '修改后的文字'")
            assert evaluate("document.querySelector('#entry-capture').value") == "## 图片说明\n\n**修改后的文字**"
            evaluate("document.querySelector('.journal-record-detail form').requestSubmit()")
            wait("document.querySelector('.journal-markdown strong')?.textContent === '修改后的文字'")
            evaluate("document.querySelector('.back-link').click()")
            desktop_view = f"{desktop_card} [data-card-link]"
            wait(f"!!document.querySelector({json.dumps(desktop_view)})")
            evaluate(f"document.querySelector({json.dumps(desktop_view)}).click()")
            wait("document.querySelector('.journal-markdown h3')?.textContent === '图片说明'")
            assert evaluate(history_messages) == source_messages
            wait(image_loaded)
    finally:
        if process is not None:
            process.terminate()
            process.wait(timeout=10)
        web.stop()