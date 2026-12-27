"""Navigate from the self-guide's synthetic service desk to knowledge and back."""

from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from vks_api.interactive import InteractiveBinding, InteractiveKnowledgeService
from vks_api.models import uid

from tests.interactive import test_materials
from tests.interactive.test_native_documents_browser import native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_desk_markers_and_recent_entries_keep_the_same_prototype(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    desk = Path(__file__).resolve().parents[2] / "docs/vks-self-guide/prototype/desk.html"
    package = test_materials.stage(service, owner, manager, pid, aid, "prototype", desk.read_bytes(), name="星桥园区服务台")
    entries = [
        ("amend", "收据更正", "先登记原收据号与更正原因，再按付款流水核对。"),
        ("visit", "访客预约", "登记访客代号、到访时间和区域，由接待组确认。"),
        ("check", "付款核对", "登记本次需要核对的付款流水号和对应的原收据号，交给财务核对。"),
    ]
    guide = "# 服务台工单指南\n\n" + "\n\n".join(f"## {title}\n\n{text}" for _, title, text in entries)
    document = test_materials.stage(service, owner, manager, pid, aid, "documents", guide)
    test_materials.activate(service, owner, manager, pid, aid, [package, document])
    knowledge = InteractiveKnowledgeService(service)
    catalog = test_materials.selected(service, owner, pid, aid)
    doc = knowledge.document(owner, pid, catalog["documents"][0]["revision_id"], aid)
    for control, title, text in entries:
        section = next(section for section in doc["sections"] if section["name"] == title)
        binding = InteractiveBinding(
            analysis_set_id=aid,
            package_id=package["artifact_id"],
            target={"route": "/", "frame_path": [], "selector": "#" + control,
                    "label": title, "state": "", "open_steps": []},
            point={"title": title + "办理规则", "summary": text},
            section_revision_ids=[section["revision_id"]],
        )
        knowledge.save(owner, pid, binding, str(test_materials.selected(service, owner, pid, aid)["selection_version"]), uid())

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 920})
            page.add_init_script("if(window.top === window) localStorage.setItem('vks.studio.auto-associate','off')")
            page.goto(url + f"/#project={pid}&analysis={aid}&view=prototype")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            original = page.frame_locator('iframe[title="原 HTML 原型"]').frame_locator("#material")
            search = original.locator("#search")
            expect(search).to_be_visible(timeout=30000)
            nav = page.get_by_role("navigation", name="项目工作区", exact=True)
            page.get_by_role("button", name="查看知识", exact=True).click()
            markers = page.locator(".vks-marker")
            expect(markers).to_have_count(3)
            page.screenshot(path=str(tmp_path / "desk.png"))
            markers.nth(2).click()
            expect(page.get_by_role("complementary", name="知识助手")).to_contain_text(entries[2][2])
            expect(original.locator("#editor")).not_to_be_visible()
            page.screenshot(path=str(tmp_path / "desk-knowledge.png"))
            page.get_by_role("button", name="操作原型", exact=True).click()
            search.press("Control+k")
            dialog = page.get_by_role("dialog", name="检索知识")
            expect(dialog.get_by_role("searchbox")).to_be_focused()
            dialog.get_by_role("button", name="本页控件").click()
            dialog.get_by_role("searchbox").fill("访客")
            dialog.get_by_role("button", name="访客预约 访客预约办理规则").click()
            expect(page.get_by_role("complementary", name="知识助手")).to_contain_text(entries[1][2])
            expect(original.locator("#editor")).not_to_be_visible()
            page.get_by_role("button", name="收起助手面板", exact=True).click()
            search.fill("XB-1042")
            nav.get_by_role("button", name="知识文档", exact=True).click()
            page.get_by_role("region", name="手册阅读总览").get_by_role("button", name="开始阅读").click()
            expect(page.get_by_role("heading", name="服务台工单指南", exact=True)).to_be_visible()
            nav.get_by_role("button", name="工作台", exact=True).click()
            dashboard = page.get_by_role("region", name="项目工作台")
            expect(dashboard).to_contain_text("最近访问 · 知识文档")
            expect(dashboard).to_contain_text("最近访问 · 交互原型")
            expect(dashboard).to_contain_text("当前项目还没有任务记录")
            page.screenshot(path=str(tmp_path / "desk-dashboard.png"))
            for width in (390, 320):
                page.set_viewport_size({"width": width, "height": 844})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            dashboard.get_by_role("button", name="星桥园区服务台").click()
            expect(search).to_have_value("XB-1042")
            expect(original.locator("tbody tr")).to_have_count(1)
        finally:
            browser.close()


def test_saved_prototype_opens_its_sources_and_search_results(materials, tmp_path, monkeypatch):
    from vks_api.versioning.service import VersionService

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    package, _ = test_materials.install(service, owner, manager, pid, aid)
    test_materials.bind(service, owner, pid, aid, package)
    versions = VersionService(service)
    generation = versions.context(owner, pid)["workspace_generation"]
    saved = versions.save_named(owner, pid, {"name": "收费项手册"}, generation, uid())
    later = test_materials.stage(service, owner, manager, pid, aid, "documents", "# 新版")
    test_materials.activate(service, owner, manager, pid, aid, [later], entire=True)

    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1440, "height": 920})
        page.goto(url + f"/#project={pid}&release={saved['release_id']}&view=prototype")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        page.get_by_role("button", name="查看知识", exact=True).click()
        page.locator(".vks-marker").click()
        panel = page.get_by_role("complementary", name="知识助手")
        panel.locator(".source-disclosure > summary").click()
        panel.locator(".citation").first.click()
        preview = page.get_by_role("dialog", name="引用原文预览")
        expect(preview).to_contain_text("新增收费项需要填写名称")
        preview.get_by_role("button", name="返回", exact=True).click()
        page.get_by_role("button", name="操作原型", exact=True).click()
        page.get_by_role("button", name="搜索知识", exact=True).click()
        search = page.get_by_role("dialog", name="检索知识")
        search.get_by_role("searchbox").fill("新增收费项需要填写名称")
        search.get_by_role("button", name="检索", exact=True).click()
        search.locator(".reference-item-title").first.click()
        expect(page.get_by_text("新增收费项需要填写名称。", exact=True).first).to_be_visible()
        assert f"release={saved['release_id']}" in page.url


def test_dashboard_stalled_catalog_does_not_block_cards_or_graph_counts(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    document = test_materials.stage(service, owner, manager, pid, aid, "documents", "# 指南\n\n一份资料。")
    test_materials.activate(service, owner, manager, pid, aid, [document])
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        try:
            page = browser.new_page()
            pending, overviews = [], []
            page.route("**/interactive/catalog?*", lambda route: pending.append(route))
            page.on("request", lambda req: overviews.append(req.url) if "/gaps/overview?" in req.url else None)
            page.goto(url + f"/#project={pid}&analysis={aid}&view=dashboard")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            dashboard = page.get_by_role("region", name="项目工作台")
            expect(dashboard.locator(".dashboard-cards")).to_be_visible()
            expect(dashboard).to_contain_text("0 张图谱")
            assert len(pending) == 1
            pending.pop().continue_()
            expect(dashboard).to_contain_text("1 篇文档")
            assert len(overviews) == 1
        finally:
            browser.close()
