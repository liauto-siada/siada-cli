"""Real shipped page, HTTP, SQLite and Chrome; replace only model boundaries."""

import asyncio
from unittest.mock import AsyncMock

import httpx
from playwright.sync_api import expect, sync_playwright

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig
from siada.services.proactive.models import ProactiveError
from tests.services.proactive.test_reviews import ready, saved, prose
from tests.services.proactive.test_review_summaries import write_generated_review


def test_manual_weekly_monthly_date_selection_overwrite_failure_and_mobile(tmp_path, monkeypatch):
    from siada.services.proactive import interactive_pages, production, production_references

    monkeypatch.setattr(interactive_pages, "decide_interactive_page",
                        AsyncMock(return_value={"should_update": False, "reason": "Plain text is sufficient."}))
    calls = []
    fail_next = False
    async def model(task, snapshot, database):
        nonlocal fail_next
        calls.append(snapshot)
        if fail_next:
            fail_next = False
            raise ProactiveError("invalid_review_output", "模型结果无效；原回顾已保留。")
        entry_id = snapshot["source_reviews"][0]["source_entry_ids"][0]
        await write_generated_review(database, snapshot,
            prose({"id": entry_id, "content": "从选定的回顾总结。"}, title=f"生成结果{len(calls)}"))
    monkeypatch.setattr(production, "run_production_agent", model)
    monkeypatch.setattr(production, "run_production_memory_agent", AsyncMock(return_value="Synthetic memory."))
    monkeypatch.setattr(production_references, "memory_references", lambda: {})
    service = ProactiveWebServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=service)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        async def seed():
            store = service.runtime.storage
            first = await service.runtime.call(ready, store, "第一天的经历", "2026-11-02")
            second = await service.runtime.call(ready, store, "第二天的经历", "2026-11-03")
            await service.runtime.call(saved, store, first, "daily", "2026-11-02")
            await service.runtime.call(saved, store, second, "daily", "2026-11-03")
        asyncio.run_coroutine_threadsafe(seed(), web._loop).result(5)
        url = status["url"]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(f"{url}/#reviews/daily/2026-11-02")
                expect(page.locator(".review-prose")).to_contain_text("第一天的经历")
                page.locator(".review-more-trigger").click()
                expect(page.get_by_role("button", name="重新生成日报", exact=True)).to_be_visible()
                page.goto(f"{url}/#reviews/weekly/2026-11-02")
                page.get_by_role("button", name="生成周报", exact=True).click()
                dialog = page.get_by_role("dialog")
                expect(dialog).to_be_visible()
                dialog.locator('input[name=date]').fill("2026-11-03")
                dialog.get_by_role("button", name="选择日报日期").click()
                dialog.locator('input[name=source_dates][value="2026-11-02"]').uncheck()
                dialog.get_by_role("button", name="生成周报", exact=True).click()
                expect(page.locator(".review-main")).to_contain_text("生成结果1")
                assert len(calls[0]["source_reviews"]) == 1
                assert calls[0]["source_reviews"][0]["start_date"] == "2026-11-03"
                old = httpx.get(f"{url}/api/reviews", params={"review_type": "weekly"}).json()["items"][0]
                page.locator(".review-more-trigger").click()
                page.get_by_role("button", name="重新生成周报", exact=True).click()
                dialog.get_by_role("button", name="选择日报日期").click()
                expect(dialog).to_contain_text("生成后会覆盖本期周报")
                fail_next = True
                dialog.get_by_role("button", name="生成周报并覆盖已有内容").click()
                expect(dialog).not_to_be_visible()
                expect(page.locator(".review-generation-status")).to_contain_text("原回顾已保留")
                assert "生成结果1" in httpx.get(f"{url}/api/reviews/{old['id']}").json()["content"]
                page.get_by_role("button", name="重试生成", exact=True).click()
                expect(page.locator(".review-main")).to_contain_text("生成结果3")
                assert httpx.get(f"{url}/api/reviews", params={"review_type": "weekly"}).json()["items"][0]["id"] == old["id"]
                page.set_viewport_size({"width": 390, "height": 844})
                page.goto(f"{url}/#reviews/monthly/2026-11-01")
                page.get_by_role("button", name="生成月报", exact=True).click()
                dialog.get_by_role("button", name="选择周报日期").click()
                expect(dialog.locator('input[name=source_dates][value="2026-11-02"]')).to_be_checked()
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                dialog.get_by_role("button", name="生成月报", exact=True).click()
                expect(page.locator(".review-main")).to_contain_text("生成结果4")
                assert calls[-1]["source_reviews"][0]["review_type"] == "weekly"
                assert not errors, errors
            finally:
                browser.close()
    finally:
        web.stop()


