"""Retired library routes preserve project data and open unified management."""
from playwright.sync_api import expect, sync_playwright
from vks_api.knowledge_views import ViewWrite, save_view

from tests.documents.test_reference_core import install
from tests.interactive import test_materials
from tests.interactive.test_native_documents_browser import login, native_studio, studio_menu_action
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_unified_management_and_old_library_links(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    install((service, owner, pid, aid, manager), {"guide.md": "# 退款规则\n\n原始准入条件。"})
    save_view(service, owner, pid, ViewWrite(name="原文筛选", definition={"query": "退款规则"}), "save-browser-view")
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.set_default_timeout(8000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        login(page, url, pid, aid)
        entry = studio_menu_action(page, "知识管理")
        menu = page.get_by_role("navigation", name="项目工作区")
        for old in ("图谱管理", "知识工作台", "关联管理"):
            expect(menu.get_by_role("button", name=old, exact=True)).to_have_count(0)
        maintenance_requests = []
        page.on("request", lambda req: maintenance_requests.append(req.url) if "/knowledge/autopilot?" in req.url else None)
        page.route("**/materials/sync?**", lambda route: route.fulfill(json={
            "sources": [{"state": {"pending": 2, "conflicts": 1}}],
        }))
        entry.click()
        nav = page.get_by_role("navigation", name="知识管理分类")
        tabs = ["原型关联", "图谱管理", "自动维护", "资料同步"]
        expect(nav.get_by_role("button")).to_have_text(tabs)
        maintenance = nav.get_by_role("button", name="自动维护")
        expect(maintenance.locator("small")).to_have_count(0)
        expect(nav.get_by_role("button", name="资料同步")).to_have_attribute("aria-description", "待同步 2 · 冲突 1")
        assert not maintenance_requests
        page.unroute("**/materials/sync?**")
        for name in tabs:
            tab = nav.get_by_role("button", name=name, exact=True)
            tab.click()
            expect(tab).to_have_attribute("aria-current", "page")
        expect(page.get_by_role("region", name="资料同步", exact=True)).to_be_visible()
        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=knowledge-workbench&knowledge_tab=library")
        expect(nav.get_by_role("button", name="自动维护")).to_have_attribute("aria-current", "page")
        expect(page.get_by_role("heading", name="AI 知识维护")).to_be_visible()
        expect(page.get_by_role("region", name="资料库查询")).to_have_count(0)
        expect(page.get_by_text("自动维护已关闭", exact=True)).to_be_visible()
        expect(maintenance.locator("small")).to_have_count(0)
        assert nav.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        page.get_by_role("button", name="搜索知识", exact=True).click()
        expect(page.get_by_label("检索视图").locator("option", has_text="原文筛选")).to_have_count(1)
        assert not errors
