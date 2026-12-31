"""Studio rule configuration and execution on an isolated live API."""

import pytest
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
from vks_api.jobs import execute_job
from vks_api.knowledge_maintenance import request_run, save_rule
from vks_api.knowledge_maintenance_contracts import MaintenanceRuleWrite, MaintenanceRunRequest
from vks_api.knowledge_views import ViewWrite, save_view
from vks_api.models import Job, uid

from tests.documents.test_reference_core import install
from tests.interactive import test_materials
from tests.interactive.test_native_documents_browser import native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def mount_rule_component(page):
    """Exercise the retired editor in isolation. Studio no longer links to it."""
    page.route(
        "**/KnowledgeAutopilot.tsx*",
        lambda route: route.fulfill(
            content_type="application/javascript",
            body='export { KnowledgeMaintenance as KnowledgeAutopilot } from "./KnowledgeMaintenance.tsx";',
        ),
    )


def test_studio_maintenance_rule_edit_run_and_mobile_layout(materials, tmp_path, monkeypatch):
    web, service, _owner, _manager, projects = materials
    pid, aid = projects[0]
    fragment = f"#project={pid}&analysis={aid}&view=knowledge-workbench&knowledge_tab=maintenance"
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            mount_rule_component(page)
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


def open_maintenance(browser, url, pid, aid, width=390):
    page = browser.new_page(viewport={"width": width, "height": 844})
    mount_rule_component(page)
    page.goto(f"{url}/#project={pid}&analysis={aid}&view=knowledge-workbench&knowledge_tab=maintenance")
    page.get_by_label("密码", exact=True).fill("owner")
    page.get_by_role("button", name="打开交互工作台", exact=True).click()
    panel = page.get_by_role("region", name="自动维护", exact=True)
    return page, panel


def rule_fields(name):
    return {"name": name, "enabled": True, "trigger": "manual", "scope": {}, "actions": ["collect_evidence"]}


def test_rule_scope_picker_reaches_later_views_and_documents_and_enforces_target_limit(materials, tmp_path, monkeypatch):
    web, service, owner, manager, [(pid, aid), _] = materials
    files = {f"{n:02d}.md": f"# 范围文档{n:02d}\n\n合成正文。" for n in range(61)}
    install((service, owner, pid, aid, manager), files)
    for n in range(51):
        last_view = save_view(service, owner, pid, ViewWrite(
            name=f"维护视图{n:02d}", workspace={"analysis_set_id": aid}, definition={},
        ), uid())
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as pw,
        pw.chromium.launch(executable_path=chromium_path(pw), headless=True) as browser,
    ):
        page, panel = open_maintenance(browser, url, pid, aid)
        panel.get_by_role("button", name="新增规则").press("Enter")
        dialog = page.get_by_role("dialog", name="维护规则")
        dialog.get_by_label("规则名称").fill("维护后页范围")
        view = dialog.get_by_label("维护视图")
        expect(view.get_by_role("option", name="维护视图00", exact=False)).to_have_count(1)
        later = view.get_by_role("option", name="维护视图50", exact=False)
        expect(later).to_have_count(0)
        dialog.get_by_role("button", name="更多维护视图").press("Enter")
        expect(later).to_have_count(1)
        view.select_option(last_view["view_id"])
        dialog.get_by_text("目标文档（已选 0 份）").press("Enter")
        documents = dialog.locator("details").get_by_role("checkbox")
        expect(documents).to_have_count(60)
        for box in documents.all()[:20]:
            box.check()
        expect(documents.nth(20)).to_be_disabled()
        expect(dialog.get_by_text("最多可选 20 份目标文档。")).to_be_visible()
        documents.first.uncheck()
        dialog.get_by_role("button", name="更多目标文档").press("Enter")
        expect(documents).to_have_count(61)
        dialog.get_by_role("checkbox", name="范围文档60", exact=False).check()
        with page.expect_request(lambda req: req.method == "PUT" and req.url.endswith("/maintenance-rules")) as write:
            dialog.get_by_role("button", name="保存规则").press("Enter")
        expect(dialog).to_be_hidden()
        saved = write.value.post_data_json["scope"]
        assert saved["view_id"] == last_view["view_id"]
        assert len(saved["target_document_ids"]) == 20


