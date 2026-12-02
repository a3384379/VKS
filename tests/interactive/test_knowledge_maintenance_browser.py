"""Studio rule configuration and execution on an isolated live API."""

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
from vks_api.jobs import execute_job
from vks_api.models import Job

from tests.interactive import test_materials
from tests.interactive.test_native_documents_browser import native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_studio_maintenance_rule_edit_run_and_mobile_layout(materials, tmp_path, monkeypatch):
    web, service, _owner, _manager, projects = materials
    pid, aid = projects[0]
    fragment = f"#project={pid}&analysis={aid}&view=knowledge-workbench&knowledge_tab=maintenance"
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.set_default_timeout(12_000)
            start_requests = []
            page.on("request", lambda request: start_requests.append(request) if
                request.method == "POST" and request.url.endswith("/maintenance-runs") else None)
            page.goto(url + "/" + fragment)
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            panel = page.get_by_role("region", name="自动维护", exact=True)
            expect(panel.get_by_text("当前范围没有可读的已记录问题。")).to_be_visible()
            panel.get_by_role("button", name="新增规则", exact=True).click()
            dialog = page.get_by_role("dialog", name="维护规则")
            dialog.get_by_label("规则名称").fill("维护浏览器检查")
            dialog.get_by_label("触发事件").select_option("manual")
            dialog.get_by_label("启用规则").check()
            dialog.get_by_role("button", name="保存规则").click()
            expect(dialog).to_be_hidden()
            expect(panel.get_by_text("维护浏览器检查", exact=True)).to_be_visible()
            panel.get_by_role("button", name="编辑规则").click()
            dialog.get_by_label("规则名称").fill("更新浏览器检查")
            dialog.get_by_role("button", name="保存规则").click()
            expect(panel.get_by_text("更新浏览器检查", exact=True)).to_be_visible()
            panel.get_by_role("button", name="运行一次").evaluate("button => { button.click(); button.click(); }")
            expect(panel.get_by_role("button", name="排队中 · 更新浏览器检查", exact=False)).to_be_visible()
            assert len(start_requests) == 1
            with service.db() as s:
                job_id = s.scalar(select(Job.id).where(Job.kind == "knowledge_maintenance_run"))
            execute_job(service, job_id)
            waiting = panel.get_by_role("button", name="等待依据 · 更新浏览器检查", exact=False)
            expect(waiting).to_be_visible()
            waiting.click()
            expect(panel.get_by_role("article", name="运行详情")).to_contain_text("当前范围没有可读的已记录问题")
            for width in (1440, 736, 390):
                page.set_viewport_size({"width": width, "height": 844})
                expect(panel).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
            panel.get_by_role("button", name="暂停", exact=True).click()
            expect(panel.get_by_text("手动运行 · 已暂停", exact=False)).to_be_visible()
            add_rule = panel.get_by_role("button", name="新增规则", exact=True)
            add_rule.focus()
            page.keyboard.press("Enter")
            expect(dialog.get_by_label("规则名称")).to_be_focused()
            assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
            page.keyboard.press("Escape")
            expect(dialog).to_be_hidden()
            expect(add_rule).to_be_focused()
        finally:
            browser.close()
