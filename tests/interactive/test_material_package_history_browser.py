"""Verify linked package history and keyboard recovery in a live Studio session."""

from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import expect, sync_playwright
from vks_api.versioning.service import VersionService

from tests.interactive import test_materials as fixture
from tests.interactive.test_native_documents_browser import native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = fixture.materials


def test_linked_package_history_read_compare_restore_and_recycle(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    original = "# Package guide\n\n## Original clause\n\nOriginal rules for package A."
    a = fixture.stage(service, owner, manager, pid, aid, "documents", original,
                      filename="a.md", name="Document pack A")
    b = fixture.stage(service, owner, manager, pid, aid, "documents", "# Outside the package\n\nUntouched guide.",
                      filename="b.md", name="Document pack B")
    fixture.activate(service, owner, manager, pid, aid, [a, b])
    versions = VersionService(service)
    initial = versions.context(owner, pid)
    old_name = versions.save_named(owner, pid, {"name": "Named original"}, initial["workspace_generation"], "name-original")
    document = next(doc for doc in fixture.selected(service, owner, pid, aid)["documents"] if doc["path"] == "a.md")
    current = versions.save_document(owner, pid, document["id"], {
        "analysis_set_id": aid, "base_revision_id": document["revision_id"],
        "markdown": original.replace("Original rules", "Changed rules"), "locked_section_ids": [],
    }, "1", initial["workspace_generation"], "change-chapter")["commit"]
    seen = []

    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 390, "height": 900})
        page.on("request", lambda request: seen.append(urlsplit(request.url).path))
        origin = url + "/#" + urlencode({"project": pid, "analysis": aid, "view": "materials"})
        page.goto(origin)
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        row = page.get_by_role("row").filter(has_text="Document pack A")
        if not row.count():
            expect(page.get_by_text("Document pack A", exact=True)).to_be_visible()
            row = page.get_by_role("row").filter(has_text="Document pack A")
        button = row.get_by_role("button", name="查看历史 Document pack A", exact=True)
        expect(button).to_be_visible()
        button.click()
        expect(page.get_by_role("heading", name="Document pack A", exact=True)).to_be_visible()
        assert parse_qs(urlsplit(page.url).fragment)["history_object"] == [a["package_id"]]
        page.reload()
        expect(page.get_by_role("heading", name="Document pack A", exact=True)).to_be_visible()

        timeline = page.get_by_role("table", name="历史版本列表")
        timeline.get_by_role("button", name="记录 #1", exact=False).click()
        page.get_by_role("button", name="与当前比较", exact=False).click()
        expect(page.get_by_text("比较范围 · Document pack A", exact=True)).to_be_visible()
        changes = page.get_by_role("table", name="变化对象")
        row = changes.get_by_role("button", name="Original clause", exact=False)
        expect(row).to_be_visible()
        assert not any(path.endswith("/excerpt") for path in seen)
        row.click()
        expect(page.get_by_text("− Original rules for package A.", exact=False)).to_be_visible()
        expect(page.get_by_text("+ Changed rules for package A.", exact=False)).to_be_visible()

        page.get_by_role("tab", name="历史版本").click()
        timeline.get_by_role("button", name="记录 #1", exact=False).click()
        page.get_by_role("button", name="查看这一版本", exact=True).click()
        expect(page.get_by_text("Original rules for package A.", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Outside the package", exact=True)).to_have_count(0)
        opener = page.get_by_role("button", name="恢复此资料包", exact=True)
        opener.click()
        dialog = page.get_by_role("dialog", name="恢复此资料包")
        expect(dialog.get_by_role("heading", name="恢复此资料包")).to_be_focused()
        expect(dialog.get_by_role("button", name="确认恢复")).to_be_enabled()
        for width in (1280, 1024, 390):
            page.set_viewport_size({"width": width, "height": 900})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"), width
            assert dialog.bounding_box()["width"] <= width
        page.keyboard.press("Tab")
        cancel = dialog.get_by_role("button", name="取消", exact=True)
        confirm = dialog.get_by_role("button", name="确认恢复", exact=True)
        expect(cancel).to_be_focused()
        page.keyboard.press("Shift+Tab")
        expect(confirm).to_be_focused()
        page.keyboard.press("Tab")
        expect(cancel).to_be_focused()
        page.keyboard.press("Escape")
        expect(opener).to_be_focused()
        assert versions.context(owner, pid)["commit_id"] == current["commit_id"]
        opener.click()
        dialog.get_by_role("button", name="确认恢复").click()
        expect(page.get_by_text("工作区已恢复，历史记录已保留。")).to_be_visible()
        restored = versions.context(owner, pid)
        assert restored["workspace_generation"] == current["workspace_generation"] + 1
        assert versions.document(owner, pid, document["id"], commit_id=restored["commit_id"])["markdown"] == original

        page.get_by_role("button", name="返回原页面", exact=True).click()
        expect(page.get_by_role("heading", name="资料管理", exact=True)).to_be_visible()
        assert parse_qs(urlsplit(page.url).fragment) == parse_qs(urlsplit(origin).fragment)
        expect(button).to_be_focused()
        page.goto(url + "/#" + urlencode({"project": pid, "analysis": aid, "view": "versions",
                                        "selected_release": old_name["release_id"]}))
        menu = page.locator(".version-more")
        menu.get_by_text("更多操作").click()
        menu.get_by_role("button", name="移入版本回收站", exact=True).click()
        page.get_by_role("button", name="确认移除版本", exact=True).click()
        page.get_by_role("button", name="版本回收站", exact=True).click()
        recycle = page.get_by_role("dialog", name="版本回收站", exact=True)
        expect(recycle.get_by_text("Named original", exact=True)).to_be_visible()
        recycle.get_by_role("button", name="还原版本").click()
        expect(recycle.get_by_text("没有已移除的命名版本。")).to_be_visible()