def test_rule_editor_preserves_pinned_view_and_explains_action_dependencies(materials, tmp_path, monkeypatch):
    web, service, owner, _, [(pid, aid), _] = materials
    view_fields = {"name": "初版视图", "workspace": {"analysis_set_id": aid}, "definition": {}}
    first = save_view(service, owner, pid, ViewWrite(**view_fields), uid())
    fields = rule_fields("绑定旧版视图的规则")
    fields["scope"] = {"view_id": first["view_id"], "view_row_version": 1}
    save_rule(service, owner, pid, MaintenanceRuleWrite(**fields), uid())
    view_fields.update(name="当前新版视图", view_id=first["view_id"], row_version=1)
    save_view(service, owner, pid, ViewWrite(**view_fields), uid())
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as pw,
        pw.chromium.launch(executable_path=chromium_path(pw), headless=True) as browser,
    ):
        page, panel = open_maintenance(browser, url, pid, aid)
        panel.get_by_role("button", name="编辑规则").press("Enter")
        dialog = page.get_by_role("dialog", name="维护规则")
        view = dialog.get_by_label("维护视图")
        expect(view.get_by_role("option", name="当前新版视图", exact=False)).to_have_count(1)
        expect(view.locator("option:checked")).to_contain_text("第 1 版")
        view.select_option(first["view_id"])
        expect(view.locator("option:checked")).to_contain_text("第 2 版")
        save = dialog.get_by_role("button", name="保存规则")
        collect = dialog.get_by_role("checkbox", name="收集证据")
        dialog.get_by_role("checkbox", name="重新评估").check()
        collect.uncheck()
        expect(dialog.get_by_role("status")).to_contain_text("重新评估需要收集证据")
        expect(save).to_be_disabled()
        collect.check()
        expect(save).to_be_enabled()
        prepare = dialog.get_by_role("checkbox", name="准备文档变更")
        dialog.get_by_role("checkbox", name="确认本次处理的引用").check()
        expect(dialog.get_by_role("status")).to_contain_text("确认本次处理的引用需要先准备文档变更")
        prepare.check()
        dialog.get_by_label("运行方式").select_option("automatic")
        dialog.get_by_role("checkbox", name="保存知识版本").check()
        expect(dialog.get_by_role("status")).to_contain_text("保存知识版本需要先应用变更")
        dialog.get_by_role("checkbox", name="应用变更").check()
        prepare.uncheck()
        expect(dialog.get_by_role("status")).to_contain_text("应用变更需要先准备文档变更")
        expect(save).to_be_disabled()
        prepare.check()
        with page.expect_request(lambda req: req.method == "PUT" and req.url.endswith("/maintenance-rules")) as write:
            save.press("Enter")
        expect(dialog).to_be_hidden()
        assert write.value.post_data_json["scope"]["view_row_version"] == 2


def test_rule_target_search_enter_retries_failure_without_saving_or_showing_old_scope(materials, tmp_path, monkeypatch):
    web, service, owner, manager, [(pid, aid), _] = materials
    install((service, owner, pid, aid, manager), {"a.md": "# 开票资料\n\n甲。", "b.md": "# 退款资料\n\n乙。"})
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as pw,
        pw.chromium.launch(executable_path=chromium_path(pw), headless=True) as browser,
    ):
        page, panel = open_maintenance(browser, url, pid, aid)
        writes = []
        page.on("request", lambda req: writes.append(req) if req.method == "PUT" and req.url.endswith("maintenance-rules") else None)
        panel.get_by_role("button", name="新增规则").press("Enter")
        dialog = page.get_by_role("dialog", name="维护规则")
        dialog.get_by_label("规则名称").fill("按所选范围运行")
        dialog.get_by_text("目标文档（已选 0 份）").press("Enter")
        initial = dialog.get_by_role("checkbox", name="开票资料")
        expect(initial).to_be_visible()
        search = dialog.get_by_role("textbox", name="查找目标文档")
        search.fill("退款")
        page.route("**/knowledge/query", lambda route: route.fulfill(
            status=503, json={"error": {"message": "目标查询暂时不可用"}},
        ), times=1)
        search.press("Enter")
        expect(dialog).to_be_visible()
        expect(dialog.get_by_role("alert")).to_contain_text("目标查询暂时不可用")
        expect(initial).to_have_count(0)
        assert not writes
        dialog.get_by_role("button", name="查找", exact=True).press("Enter")
        refund = dialog.get_by_role("checkbox", name="退款资料")
        expect(refund).to_be_visible()
        expect(dialog.get_by_role("alert")).to_have_count(0)
        refund.check()
        dialog.get_by_role("button", name="保存规则").press("Enter")
        expect(dialog).to_be_hidden()
        assert len(writes) == 1
        assert len(writes[0].post_data_json["scope"]["target_document_ids"]) == 1