def test_processing_survives_short_http_timeout_navigation_and_reload(tmp_path, monkeypatch):
    from siada.services.proactive import interactive_pages, production, production_references

    release = asyncio.Event()
    calls = []
    async def model(task, snapshot, database):
        calls.append(snapshot)
        await release.wait()
        await write_generated_review(database, snapshot, "# 长任务生成完成")
    monkeypatch.setattr(production, "run_production_agent", model)
    monkeypatch.setattr(production, "run_production_memory_agent", AsyncMock(return_value="Synthetic memory."))
    monkeypatch.setattr(production_references, "memory_references", lambda: {})
    monkeypatch.setattr(interactive_pages, "decide_interactive_page",
                        AsyncMock(return_value={"should_update": False, "reason": "Plain text is sufficient."}))
    service = ProactiveWebServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=service)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        async def seed():
            entry = await service.runtime.call(ready, service.runtime.storage, "原日报", "2026-11-02")
            return await service.runtime.call(saved, service.runtime.storage, entry, "daily", "2026-11-02")
        old = asyncio.run_coroutine_threadsafe(seed(), web._loop).result(5)
        url = status["url"]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page(viewport={"width": 390, "height": 844})
                page.add_init_script("""
                    const originalTimeout = AbortSignal.timeout.bind(AbortSignal);
                    AbortSignal.timeout = (ms) => originalTimeout(ms === 45000 ? 500 : ms);
                """)
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(f"{url}/#reviews/daily/2026-11-02")
                page.locator(".review-more-trigger").click()
                page.get_by_role("button", name="重新生成日报", exact=True).click()
                dialog = page.get_by_role("dialog")
                expect(dialog).to_contain_text("1 条可用记录")
                assert dialog.locator('[data-form="fr-generation-date"]').count() == 0
                expect(dialog.get_by_role("button", name="关闭", exact=True)).to_have_text("")
                actions = dialog.locator(".dialog-actions")
                assert actions.evaluate("""row => {
                    const [cancel, submit] = [...row.children].map(button => button.getBoundingClientRect());
                    return cancel.top === submit.top && submit.left - cancel.right === 10
                        && Math.abs(row.getBoundingClientRect().right - submit.right) < 1;
                }""")
                expect(actions.get_by_role("button", name="取消")).to_have_css("height", "34px")
                expect(actions.locator("[type=submit]")).to_have_css("height", "34px")
                expect(dialog.locator("h2")).to_have_css("font-weight", "500")
                assert dialog.get_by_role("button", name="读取当天记录").count() == 0
                latest = httpx.get(f"{url}/api/reviews/{old['id']}").json()
                assert httpx.patch(f"{url}/api/reviews/{old['id']}", headers={"Origin": url}, json={
                    "expected_row_version": latest["row_version"],
                    "content": "# 提交前最新日报",
                    "source_entry_ids": latest["source_entry_ids"],
                }).status_code == 200
                reads = []
                page.on("request", lambda request: reads.append(request.url)
                        if request.method == "GET"
                        and request.url.endswith("/api/reviews/daily/by-date?date=2026-11-02") else None)
                dialog.get_by_role("button", name="生成日报并覆盖已有内容").click()
                expect(dialog).not_to_be_visible(timeout=1000)
                processing = page.locator(".review-generation-status")
                expect(processing).to_contain_text("正在生成")
                expect(page.locator(".review-prose")).to_contain_text("提交前最新日报")
                assert reads, "Submission must fetch the current review while the model is still blocked"
                expect(page.locator("#review-more [data-action=fr-generate]")).to_be_disabled()
                # The model remains blocked beyond the emulated write-request timeout.
                page.wait_for_timeout(750)
                expect(processing).to_contain_text("正在生成")
                assert page.get_by_text("signal timed out", exact=False).count() == 0
                page.goto(f"{url}/#journal")
                page.goto(f"{url}/#reviews/daily/2026-11-02")
                expect(processing).to_contain_text("正在生成")
                page.reload()
                expect(processing).to_contain_text("正在生成")
                assert len(calls) == 1
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                web._loop.call_soon_threadsafe(release.set)
                expect(page.locator(".review-prose")).to_contain_text("长任务生成完成", timeout=10000)
                expect(processing).to_contain_text("生成已完成")
                processing.get_by_role("button", name="关闭生成提示").press("Enter")
                expect(processing).to_be_hidden()
                page.locator(".review-more-trigger").click()
                expect(page.get_by_role("button", name="重新生成日报", exact=True)).to_be_enabled()
                web._loop.call_soon_threadsafe(release.clear)
                def lose_receipt(route):
                    assert route.fetch().status == 202
                    route.abort("failed")
                page.route("**/api/reviews/generation-runs", lose_receipt)
                page.get_by_role("button", name="重新生成日报", exact=True).click()
                expect(dialog).to_contain_text("1 条可用记录")
                dialog.get_by_role("button", name="生成日报并覆盖已有内容").click()
                expect(dialog).not_to_be_visible()
                expect(processing).to_contain_text("正在生成")
                assert len(calls) == 2
                web._loop.call_soon_threadsafe(release.set)
                expect(processing).to_contain_text("生成已完成", timeout=10000)
                expect(processing).to_be_hidden(timeout=5000)
                page.reload()
                expect(page.locator(".review-prose")).to_contain_text("长任务生成完成")
                expect(processing).to_be_hidden()
                assert len(calls) == 2
                assert not errors, errors
            finally:
                browser.close()
    finally:
        if web._loop:
            web._loop.call_soon_threadsafe(release.set)
        web.stop()


