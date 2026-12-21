import json

from playwright.sync_api import expect, sync_playwright

from tests.interactive import test_materials
from tests.interactive.test_native_documents import source_handbook
from tests.interactive.test_native_documents_browser import login, native_studio, studio_menu_action
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_resident_pairing_stays_separate_from_browser_grants(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    item = test_materials.stage(service, owner, manager, pid, aid, "documents", source_handbook(), filename="book.html")
    test_materials.activate(service, owner, manager, pid, aid, [item])
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as pw,
        pw.chromium.launch(executable_path=chromium_path(pw), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        login(page, url, pid, aid)
        studio_menu_action(page, "知识工作台").click()
        page.get_by_role("button", name="资料同步").click()
        panel = page.get_by_role("region", name="资料同步", exact=True)
        panel.get_by_text("添加来源").click()
        panel.get_by_label("来源名称").fill("Windows 资料")
        panel.get_by_label("检查方式").select_option("daily")
        panel.get_by_text("保存来源").click()
        panel.get_by_text("自动同步", exact=True).click()
        panel.locator("summary").filter(has_text="Windows 常驻采集").click()
        panel.get_by_label("Windows 来源文件名").fill("book.html")
        page.once("dialog", lambda d: d.accept())
        panel.get_by_role("button", name="生成配对信息").click()
        field = panel.get_by_label("Windows 配对信息")
        expect(field).to_be_visible()
        info = json.loads(field.input_value())
        assert info["label"] == "book.html" and info["kind"] == "handbook" and info["token"].startswith("vks_device_")
        assert not page.evaluate(
            "token=>JSON.stringify(localStorage).includes(token)||JSON.stringify(sessionStorage).includes(token)",
            info["token"],
        )
        panel.get_by_role("button", name="完成", exact=True).click()
        expect(field).to_have_count(0)
        expect(panel.get_by_text("book.html · 等待 Windows 客户端连接")).to_be_visible()
        expect(panel.get_by_role("heading", name="Windows 常驻采集")).to_be_visible()
        expect(panel.get_by_role("button", name="选择 HTML 手册")).to_have_count(0)
        expect(panel.get_by_label("检查方式")).to_have_value("daily")
        panel.get_by_role("button", name="暂停", exact=True).click()
        expect(panel.get_by_role("button", name="恢复", exact=True)).to_be_visible()