def test_late_rule_save_keeps_reopened_editor_and_unsaved_name(materials, tmp_path, monkeypatch):
    web, service, owner, _, [(pid, aid), _] = materials
    for name in ("甲规则", "乙规则"):
        save_rule(service, owner, pid, MaintenanceRuleWrite(**rule_fields(name)), uid())
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as pw,
        pw.chromium.launch(executable_path=chromium_path(pw), headless=True) as browser,
    ):
        page, panel = open_maintenance(browser, url, pid, aid, width=1440)
        dialog = page.get_by_role("dialog", name="维护规则")

        def rule(name):
            return panel.get_by_role("article").filter(has=page.get_by_text(name, exact=True))

        rule("甲规则").get_by_role("button", name="编辑规则").press("Enter")
        dialog.get_by_label("规则名称").fill("甲已更新")
        held = []

        def delay_write(route):
            if route.request.method == "PUT":
                held.append((route, route.fetch()))
                page.evaluate("window.vksDelayedMaintenanceResponseReady = true")
            else:
                route.continue_()

        page.route("**/maintenance-rules", delay_write)
        with page.expect_request(lambda req: req.method == "PUT" and req.url.endswith("/maintenance-rules")):
            dialog.get_by_role("button", name="保存规则").press("Enter")
        expect(dialog.get_by_label("规则名称")).to_be_disabled()
        expect(dialog.get_by_role("button", name="正在保存…")).to_be_disabled()
        expect(dialog.get_by_role("button", name="关闭")).to_be_enabled()
        page.keyboard.press("Escape")
        rule("乙规则").get_by_role("button", name="编辑规则").press("Enter")
        dialog.get_by_label("规则名称").fill("乙未保存的输入")
        page.wait_for_function("() => window.vksDelayedMaintenanceResponseReady === true")
        route, response = held.pop()
        route.fulfill(response=response)
        expect(page.locator(".maintenance-layout article strong").filter(has_text="甲已更新")).to_have_count(1)
        expect(dialog).to_be_visible()
        expect(dialog.get_by_label("规则名称")).to_have_value("乙未保存的输入")


def test_poll_and_delayed_start_preserve_older_history_and_active_selection(materials, tmp_path, monkeypatch):
    web, service, owner, _, [(pid, aid), _] = materials
    selection = test_materials.selected(service, owner, pid, aid)["selection_version"]
    fields = rule_fields("历史维护")
    rule = None
    for _ in range(21):
        if rule:
            fields.update(rule_id=rule["rule_id"], row_version=rule["row_version"])
        rule = save_rule(service, owner, pid, MaintenanceRuleWrite(**fields), uid())
        request_run(service, owner, pid, MaintenanceRunRequest(
            analysis_set_id=aid, expected_selection_version=selection,
            rule_id=rule["rule_id"], expected_rule_version=rule["row_version"],
        ), uid())
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as pw,
        pw.chromium.launch(executable_path=chromium_path(pw), headless=True) as browser,
    ):
        page, panel = open_maintenance(browser, url, pid, aid)
        history = panel.get_by_role("region", name="执行记录")
        rows = history.get_by_role("button", name="排队中 · 历史维护", exact=False)
        expect(rows).to_have_count(20)
        history.get_by_role("button", name="更早的记录").press("Enter")
        expect(rows).to_have_count(21)
        with page.expect_response(lambda res: "/maintenance-runs" in res.url and res.request.method == "GET"):
            pass
        expect(rows).to_have_count(21)
        held = []

        def delay_start(route):
            if route.request.method == "POST":
                held.append((route, route.fetch()))
                page.evaluate("window.vksDelayedMaintenanceResponseReady = true")
            else:
                route.continue_()

        page.route("**/maintenance-runs", delay_start)
        with page.expect_request(lambda req: req.method == "POST" and req.url.endswith("/maintenance-runs")):
            panel.get_by_role("button", name="运行一次").press("Enter")
        rows.last.press("Enter")
        details = history.get_by_role("article", name="运行详情")
        expect(details).to_contain_text("规则第 1 版")
        page.wait_for_function("() => window.vksDelayedMaintenanceResponseReady === true")
        route, response = held.pop()
        with page.expect_response(lambda res: "/maintenance-runs" in res.url and res.request.method == "GET"):
            route.fulfill(response=response)
        expect(details).to_contain_text("规则第 1 版")
        expect(rows.last).to_have_attribute("aria-pressed", "true")


