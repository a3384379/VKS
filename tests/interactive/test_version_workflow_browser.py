"""Walk through the version workbench without assembling version URLs by hand."""

import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright
from vks_api.versioning.service import VersionService

from tests.interactive import test_materials
from tests.interactive.test_native_documents_browser import native_studio, studio_menu_action
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_version_workbench_history_naming_comparison_and_restore(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    book = test_materials.stage(service, owner, manager, pid, aid, "documents", "# 开票规则\n\n旧版收费条款。")
    prototype = test_materials.stage(
        service, owner, manager, pid, aid, "prototype", "<h1>开票入口</h1>", name="开票原型",
    )
    test_materials.activate(service, owner, manager, pid, aid, [book, prototype])
    document = test_materials.selected(service, owner, pid, aid)["documents"][0]
    versions = VersionService(service)
    original = versions.save_named(owner, pid, {"name": "收费规则确认版"}, 0, "browser-original")
    head = versions.save_document(owner, pid, document["id"], {
        "analysis_set_id": aid,
        "base_revision_id": document["revision_id"],
        "markdown": "# 开票规则\n\n修改后的收费条款。",
    }, "1", original.get("workspace_generation", 1), "browser-next")["commit"]

    dest = os.getenv("VKS_VERSION_WORKFLOW_SCREENSHOTS")
    out = Path(dest) if dest else None
    if out:
        out.mkdir(parents=True, exist_ok=True)

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser:
            page = browser.new_page(viewport={"width": 1440, "height": 960})
            page.goto(url + f"/#project={pid}&analysis={aid}&view=documents")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            storage_requests = []
            page.on("request", lambda request: storage_requests.append(request.url)
                    if "/storage/summary" in request.url or "/api/v5/backups" in request.url else None)
            studio_menu_action(page, "版本管理").click()
            tabs = page.get_by_role("tablist", name="版本管理分类")
            history = tabs.get_by_role("tab", name="历史版本", exact=True)
            expect(history).to_have_attribute("aria-selected", "true")
            types = page.get_by_role("group", name="资料类型", exact=True)
            docs = types.get_by_role("button", name="文档", exact=False)
            protos = types.get_by_role("button", name="原型", exact=False)
            expect(docs).to_contain_text("工作区 1 篇")
            expect(protos).to_contain_text("工作区 1 个包")
            if out:
                page.screenshot(path=out / "vks-version-history.png", animations="disabled")

            protos.click()
            expect(protos).to_have_attribute("aria-pressed", "true")
            expect(page.get_by_role("heading", name="原型历史", exact=True)).to_be_visible()
            docs.click()
            expect(page.get_by_role("heading", name="文档历史", exact=True)).to_be_visible()
            assert not storage_requests
            history.press("ArrowRight")
            changes = tabs.get_by_role("tab", name="最近变更", exact=True)
            expect(changes).to_be_focused()
            expect(changes).to_have_attribute("aria-selected", "true")
            expect(page.get_by_text("自「收费规则确认版」以来", exact=True)).to_be_visible()
            for width in (1440, 1024, 736, 390, 320):
                page.set_viewport_size({"width": width, "height": 960})
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), width
            page.set_viewport_size({"width": 390, "height": 960})
            if out:
                mobile = browser.new_page(
                    viewport={"width": 390, "height": 844}, storage_state=page.context.storage_state(),
                )
                mobile.goto(page.url)
                expect(mobile.get_by_text("自「收费规则确认版」以来", exact=True)).to_be_visible()
                expect(mobile.get_by_role("navigation", name="项目工作区")).to_have_count(1)
                expect(mobile.get_by_role("button", name="打开完整对比", exact=True).first).to_be_visible()
                mobile.screenshot(path=out / "vks-version-recent-mobile.png", animations="disabled")
                mobile.close()
            page.get_by_role("button", name="打开完整对比", exact=True).first.click()
            compared = parse_qs(urlsplit(page.url).fragment)
            assert compared["from_release"] == [original["release_id"]]
            assert compared["to_commit"] == [head["commit_id"]]
            expect(tabs.get_by_role("tab", name="版本对比", exact=True)).to_have_attribute("aria-selected", "true")

            page.get_by_role("button", name="命名当前版本", exact=True).click()
            naming = page.get_by_role("dialog", name="命名当前版本")
            naming.get_by_label("版本名称").fill("第二次验收命名版")
            naming.get_by_role("button", name="保存名称", exact=True).click()
            expect(page.get_by_text("版本已命名。", exact=True)).to_be_visible()
            page.get_by_label("搜索版本名称").fill("收费规则确认版")
            page.get_by_role("button", name="搜索", exact=True).click()
            records = page.get_by_role("region", name="版本记录列表")
            records.get_by_role("button", name="收费规则确认版", exact=False).click()
            page.get_by_role("button", name="恢复到工作区", exact=True).click()
            restore = page.get_by_role("dialog", name="恢复到工作区")
            expect(restore.get_by_text("整个项目的资料状态", exact=True)).to_be_visible()
            expect(restore.get_by_text("恢复会写入一条新记录。此后的历史仍然保留。", exact=True)).to_be_visible()
            if out:
                page.screenshot(path=out / "vks-version-restore-mobile.png", animations="disabled")
            restore.get_by_role("button", name="确认恢复", exact=True).click()
            expect(page.get_by_text("工作区已恢复，历史记录已保留。", exact=True)).to_be_visible(timeout=12000)
            page.get_by_role("button", name="打开恢复后的内容", exact=True).click()
            expect(page.get_by_text("旧版收费条款。", exact=True)).to_be_visible()
            expect(page.get_by_text("修改后的收费条款。", exact=True)).to_have_count(0)
            assert len([item for item in versions.history(owner, pid)["items"] if item.get("release_id")]) == 2
