"""Desktop and mobile Studio uses real workbench routes and keyboard controls."""

from playwright.sync_api import expect, sync_playwright

from tests.documents.test_reference_core import install
from tests.interactive.test_materials import materials  # noqa: F401
from tests.interactive.test_native_documents_browser import login, native_studio
from tests.ui.test_frontend_browser import chromium_path


def test_library_and_evidence_usable_with_keyboard_and_mobile(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    install((service, owner, pid, aid, manager), {
        "intake.md": "---\nmodule: 开票\n---\n# 开票申请\n\ninvoiceworkbench 提交开票。\n\n[规则](rules.md#保存规则)\n",
        "rules.md": "# 保存规则\n\n保存七日。\n",
    })
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser:
            page = browser.new_page(viewport={"width": 1440, "height": 960})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            login(page, url, pid, aid)
            page.get_by_role("button", name="知识工作台", exact=True).click()
            library = page.get_by_role("region", name="资料库查询")
            expect(library.get_by_role("heading", name="资料库", exact=True)).to_be_visible()
            library.get_by_role("textbox", name="搜索资料").fill("开票申请")
            library.get_by_role("textbox", name="搜索资料").press("Enter")
            expect(library.get_by_role("button", name="开票申请")).to_be_visible()
            expect(library.get_by_role("button", name="保存规则")).to_have_count(0)

            library.get_by_role("button", name="保存为新视图").click()
            dialog = page.get_by_role("dialog", name="保存视图")
            dialog.get_by_label("名称").fill("开票资料视图")
            dialog.get_by_role("button", name="保存视图", exact=True).click()
            expect(dialog).to_have_count(0)
            expect(page.get_by_role("navigation", name="保存视图").get_by_role("button", name="开票资料视图")).to_be_visible()

            panel_nav = page.get_by_role("navigation", name="知识工作台功能")
            panel_nav.get_by_role("button", name="证据检索").click()
            page.get_by_label("需要查找什么依据").fill("invoiceworkbench")
            page.get_by_label("引用深度").select_option("3")
            page.get_by_label("需要查找什么依据").press("Enter")
            result = page.get_by_label("检索结果")
            expect(result.get_by_role("heading", name="保存规则")).to_be_visible()
            expect(result.get_by_text("1 跳引用路径")).to_be_visible()
            result.get_by_text("1 跳引用路径").press("Enter")
            expect(result.get_by_text("显式引用")).to_be_visible()
            page.get_by_role("button", name="收集证据包").click()
            expect(page.get_by_role("heading", name="证据包 · 2 条原文")).to_be_visible()
            for width in (1440, 736, 390):
                page.set_viewport_size({"width": width, "height": 900})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                expect(page.get_by_label("需要查找什么依据")).to_be_visible()
                assert page.locator(".ke-page").evaluate("(element) => element.scrollWidth <= element.clientWidth")
            source = result.get_by_role("article").filter(
                has=page.get_by_role("heading", name="保存规则", exact=True),
            ).get_by_role("button", name="打开原文")
            source.press("Enter")
            expect(page.locator(".document-reader")).to_contain_text("保存七日。")
            page.get_by_role("button", name="返回证据检索").click()
            expect(page.get_by_role("heading", name="证据检索")).to_be_visible()
            expect(page.get_by_label("需要查找什么依据")).to_have_value("invoiceworkbench")
            expect(page.get_by_role("heading", name="证据包 · 2 条原文")).to_be_visible()
            expect(source).to_be_focused()
            assert not errors