def test_maintenance_rule_pages_and_saved_version_draft_shortcut(materials, tmp_path, monkeypatch):
    web, service, owner, manager, [(pid, aid), _] = materials
    for i in range(31):
        save_rule(service, owner, pid, MaintenanceRuleWrite.model_validate(rule_fields(f"分页规则 {i:02}")), uid())
    install((service, owner, pid, aid, manager), {"example.md": "# 分页测试文档\n\n用于切换工作草稿。"})
    release = manager.checkpoint(owner, pid, aid, "分页测试保存版", uid())
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as pw,
        pw.chromium.launch(executable_path=chromium_path(pw), headless=True) as browser,
    ):
        page, panel = open_maintenance(browser, url, pid, aid)
        rules = panel.get_by_role("region", name="规则", exact=True)
        expect(rules.get_by_text("分页规则 30", exact=True)).to_be_visible()
        rules.get_by_role("button", name="下一页").click()
        expect(rules.get_by_text("分页规则 00", exact=True)).to_be_visible()
        expect(rules.get_by_role("button", name="下一页")).to_be_disabled()
        rules.get_by_role("button", name="上一页").click()
        expect(rules.get_by_text("分页规则 30", exact=True)).to_be_visible()
        page.goto(f"{url}/#project={pid}&release={release['id']}&view=knowledge-workbench&knowledge_tab=directory")
        page.get_by_role("button", name="打开工作草稿").click()
        expect(page.get_by_role("button", name="打开工作草稿")).to_have_count(0)
        expect(page.get_by_role("navigation", name="知识管理分类")
               .get_by_role("button", name="资料同步")).to_have_attribute("aria-current", "page")
        page.wait_for_url(f"**analysis={aid}**")
        assert "release=" not in page.url


def test_issue_filter_and_exact_rule_shortcut(materials, tmp_path, monkeypatch):
    web, _, _, _, [(pid, aid), _] = materials
    records = [
        {"graph_release_id": uid(), "graph_key": key, "gap_key": f"{key}-review",
         "question": "数据更新时点", "missing_evidence": f"{key} 的更新时间需要核对。"}
        for key in ("payment", "invoice", "refund", "billing", "notice")
    ]
    records[0]["assessment"] = {"answerability": "conflicting", "validity": "current", "assessment_id": uid()}
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as pw,
        pw.chromium.launch(executable_path=chromium_path(pw), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        mount_rule_component(page)
        page.route("**/maintenance-issues?*", lambda route: route.fulfill(json={"data": records}))
        page.route("**/assessments/*", lambda route: route.fulfill(json={"data": {
            **records[0]["assessment"], "origin": "service_model", "evaluator_version": "1",
            "created_at": "2026-12-01T10:00:00Z", "reason": "两个来源记录了不同时间。", "quotes": [],
        }}))
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=knowledge-workbench&knowledge_tab=maintenance")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        panel = page.get_by_role("region", name="自动维护", exact=True)
        rows = panel.locator(".maintenance-issue")
        expect(rows).to_have_count(len(records))
        page.screenshot(path=tmp_path / "maintenance-list.png")
        panel.get_by_label("筛选本页判断").select_option("conflicting")
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text(["payment"])
        rows.locator("summary").press("Enter")
        rows.get_by_role("button", name="查看判断依据").click()
        detail = panel.get_by_role("article", name="判断依据")
        expect(detail).to_be_focused()
        expect(detail).to_contain_text("两个来源记录了不同时间。")
        detail.get_by_role("button", name="收起").click()
        expect(detail).to_be_hidden()
        panel.get_by_role("button", name="重置").click()
        panel.get_by_role("searchbox", name="搜索本页问题").fill("invoice")
        expect(rows).to_have_count(1)
        rows.locator("summary").press("Enter")
        expect(rows.get_by_text("invoice 的更新时间需要核对。", exact=True).last).to_be_visible()
        page.set_viewport_size({"width": 390, "height": 844})
        assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
        page.screenshot(path=tmp_path / "maintenance-narrow.png")
        rows.get_by_role("button", name="以此问题建规则").press("Enter")
        dialog = page.get_by_role("dialog", name="维护规则")
        expect(dialog.get_by_label("规则名称")).to_have_value("数据更新时点 · invoice")
        expect(dialog.get_by_label("启用规则")).not_to_be_checked()
        expect(dialog.get_by_label("图谱问题").locator("option:checked")).to_contain_text("invoice / invoice-review")
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
        page.route("**/maintenance-rules", lambda route: route.fulfill(json={"data": {}})
                   if route.request.method == "PUT" else route.continue_())
        with page.expect_request(lambda req: req.method == "PUT" and req.url.endswith("/maintenance-rules")) as write:
            dialog.get_by_role("button", name="保存规则").press("Enter")
        expect(dialog).to_be_hidden()
        draft = write.value.post_data_json
        assert not draft["enabled"] and draft["mode"] == "plan_only"
        assert draft["scope"] == {"target_document_ids": [], "graph_release_id": records[1]["graph_release_id"],
                                  "graph_key": "invoice", "gap_key": "invoice-review"}


def test_status_recovers_after_transient_gateway_failure(materials, tmp_path, monkeypatch):
    web, _, _, _, [(pid, aid), _] = materials
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as pw,
        pw.chromium.launch(executable_path=chromium_path(pw), headless=True) as browser,
    ):
        page = browser.new_page()
        page.route("**/knowledge/autopilot?**", lambda r: r.fulfill(
            status=503, json={"error": {"message": "网关暂不可用", "code": "VKS_DEPENDENCY_UNAVAILABLE"}}
        ), times=1)
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=knowledge-workbench&knowledge_tab=maintenance")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        panel = page.get_by_role("region", name="AI 知识维护")
        expect(panel.get_by_text("维护状态未知", exact=True)).to_be_visible(timeout=20000)
        expect(panel.get_by_text("尚无维护记录")).to_have_count(0)
        expect(panel.get_by_role("switch")).to_be_enabled(timeout=15000)
        expect(panel.get_by_role("alert")).to_have_count(0)


