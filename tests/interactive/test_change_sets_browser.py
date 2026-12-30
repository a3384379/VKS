"""Maintenance history fixture with real change-set, revision and recovery APIs."""

import pytest
from playwright.sync_api import expect, sync_playwright
from vks_api.document_change_sets import ChangeSetService
from vks_api.project_tools import ProjectTools

from tests.documents.test_change_sets import _apply, _scope, _version, _write
from tests.documents.test_reference_core import documents, install, write_doc
from tests.interactive import test_materials
from tests.interactive.test_native_documents_browser import native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


@pytest.mark.parametrize("scenario", ["restore", "lost_receipt", "conflict"])
def test_maintenance_change_details_and_recovery(materials, tmp_path, monkeypatch, scenario):
    conflict = scenario == "conflict"
    web, service, actor, manager, projects = materials
    pid, aid = projects[0]
    work = service, actor, pid, aid, manager
    install(work, {"rule.md": "# 规则\n\n旧规则"})
    changes = ChangeSetService(service)
    write = _write(work, documents(work)["规则"], "# 规则\n\n维护更新")
    plan = changes.prepare(actor, pid, _scope(work, [write]), "prepare")
    result = changes.apply(actor, pid, plan["change_set_id"], _apply(plan), "apply")
    if conflict:
        edit = write_doc(work, documents(work)["规则"], "# 规则\n\n后续修改")
        ProjectTools(service).save_document(actor, pid, edit, "outside")
    run = {
        "run_id": "00000000-0000-4000-8000-000000000001", "state": "completed", "event_kind": "manual",
        "steps": [], "assessment_ids": [], "created_at": "2026-01-01T00:00:00Z",
        "change_set_id": plan["change_set_id"], "new_revision_ids": result["receipts"][0]["new_revision_ids"],
    }
    status = {"enabled": False, "version": 1, "selection_version": _version(work), "model_ready": False, "recent": [run]}
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1280 if conflict else 390, "height": 900})
        page.set_default_timeout(12000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/knowledge/autopilot?**", lambda route: route.fulfill(json=status))
        page.route("**/knowledge/maintenance-runs/*", lambda route: route.fulfill(json=run))
        tab = "maintenance" if conflict else "changes"
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=knowledge-workbench&knowledge_tab={tab}")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        nav = page.get_by_role("navigation", name="知识管理分类")
        expect(nav.get_by_role("button")).to_have_text(["原型关联", "图谱管理", "自动维护", "资料同步"])
        page.locator(".watch-row").first.click()
        page.get_by_role("button", name="查看变更与撤回").click()
        panel = page.get_by_role("region", name="维护变更详情")
        expect(panel.get_by_role("region", name="修改前")).to_contain_text("旧规则")
        expect(panel.get_by_role("region", name="计划正文")).to_contain_text("维护更新")
        expect(panel.locator("textarea")).to_have_count(0)
        expect(panel.get_by_role("button", name="提交变更")).to_have_count(0)
        panel.get_by_role("button", name="生成恢复计划").click()
        if conflict:
            panel.get_by_role("button", name="比较恢复目标").click()
            expect(panel.get_by_role("region", name="当前正文")).to_contain_text("后续修改")
            expect(panel.get_by_role("region", name="恢复目标")).to_contain_text("旧规则")
        else:
            expect(panel.get_by_role("region", name="计划正文")).to_contain_text("旧规则")
            if scenario == "lost_receipt":
                def lose_receipt(route):
                    assert route.fetch().ok
                    route.abort("connectionclosed")

                page.route("**/knowledge/change-sets/*/apply", lose_receipt, times=1)
            panel.get_by_role("button", name="提交变更").click()
            expect(panel.get_by_role("list", name="提交组与回执")).to_contain_text("已提交")
            expect(panel.get_by_role("button", name="生成恢复计划")).to_have_count(0)
        panel.get_by_role("button", name="返回自动维护").click()
        expect(page.locator(".watch-row").first).to_be_visible()
        assert not errors
    doc = documents(work)["规则"]
    assert service.get_document(actor, doc["entity_id"], doc["entity_revision_id"])["markdown"].strip() == (
        "# 规则\n\n后续修改" if conflict else "# 规则\n\n旧规则"
    )
