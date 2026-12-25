"""Shipped Reviews UI with a real Python listener and persisted business commands."""

import asyncio
import json
import subprocess
import time
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright
from websockets.sync.client import connect

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig
from siada.services.proactive.business_services.goals import GoalEdit
from tests.services.proactive.test_reviews import ready, saved, edit_body


def test_reviews_browser_period_cards_stateless_edits_exports_links_and_removed_controls(tmp_path):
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
            entries = [await service.runtime.call(ready, store, text, "2026-10-20", **values)
                       for text, values in [("今天散步时换了一条路。", {}),
                         ("重要的一次尝试。", {"important": True}),
                         ("一个月积累的认识。", {"important": True, "important_meaning": "值得继续留意"})]]
            async def agent(task, snapshot, read):
                if task["strategy"] != "ReviewStrategy":
                    return {}
                entry = snapshot["entries"][0]
                proposal = {"content": f"# 我想记住的生活经历\n\n{entry['content']}\n\n[原文](#journal/{entry['id']})"}
                if read is not None:
                    from tests.services.proactive.production_helpers import save_review
                    return await save_review(read, snapshot, proposal["content"])
                return proposal
            service.production.agent = agent
            # Seed saved reviews for each period.
            for kind, entry, start, end in (
                ("weekly", entries[1], "2026-10-19", "2026-10-25"),
                ("monthly", entries[2], "2026-10-01", "2026-10-31"),
            ):
                await service.runtime.call(saved, store, entry, kind, start)
            await service.runtime.call(saved, store, entries[0])
            async def model(stage, messages, current_time):
                return {"needsQuestion": False} if stage == "deciding" else {"occurred_time": None}
            service.journal.model = model
            return entries
        entries = asyncio.run_coroutine_threadsafe(seed(), web._loop).result(6)
        profile = tmp_path / "browser"
        process = subprocess.Popen([
            str(chrome), "--headless=new", "--no-first-run", "--no-default-browser-check",
            "--disable-background-networking", f"--user-data-dir={profile}", "--remote-debugging-port=0", "about:blank",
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
                result = command("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True})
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
            def click(selector):
                evaluate(f"document.querySelector({json.dumps(selector)}).click()")
            def submit(kind):
                evaluate(f"document.querySelector('[data-form=\"fr-{kind}\"]').requestSubmit()")

            command("Page.enable")
            command("Page.addScriptToEvaluateOnNewDocument", {"source": """
                const RealDate = Date;
                globalThis.Date = class extends RealDate {
                    constructor(...args) { super(...(args.length ? args : ['2026-11-05T12:00:00'])); }
                    static now() { return new RealDate('2026-11-05T12:00:00').getTime(); }
                };
            """})
            command("Page.navigate", {"url": status["url"] + "/#reviews"})
            wait("!!document.querySelector('.review-period-switch a.active')")
            assert evaluate("document.querySelector('.page-header h1').textContent") == "日报 · 11月5日星期四"
            assert evaluate("!!document.querySelector('.report-navigation + .page-header')")
            assert evaluate("getComputedStyle(document.querySelector('.review-workspace-heading')).position") == "sticky"
            wait("!!document.querySelector('.review-empty')")
            evaluate("document.documentElement.dataset.desktopJournal = 'main'")
            for width in (1600, 1024, 390):
                command("Emulation.setDeviceMetricsOverride", {
                    "width": width, "height": 900, "deviceScaleFactor": 1, "mobile": False,
                })
                edges = evaluate("""['.review-workspace-heading h1', '.review-period-switch',
                    '.page-header h1', '.review-empty'].map(selector =>
                        document.querySelector(selector).getBoundingClientRect().left)""")
                assert max(edges) - min(edges) <= 1, (width, edges)
            evaluate("delete document.documentElement.dataset.desktopJournal")
            command("Emulation.clearDeviceMetricsOverride")
            assert evaluate("Array.from(document.querySelectorAll('.review-period-switch a'), a => a.textContent)") == ["今日规划", "日报", "周报", "月报"]
            assert evaluate("document.querySelector('.review-period-switch [aria-current=page]').textContent") == "日报"
            for kind, label in (("weekly", "周报"), ("monthly", "月报"), ("daily", "日报")):
                navigate("reviews/daily/2026-11-05", ".review-empty")
                click(f'.review-period-switch a[href^="#reviews/{kind}/"]')
                start = {"daily": "2026-11-05", "weekly": "2026-11-02", "monthly": "2026-11-01"}[kind]
                title = (f"{label} · 11 月 {2 if kind == 'weekly' else 1} 日 — 11 月 5 日"
                         if kind != "daily" else "日报 · 11月5日星期四")
                wait(f"document.querySelector('.page-header h1')?.textContent === {json.dumps(title)}")
                assert evaluate("document.querySelector('.review-period-switch a.active').textContent") == label
                assert evaluate("location.hash") == f"#reviews/{kind}/{start}"
                if kind != "daily":
                    click('.review-period-nav a:first-child')
                    wait(f"document.querySelector('.page-header h1')?.textContent !== {json.dumps(title)} && !!document.querySelector('.review-period-switch a.active')")
                    click('.review-period-nav a:nth-child(3)')
                    wait(f"document.querySelector('.page-header h1')?.textContent === {json.dumps(title)}")
                    assert evaluate("location.hash") == f"#reviews/{kind}/{start}"
            for kind, start, heading in (
                ("daily", "2026-10-20", "日历"),
                ("weekly", "2026-10-19", "周历"),
                ("monthly", "2026-10-01", "月历"),
            ):
                navigate("reviews/daily/2026-11-05", ".review-empty")
                click(f'.review-period-switch a[href^="#reviews/{kind}/"]')
                wait(f"document.querySelector('.review-period-switch a.active')?.textContent === {json.dumps({'daily': '日报', 'weekly': '周报', 'monthly': '月报'}[kind])}")
                wait("!!document.querySelector('[data-action=fr-calendar]:not(:disabled)')")
                layout = evaluate("JSON.stringify(document.querySelector('.review-main').getBoundingClientRect().toJSON())")
                click('[data-action=fr-calendar]')
                wait("!!document.querySelector('#review-period-picker:popover-open')")
                assert evaluate("JSON.stringify(document.querySelector('.review-main').getBoundingClientRect().toJSON())") == layout
                # Native light dismissal requires a real browser pointer sequence.
                point = evaluate("({x:innerWidth-2,y:innerHeight-2})")
                for event_type in ("mousePressed", "mouseReleased"):
                    command("Input.dispatchMouseEvent", {"type": event_type, **point, "button": "left", "clickCount": 1})
                wait("!document.querySelector('#review-period-picker')")
                assert evaluate("document.querySelector('[data-action=fr-calendar]').getAttribute('aria-expanded')") == "false"
                assert evaluate("JSON.stringify(document.querySelector('.review-main').getBoundingClientRect().toJSON())") == layout
                click('[data-action=fr-calendar]')
                command("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
                command("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
                wait("!document.querySelector('#review-period-picker')")
                click('[data-action=fr-calendar]')
                assert evaluate("document.querySelector('.review-calendar-heading h2').textContent") == heading
                assert evaluate("document.querySelector('[data-action=fr-calendar]').getAttribute('aria-expanded')") == "true"
                click('[data-action=fr-calendar-prev]')
                assert evaluate("document.querySelector('.review-calendar-navigation strong').textContent") == (
                    "2025 年" if kind == "monthly" else "2026 年 10 月"
                )
                click('[data-action=fr-calendar-next]')
                if kind != "monthly":
                    click('[data-action=fr-calendar-prev]')
                click(f'[data-action=fr-calendar-select][data-value="{start}"]')
                wait("!!document.querySelector('.review-prose') && !document.querySelector('#review-period-picker')")
                assert evaluate("location.hash") == f"#reviews/{kind}/{start}"
            command("Emulation.setDeviceMetricsOverride", {
                "width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True,
            })
            click('[data-action=fr-calendar]')
            assert evaluate("document.querySelectorAll('.review-month-grid button').length") == 12
            assert evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert evaluate("(() => { const r = document.querySelector('#review-period-picker').getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth && r.top >= 0 && r.bottom <= innerHeight; })()")
            click('[data-action=fr-calendar-close]')
            assert evaluate("!document.querySelector('#review-period-picker')")
            command("Emulation.clearDeviceMetricsOverride")
            click('.review-period-switch a[href^="#reviews/daily/"]')
            click('.review-period-nav a:last-child')
            wait("document.querySelector('.page-header h1')?.textContent === '日报 · 11月5日星期四'")
            command("Page.reload")
            wait("document.querySelector('.review-period-switch a.active')?.textContent === '日报'")
            navigate("home", 'a[href="#reviews"]')
            click('a[href="#reviews"]')
            wait("document.querySelector('.review-period-switch a.active')?.textContent === '日报'")
            command("Page.navigate", {"url": status["url"] + "/#reviews/daily/2026-10-20"})
            wait("!!document.querySelector('.review-prose')")
            assert evaluate("!document.querySelector('[data-form=fr-personal], [data-form=fr-note-create]')")
            assert evaluate("document.body.innerText.includes('今天散步时换了一条路')")
            assert evaluate("!document.querySelector('[data-action=fr-confirm], [data-form=fr-note-create]')")
            assert evaluate("document.querySelectorAll('.content-block').length") == 0
            assert evaluate(f"!!document.querySelector('a[href=\"#journal/{entries[0]['id']}\"]')")
            navigate("reviews/daily/2026-10-20/edit", "[data-form=fr-content-edit]")
            fill('[data-form=fr-content-edit] [name=content]', "# 我自己的理解\n\n一次尝试还不代表形成了习惯。")
            concurrent = service.reviews.listing("daily", "2026-10-20")["items"][0]
            current = service.reviews.detail(concurrent["id"])
            service.reviews.edit(current["id"], edit_body(current, "另一个页面修改的理解。"))
            submit("content-edit")
            wait("!document.querySelector('[role=alert]').hidden")
            assert "我自己的理解" in evaluate("document.querySelector('[data-form=fr-content-edit] [name=content]').value")
            click('[data-action=fr-reload]')
            wait("!!document.querySelector('[data-form=fr-content-edit]')")
            submit("content-edit")
            wait("!document.querySelector('[data-form=fr-content-edit]') && document.body.innerText.includes('我自己的理解')")
            assert evaluate("document.body.innerText.includes('我自己的理解')")
            command("Page.reload")
            wait("!!document.querySelector('.review-prose') && document.body.innerText.includes('我自己的理解')")
            navigate("reviews/daily/2026-10-20", "[data-action=fr-export]")
            command("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": str(tmp_path / "downloads")})
            click('.review-more-trigger')
            wait("!!document.querySelector('#review-more:popover-open')")
            click('[data-action=fr-export]')
            exported = tmp_path / "downloads" / "siada-daily-2026-10-20.md"
            deadline = time.monotonic() + 4
            while not exported.is_file():
                assert time.monotonic() < deadline
                time.sleep(0.02)
            assert "我自己的理解" in exported.read_text()
            assert "留给下一期" not in exported.read_text() and "上次留给这一期" not in exported.read_text()
            navigate("reviews/weekly/2026-10-19", ".review-prose")
            assert evaluate("document.body.innerText.includes('重要的一次尝试')")
            navigate("reviews/monthly/2026-10-01", ".review-prose")
            assert evaluate("document.body.innerText.includes('一个月积累的认识')")
            navigate(f"reviews/link/{entries[0]['id']}", "[data-form=fr-link]")
            weekly = service.reviews.listing("weekly", "2026-10-19")["items"][0]
            fill('[data-form=fr-link] [name=review_id]', str(weekly["id"]))
            submit("link")
            wait("!!document.querySelector('[data-form=fr-link-save]')")
            fill(f'[name="review-{current["id"]}"]', "")
            submit("link-save")
            wait(f"!!document.querySelector('a[href=\"#reviews/weekly/2026-10-19\"]')")
            assert service.journal.detail(entries[0]["id"])["review"]["id"] == weekly["id"]
            assert service.runtime.storage.list("goals") == []
            navigate("reviews/daily/2026-10-22", ".review-empty")
            assert evaluate("!document.querySelector('[data-action=fr-reload]')")
            assert evaluate("document.body.innerText.includes('本期还没有日报')")
            assert evaluate("!document.querySelector('[data-form=fr-note-edit], [data-form=fr-personal]')")
            assert service.reviews.listing("daily", "2026-10-22")["total"] == 0
    finally:
        if process:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        web.stop()


def test_today_plan_opens_from_reviews_and_links_to_scheduled_todos(tmp_path):
    if not Path("/Applications/Google Chrome.app").is_dir():
        pytest.skip("Chrome is required")
    service = ProactiveWebServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=service)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        url = status["url"]
        today = "2026-11-05"
        store = service.runtime.storage
        goal = store.create("goals", {"title": "准备发布 <v2>", "lifecycle": "active"})
        finished = store.create("goals", {"title": "手动完成的目标"})

        def versions(goal_id):
            return {("goals", goal_id): store.get("goals", goal_id)["row_version"]}

        def add_todo(title, day, position=0, goal_id=goal["id"]):
            return store.create("goal_progress", {
                "progress_type": "todo", "parent_id": goal_id, "title": title,
                "scheduled_date": day, "position": position,
            }, expected_versions=versions(goal_id))

        add_todo("明天再做", "2026-11-06")
        add_todo("昨天未完成", "2026-11-04")
        add_todo("尚未排期", None)
        add_todo("已完成目标下的待办", today, goal_id=finished["id"])
        service.goals.edit(finished["id"], GoalEdit(
            lifecycle="completed", expected_row_version=store.get("goals", finished["id"])["row_version"]))
        done = add_todo("已完成的待办", today)
        store.update("goal_progress", done["id"], {"status": "done"},
                     expected_row_version=done["row_version"], expected_versions=versions(goal["id"]))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.add_init_script("""
                const RealDate = Date;
                globalThis.Date = class extends RealDate {
                    constructor(...args) { super(...(args.length ? args : ['2026-11-05T12:00:00'])); }
                    static now() { return new RealDate('2026-11-05T12:00:00').getTime(); }
                };
            """)
            requested = []
            page.on("request", lambda request: requested.append(httpx.URL(request.url).path))
            page.goto(f"{url}/#reviews")
            plan = page.get_by_role("region", name="今日规划")
            expect(page.locator(".review-empty")).to_be_visible()
            expect(plan).to_have_count(0)
            assert "/api/daily-plan" not in requested
            requested.clear()
            desktop_nav = page.get_by_role("navigation", name="主导航", exact=True)
            expect(desktop_nav.get_by_role("link", name="今日规划")).to_have_count(0)
            review_nav = page.get_by_role("navigation", name="规划与回顾")
            expect(review_nav.get_by_role("link")).to_have_text(["今日规划", "日报", "周报", "月报"])
            review_nav.get_by_role("link", name="今日规划").click()
            expect(plan.get_by_text("今天暂无排期的待办。")).to_be_visible()
            expect(page.get_by_role("heading", level=1)).to_have_text("今日规划")
            assert page.url == f"{url}/#daily-plan"
            assert "/api/daily-plan" in requested
            assert not any(path.startswith("/api/reviews") for path in requested)
            expect(page.locator(".review-period-switch, .review-main")).to_have_count(0)

            second = add_todo("确认回滚方案", today, position=1)
            first = add_todo("核对发布清单", today)
            page.set_viewport_size({"width": 390, "height": 844})
            page.reload()
            expect(plan.get_by_role("link")).to_have_text([first["title"], second["title"]])
            expect(plan.locator("li p")).to_have_text(["这项待办已排期在今天，用于推进「准备发布 <v2>」。"] * 2)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            for todo in (first, second):
                plan.get_by_role("link", name=todo["title"]).click()
                expect(page.locator(".fg-todo-detail").get_by_role("heading", level=1)).to_have_text(todo["title"])
                assert page.url == f"{url}/#progress/{todo['id']}"
                page.go_back()
                expect(plan).to_be_visible()
            mobile_nav = page.get_by_role("navigation", name="移动端主导航")
            expect(mobile_nav.get_by_role("link", name="今日规划")).to_have_count(0)
            page.locator('[data-action="workspace-back"]:visible').first.click()
            expect(page.locator(".review-empty")).to_be_visible()
            expect(plan).to_have_count(0)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            if not review_nav.is_visible():
                page.get_by_role("button", name="展开回顾侧栏").click(timeout=3000)
            review_nav.get_by_role("link", name="今日规划").click()
            expect(plan.get_by_role("link")).to_have_count(2)

            page.set_viewport_size({"width": 1280, "height": 900})
            page.goto(f"{url}/?desktop=main#reviews")
            expect(page.locator(".review-empty")).to_be_visible()
            if not review_nav.is_visible():
                page.get_by_role("button", name="展开回顾侧栏").click(timeout=3000)
            review_nav.get_by_role("link", name="今日规划").click()
            expect(plan.get_by_role("link")).to_have_count(2)
            page.locator('[data-action="workspace-back"]:visible').first.click()
            expect(review_nav).to_be_visible()
            browser.close()
    finally:
        web.stop()