def test_ai_maintenance_without_rules(materials, tmp_path, monkeypatch):
    import re
    web, _, _, _, [(pid, aid), _] = materials
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as pw,
        pw.chromium.launch(executable_path=chromium_path(pw), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=knowledge-workbench&knowledge_tab=maintenance")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        panel = page.get_by_role("region", name="AI 知识维护")
        switch = panel.get_by_role("switch", name="自动维护")
        expect(switch).to_be_enabled(timeout=20000)
        expect(panel.get_by_text("新增规则")).to_have_count(0)
        expect(panel.get_by_text("旧版规则与记录")).to_have_count(0)
        switch.click()
        expect(switch).to_be_checked()
        task = panel.get_by_role("button", name=re.compile("正在维护.*1 条动态"))
        expect(task).to_have_attribute("aria-expanded", "false")
        task.click()
        expect(task).to_have_attribute("aria-expanded", "true")
        expect(panel.get_by_text("等待检查", exact=True)).to_be_visible()
        page.screenshot(path=tmp_path / "watch.png")
        for width in (1440, 768, 390):
            page.set_viewport_size({"width": width, "height": 844})
            assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
        panel.get_by_text("等待检查", exact=True).click()
        expect(panel.get_by_role("dialog")).to_be_visible()
        page.keyboard.press("Escape")
        switch.click()
        expect(switch).not_to_be_checked()
        page.screenshot(path=tmp_path / "phone.png")


def test_watch_surfaces_evidence_without_claiming_writes(materials, tmp_path, monkeypatch):
    web, _, _, _, [(pid, aid), _] = materials
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as pw,
        pw.chromium.launch(executable_path=chromium_path(pw), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 390, "height": 844})
        run = {
            "run_id": "first", "event_kind": "manual", "created_at": "2026-12-19T15:37:51Z",
            "state": "waiting_input", "assessment_ids": ["one", "two"], "new_revision_ids": [],
            "steps": [{"action": "assessment", "state": "completed", "assessment_id": key} for key in ("one", "two")],
        }
        def history(route):
            assert "compact=true" in route.request.url
            older = "before=first" in route.request.url
            route.fulfill(json={
                "enabled": False, "next_before": None if older else "first",
                "recent": [{**run, "run_id": "earlier", "prototype_title": "长标题" * 200}] if older else [run],
            })

        page.route("**/autopilot?*", history)

        requests = []
        page.route("**/maintenance-runs/first", lambda route: route.fulfill(json={
            **run, "steps": [*run["steps"], {"action": "review_statement", "state": "conflict",
                                            "code": "EVIDENCE_CONFLICT", "pack_id": "rules"}],
        }))
        page.route("**/evidence-packs/rules", lambda route: route.fulfill(json={"items": [
            {"quote": "押金须在" + period + "内退款。", "source": {
                "section_revision_id": str(i), "document_revision_id": str(i), "document_id": str(i),
                "source_scope": {"analysis_set_id": aid},
            }} for i, period in enumerate(("七日", "十五日"))
        ]}))

        def assessment(route):
            requests.append(route.request.url)
            key = route.request.url.split("/")[-1]
            route.fulfill(json={
                "assessment_id": key, "validity": "current", "subject": {"graph_key": key},
                "answerability": "answerable" if key == "one" else "insufficient",
                "reason": "押金处理已有核对依据" if key == "one" else "字段映射缺失",
                "quotes": [], "evidence_refs": [],
            })

        page.route("**/assessments/*", assessment)
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=knowledge-workbench&knowledge_tab=maintenance")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        row = page.locator(".watch-row")
        for phrase in ("本轮未写入", "沿用 2 项已有判断"):
            expect(row).to_contain_text(phrase)
        assert row.evaluate("el => el.scrollWidth <= el.clientWidth")
        page.get_by_role("button", name="下一页", exact=True).click()
        expect(row).to_contain_text("长标题")
        assert row.evaluate("el => el.scrollWidth <= el.clientWidth && el.offsetHeight < 160")
        page.get_by_role("button", name="上一页", exact=True).click()
        expect(row).not_to_contain_text("长标题")
        assert not requests
        row.click()
        for phrase in ("字段映射缺失", "有依据 1 项 · 依据不足 1 项", "押金处理已有核对依据",
                       "押金须在七日内退款", "押金须在十五日内退款"):
            expect(page.get_by_role("dialog")).to_contain_text(phrase)
        page.get_by_role("dialog").get_by_role("button", name="关闭").click()
        offsets = []

        def gaps(route):
            from urllib.parse import parse_qs, urlsplit
            params = parse_qs(urlsplit(route.request.url).query)
            assert params["limit"] == ["21"]
            offset = int(params["offset"][0])
            offsets.append(offset)
            route.fulfill(json=[
                {"graph_key": str(i), "gap_key": str(i), "question": f"问题 {i}", "missing_evidence": ""}
                for i in range(offset, 21)
            ])

        page.route("**/maintenance-issues?*", gaps)
        page.get_by_role("button", name="知识缺口", exact=True).click()
        expect(page.locator(".watch details")).to_have_count(20)
        assert offsets == [0]
        page.get_by_role("button", name="下一页", exact=True).click()
        expect(page.locator(".watch details")).to_have_count(1)
        expect(page.locator(".watch details")).to_contain_text("问题 20")
        assert offsets == [0, 20]


