import asyncio
import re
from unittest.mock import AsyncMock
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig
from tests.fixtures.compaction_images import synthetic_images


def test_direct_import_opens_original_and_preserves_draft(tmp_path, monkeypatch, synthetic_images):
    playwright = pytest.importorskip("playwright.sync_api")
    services = ProactiveWebServices(tmp_path / "data")
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path / "data", services=services)
    monkeypatch.setattr("siada.services.proactive.production.run_production_memory_agent", AsyncMock(return_value=""))
    monkeypatch.setattr("siada.services.proactive.production_references.memory_references", lambda: {})
    web.start()
    try:
        url = web.wait_for_listener()["url"]
        async def configure():
            services.production.agent = AsyncMock(return_value={})
            services.journal.model = AsyncMock(side_effect=lambda stage, *args, **kwargs: {
                "deciding": {"needsQuestion": False}, "time": {"occurred_time": None},
                "summary": {"content": "整理结果\n\n![更新的说明](attachment:0)", "occurred_time": None},
            }[stage])
        asyncio.run_coroutine_threadsafe(configure(), web._loop).result(3)
        folder = tmp_path / "export"
        (folder / "notes").mkdir(parents=True)
        (folder / "assets").mkdir()
        (folder / "assets/图 表.png").write_bytes(synthetic_images["flat"].read_bytes())
        (folder / "notes/a.md").write_text(
            "# 图文\n![第一处](../assets/图%20表.png)\n\n![[图 表.png]]\n\n"
            '<img src="../assets/图%20表.png" alt="第三处">\n\n'
            "![第四处][fig]\n\n[fig]: ../assets/图%20表.png\n\n"
            "`![第一处](../assets/图%20表.png)`\n\n![[missing.png]]", encoding="utf8")
        (folder / "other.md").write_text(
            "# Plain\n\n[toc]\n\n## Day one\n### TODO\n\n- [ ] first\n\n- [x] done\n\n"
            "## Day two\n### TODO\n\n- [ ]\n\n- ordinary\n\n```\na < b\n[toc]\n```", encoding="utf8")
        archive = tmp_path / "export.zip"
        with ZipFile(archive, "w", ZIP_DEFLATED) as bundle:
            for file in folder.rglob("*"):
                if file.is_file():
                    bundle.write(file, file.relative_to(folder))
        with playwright.sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(channel="chrome")
            except playwright.Error as exc:
                pytest.skip(f"Chrome unavailable: {exc}")
            page = browser.new_page()
            page.add_init_script("""(() => {
              const fetch = window.fetch;
              window.fetch = function(path, options) {
                if (path === '/api/entries/with-images') {
                  window.uploadStatus = document.querySelector('[data-import-status]')?.textContent;
                }
                if (/^\\/api\\/entries\\/\\d+$/.test(path)) {
                  window.cachedPreviewImages = document.querySelectorAll(
                    '.journal-entry-panel article.card .journal-inline-image').length;
                }
                return fetch.call(this, path, options);
              };
            })();""")
            page.set_default_timeout(5000)
            page.goto(url + "/#journal")
            editor = page.locator('[data-capture-editor][contenteditable="true"]')
            editor.fill("草稿")
            playwright.expect(page.locator("#journal-capture")).to_have_attribute("maxlength", "32000")
            playwright.expect(page.locator("#journal-capture")).to_have_value("草稿")
            for file in (archive, folder, folder / "other.md"):
                with page.expect_file_chooser() as opened:
                    page.get_by_role("button", name="导入 Markdown 文件夹" if file.is_dir() else "导入 Markdown 文档").click()
                assert not page.locator("#dialog").is_visible()
                opened.value.set_files(file)
                with_images = file.suffix != ".md"
                if with_images:
                    page.locator("#dialog select").select_option(label="notes/a.md")
                    page.get_by_role("button", name="继续", exact=True).click()
                page.wait_for_url(re.compile(r"#journal/\d+"))
                if file == archive:
                    assert page.evaluate("window.uploadStatus") == "正在保存文档和 1 张配图…"
                page.reload()
                playwright.expect(page.locator(".note-page")).to_be_visible()
                playwright.expect(page.get_by_text("导入原文", exact=True)).to_have_count(0)
                images = page.locator("[data-note-preview] .journal-inline-image")
                playwright.expect(images).to_have_count(4 if with_images else 0)
                if with_images:
                    assert len(set(images.evaluate_all("nodes => nodes.map(n => n.src)"))) == 1
                    assert images.evaluate_all("nodes => nodes.map(n => n.alt)") == ["第一处", "图 表.png", "第三处", "第四处"]
                    playwright.expect(page.locator("[data-note-preview] code")).to_have_text("![第一处](../assets/图%20表.png)")
                    images.first.evaluate("img => img.decode()")
                    images.first.click()
                    preview = page.get_by_role("dialog", name="图片预览")
                    playwright.expect(preview.locator("img")).to_have_attribute("src", images.first.evaluate("img => img.src"))
                    preview.get_by_role("button", name="关闭图片预览").click()
                    playwright.expect(preview).to_have_count(0)
                else:
                    body = page.locator("[data-note-preview]")
                    tasks = body.locator('li:has(input[type="checkbox"])')
                    playwright.expect(tasks).to_have_count(3)
                    for item in tasks.all():
                        playwright.expect(item).to_have_css("list-style-type", "none")
                    playwright.expect(tasks.nth(1).locator("input")).to_be_checked()
                    playwright.expect(body.locator("pre code")).to_have_text("a < b\n[toc]")
                    playwright.expect(body.locator("pre")).to_have_css("border-top-style", "solid")
                    body.get_by_role("navigation", name="目录").get_by_role("button", name="TODO").last.click()
                    playwright.expect(body.get_by_role("heading", name="TODO").last).to_be_focused()
                entry_id = page.url.rsplit("/", 1)[-1]
                page.goto(url + "/#journal")
                playwright.expect(page.locator("#journal-capture")).to_have_value("草稿")
                if with_images:
                    card = page.locator(f'[data-entry-id="{entry_id}"]')
                    playwright.expect(card.locator('img[alt="第一处"]:visible')).to_have_count(1)
                    playwright.expect(card.locator(".journal-images img")).to_have_count(0)
                    if file == archive:
                        card.locator("[data-card-link]").evaluate("link => link.click()")
                        playwright.expect(page.locator(".note-page")).to_be_visible()
                        assert page.evaluate("window.cachedPreviewImages") == 4
                        page.goto(url + "/#journal")
            monkeypatch.setattr("siada.services.proactive.business_services.journal.get_conf_value",
                                lambda key, default: True if key == "journal.followup_before_save" else default)
            services.journal.model = AsyncMock(side_effect=lambda phase, *args, **kwargs: {
                "deciding": {"needsQuestion": True}, "question": {"question": "请补充发生时间"},
                "summary": {"content": "已整理", "occurred_time": None}, "time": {"occurred_time": None},
            }[phase])
            with page.expect_file_chooser() as selected:
                page.get_by_role("button", name="导入 Markdown 文档").click()
            with page.expect_response(lambda r: r.url.endswith("/api/entries") and r.request.method == "POST") as posted:
                selected.value.set_files(folder / "other.md")
            assert posted.value.json()["entry"]["record_type"] == "raw"
            assert "runId" not in posted.value.json()
            services.journal.model.assert_not_awaited()
            page.wait_for_url(re.compile(r"#journal/\d+"))
            playwright.expect(page.locator(".note-page")).to_be_visible()
            browser.close()
    finally:
        web.stop()