def test_manual_daily_date_selection_overwrite_retry_and_mobile(tmp_path, monkeypatch):
    from siada.services.proactive import interactive_pages, production, production_references

    allow_decision = asyncio.Event()

    async def decide(data):
        generate = data["after"].get("start_date") == "2026-11-05"
        if generate:
            await allow_decision.wait()
        return {"should_update": generate, "reason": "Synthetic decision."}

    monkeypatch.setattr(interactive_pages, "decide_interactive_page", decide)
    release_page = asyncio.Event()
    async def model_page(workspace, data):
        await release_page.wait()
        (workspace / "index.html").write_text(
            '<!doctype html><html><head><title>Review page</title></head>'
            '<body><h1>CLI 交互页面</h1></body></html>')
    monkeypatch.setattr(interactive_pages, "generate_interactive_page", model_page)
    calls = []
    fail_next = False
    async def model(task, snapshot, database):
        nonlocal fail_next
        if task.get("application_type") != "review":
            return
        calls.append(snapshot)
        if snapshot.get("cli_activity"):
            assert task["cli_activity"] == snapshot["cli_activity"]
            await write_generated_review(database, snapshot, "CLI 工作已整理")
            return
        if fail_next:
            fail_next = False
            raise ProactiveError("invalid_review_output", "模型结果无效；原回顾已保留。")
        await write_generated_review(database, snapshot,
            "\n\n".join(prose(entry, f"新日报{len(calls)}") for entry in snapshot["entries"]))
    monkeypatch.setattr(production, "run_production_agent", model)
    monkeypatch.setattr(production, "run_production_memory_agent", AsyncMock(return_value="Synthetic memory."))
    monkeypatch.setattr(production_references, "memory_references", lambda: {})
    service = ProactiveWebServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=service)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["business_ready"], status
        async def seed():
            store = service.runtime.storage
            first = await service.runtime.call(ready, store, "第一天原文", "2026-11-02")
            old = await service.runtime.call(saved, store, first, "daily", "2026-11-02")
            await service.runtime.call(ready, store, "第一天补记", "2026-11-02")
            await service.runtime.call(ready, store, "第二天原文", "2026-11-03")
            return old
        old = asyncio.run_coroutine_threadsafe(seed(), web._loop).result(5)
        url = status["url"]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(f"{url}/#reviews/daily/2026-11-02")
                page.locator(".review-more-trigger").click()
                page.get_by_role("button", name="重新生成日报", exact=True).click()
                dialog = page.get_by_role("dialog")
                expect(dialog).to_contain_text("2026-11-02")
                assert dialog.locator('input[name=date]').count() == 0
                expect(dialog).to_contain_text("2 条可用记录")
                expect(dialog).to_contain_text("包括手动修改的内容")
                fail_next = True
                dialog.get_by_role("button", name="生成日报并覆盖已有内容").click()
                expect(dialog).not_to_be_visible()
                expect(page.locator(".review-generation-status")).to_contain_text("原回顾已保留")
                assert httpx.get(f"{url}/api/reviews/{old['id']}").json()["content"] == old["content"]
                page.get_by_role("button", name="重试生成", exact=True).click()
                expect(page.locator(".review-prose")).to_contain_text("新日报2")
                expect(page.locator(".review-prose")).to_contain_text("第一天补记")
                result = httpx.get(f"{url}/api/reviews/{old['id']}").json()
                assert result["id"] == old["id"] and len(result["sources"]) == 2
                page.set_viewport_size({"width": 390, "height": 844})
                page.goto(f"{url}/#reviews/daily/2026-11-04")
                expect(page.locator(".review-empty")).to_contain_text("本期暂无可用于生成的随手记")
                expect(dialog).not_to_be_visible()
                page.goto(f"{url}/#reviews/daily/2026-11-03")
                page.get_by_role("button", name="展开回顾侧栏").click()
                calendar = page.locator("#review-period-picker")
                expect(calendar.get_by_role("button", name="2026-11-03", exact=True)).to_be_visible()
                page.get_by_role("button", name="折叠回顾侧栏").click()
                page.get_by_role("button", name="生成日报", exact=True).click()
                expect(dialog).to_contain_text("1 条可用记录")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                dialog.get_by_role("button", name="生成日报", exact=True).click()
                expect(page).to_have_url(f"{url}/#reviews/daily/2026-11-03")
                expect(page.locator(".review-prose")).to_contain_text("第二天原文")
                page.get_by_role("button", name="展开回顾侧栏").click()
                expect(calendar.get_by_role("button", name="2026-11-03，有日报", exact=True)).to_be_visible()
                detail = page.locator(".review-main").element_handle()
                requests = []
                page.on("request", lambda request: requests.append(request.url))
                with page.expect_response(lambda response: "/api/reviews/daily/dates?" in response.url) as dates:
                    calendar.get_by_role("button", name="上一个月").click()
                assert dates.value.ok
                expect(calendar.get_by_role("button", name="上一个月")).to_be_focused()
                assert detail.evaluate("(node) => node === document.querySelector('.review-main')")
                assert not any("/api/reviews/daily/by-date?" in url for url in requests)
                expect(page).to_have_url(f"{url}/#reviews/daily/2026-11-03")
                assert [snapshot["start_date"] for snapshot in calls] == ["2026-11-02", "2026-11-02", "2026-11-03"]
                page.get_by_role("button", name="折叠回顾侧栏").click()
                from siada.services.proactive import review_cli
                monkeypatch.setattr(review_cli, "cli_evidence", lambda home, day: {"sessions": ["整理工作"]})
                page.goto(f"{url}/#reviews/daily/2026-11-05")
                expect(page.locator(".review-empty")).to_contain_text("Siada CLI")
                page.get_by_role("button", name="生成日报", exact=True).click()
                expect(dialog).to_contain_text("Siada CLI 工作摘要")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                dialog.get_by_role("button", name="生成日报", exact=True).press("Enter")
                expect(page.locator(".review-prose")).to_contain_text("CLI 工作已整理")
                running = page.locator('.review-generation-status .review-notice[data-state="running"]')
                expect(page.locator(".review-generation-status")).to_be_hidden(timeout=6000)
                web._loop.call_soon_threadsafe(allow_decision.set)
                expect(running).to_contain_text("正在生成交互页面", timeout=8000)
                expect(page.locator(".review-prose")).to_contain_text("CLI 工作已整理")
                page.reload()
                expect(running).to_contain_text("正在生成交互页面")
                assert running.get_attribute("role") == "status"
                assert page.locator('.review-main > p[role="status"]').count() == 0
                web._loop.call_soon_threadsafe(release_page.set)
                expect(page.locator(".interactive-page-frame")).to_be_visible(timeout=10000)
                expect(page.locator(".review-generation-status")).to_contain_text("交互页面已更新")
                expect(page.locator(".review-generation-status")).to_be_hidden()
                web._loop.call_soon_threadsafe(release_page.clear)
                page.get_by_role("button", name="重新生成交互页面", exact=True).click()
                expect(running).to_contain_text("正在生成交互页面")
                web._loop.call_soon_threadsafe(release_page.set)
                expect(page.locator(".review-generation-status")).to_contain_text("交互页面已更新")
                expect(page.locator(".review-generation-status")).to_be_hidden()
                assert not errors, errors
            finally:
                browser.close()
    finally:
        web.stop()