def test_maintenance_separates_citations_supplements_and_saved_lectures(materials, tmp_path, monkeypatch):
    web, _, _, _, [(pid, aid), _] = materials
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as pw,
        pw.chromium.launch(executable_path=chromium_path(pw), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 390, "height": 844})

        def record(*actions):
            return {
                "run_id": actions[0], "event_kind": "ai_continue", "created_at": "2026-12-19T15:37:51Z",
                "state": "completed", "assessment_ids": [], "new_revision_ids": [],
                "steps": [{"action": action, "state": "completed"} for action in actions],
            }

        page.route("**/autopilot?*", lambda route: route.fulfill(json={
            "enabled": True, "model_ready": True, "recent": [
                record("refresh_citation", "refresh_citation"),
                record("inspect_prototype", "supplement_binding"),
                record("save_explanation"),
            ],
        }))
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=knowledge-workbench&knowledge_tab=maintenance")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        rows = page.locator(".watch-row")
        expect(rows.nth(0)).to_contain_text("已复核并更新 2 条过期引用")
        expect(rows.nth(1)).to_contain_text("新增 1 条依据，保留有效关联")
        expect(rows.nth(1)).not_to_contain_text("已补充原型讲解")
        expect(rows.nth(2)).to_contain_text("已补充原型讲解")
        assert rows.evaluate_all("items => items.every(el => el.scrollWidth <= el.clientWidth)")


@pytest.mark.parametrize(("lectures", "summary"), [
    ({"remaining_lectures": 1}, "讲解 1 条"),
    ({"remaining_lectures": 13, "missing_lectures": 2, "pending_lectures": 8, "evidence_gap_lectures": 3},
     "讲解缺失 2 条、讲解待校验 8 条、讲解缺证 3 条"),
])
def test_grouped_tasks_load_activities_on_demand(materials, tmp_path, monkeypatch, lectures, summary):
    web, _, _, _, [(pid, aid), _] = materials
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as pw,
        pw.chromium.launch(executable_path=chromium_path(pw), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 390, "height": 844})
        requests = []

        def history(route):
            row = {"run_id": "last", "event_kind": "ai_continue", "created_at": "2026-12-19T15:37:51Z",
                   "state": "completed", "assessment_ids": [], "new_revision_ids": [], "steps": []}
            if "task_id=first" in route.request.url:
                requests.append(route.request.url)
                older = "before=last" in route.request.url
                row["steps"] = [{"action": "refresh_citation" if older else "save_explanation", "state": "completed"}]
                route.fulfill(json={"recent": [row], "next_before": None if older else "last"})
            else:
                assert "grouped=true" in route.request.url
                row["task"] = {"id": "first", "started": row["created_at"], "trigger": "manual",
                               "count": 37, "totals": {"refresh_citation": 17, "save_explanation": 33, "checked_bindings": 61, **lectures}}
                route.fulfill(json={"recent": [row]})

        page.route("**/autopilot?*", history)
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=knowledge-workbench&knowledge_tab=maintenance")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        task = page.locator(".watch-task > button")
        expect(task).to_contain_text("37 条动态")
        expect(task).to_contain_text("已复核 61 条关联 · 待处理 " + summary)
        expect(task).to_contain_text("更新引用 17 · 生成讲解 33")
        assert not requests and task.evaluate("el => el.scrollWidth <= el.clientWidth")
        task.click()
        expect(page.locator(".watch-activities")).to_contain_text("已补充原型讲解")
        page.get_by_role("button", name="较早动态").click()
        expect(page.locator(".watch-activities")).to_contain_text("已复核并更新 1 条过期引用")
        task.click()
        expect(page.locator(".watch-activities")).to_have_count(0)


def test_live_queue_estimate_and_wait_reason_fit_phone(materials, tmp_path, monkeypatch):
    web, _, _, _, projects = materials
    pid, aid = projects[0]
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as pw,
        pw.chromium.launch(executable_path=chromium_path(pw), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 390, "height": 844})
        totals = {"open_bindings": 5, "open_lectures": 2, "seconds_per_item": 12,
                  "wait_seconds": 17, "waiting_foreground": 1, "pending_snapshot": 1,
                  "document_tokens": 75, "dispatch_ms": 1300, "document_ms": 2450,
                  "pending_graph_sources": 2, "binding_tokens": 150, "lecture_tokens": 100, "unsaved_tokens": 50}
        row = {"run_id": "now", "event_kind": "ai_continue", "created_at": "2026-12-19T15:37:51Z",
               "state": "queued", "assessment_ids": [], "new_revision_ids": [], "steps": [],
               "task": {"id": "root", "started": "2026-12-19T15:35:51Z", "trigger": "manual",
                        "count": 7, "totals": totals}}
        page.route("**/autopilot?*", lambda route: route.fulfill(json={"recent": [row]}))
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=knowledge-workbench&knowledge_tab=maintenance")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        task = page.locator(".watch-task > button")
        expect(task).to_contain_text("待修复关联 5 条 · 已关联待讲解 2 条")
        expect(task).to_contain_text("平均 12 秒/项 · 关联和讲解预计还需 3 分钟")
        expect(task).to_contain_text("等待前台处理，约 17 秒后重试")
        expect(task).to_contain_text("已有草稿更新，待保存版本")
        expect(task).to_contain_text("图谱有 2 个问题待补依据")
        expect(task).to_contain_text("关联 150 · 讲解 100 Token · 其中未写入 50 Token")
        expect(task).to_contain_text("文档 75 Token")
        expect(task).to_contain_text("批间等待 1.3 秒")
        assert task.evaluate("el => el.scrollWidth <= el.clientWidth")
