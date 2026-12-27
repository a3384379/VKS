"""Studio property editing and saved-view navigation with the live catalog."""

from playwright.sync_api import expect, sync_playwright
from vks_api.models import uid
from vks_api.project_tools import ProjectTools

from tests.documents.test_reference_core import documents, install, write_doc
from tests.interactive import test_materials
from tests.interactive.test_native_documents_browser import native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_studio_library_updates_properties_and_reopens_saved_filter(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    workspace = (service, owner, pid, aid, manager)
    install(
        workspace,
        {
            "rule.md": "---\nmodule: 原文模块\n---\n# 退款规则\n\n参见原始准入条件。",
            "report.md": "# 日报\n\n其他文档。",
        },
    )
    token = service.create_token(
        owner,
        pid,
        {"name": "Property schema setup", "scopes": ["knowledge:read", "knowledge:edit"]},
    )["token"]
    schema_path = f"/api/v4/projects/{pid}/knowledge/schema"
    auth = {"Authorization": f"Bearer {token}"}
    schema = web.get(schema_path, params={"analysis_set_id": aid}, headers=auth).json()["data"]
    configured = web.put(
        schema_path,
        headers={**auth, "Idempotency-Key": uid()},
        json={
            "expected_schema_version": schema["schema_version"],
            "properties": [
                *schema["properties"],
                {
                    "property_id": "converted_number",
                    "key": "converted_number",
                    "label": "转换数值",
                    "type": "number",
                },
            ],
        },
    )
    assert configured.is_success, configured.text
    route = f"/#project={pid}&analysis={aid}&view=knowledge-workbench&knowledge_tab=library"
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.set_default_timeout(12000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
            page.route(
                "**/knowledge/schema?*",
                lambda request: request.fulfill(
                    status=503, json={"error": {"message": "资料属性暂时不可用"}},
                ),
                times=1,
            )
            initial_queries = []
            page.route("**/knowledge/query", lambda request: initial_queries.append(request), times=1)
            page.goto(url + route)
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            query = page.get_by_role("region", name="资料库查询")
            expect(query.get_by_role("alert")).to_contain_text("资料属性暂时不可用")
            with page.expect_request("**/knowledge/query"):
                query.get_by_role("button", name="重试", exact=True).click()
            search = query.get_by_role("textbox", name="搜索资料")
            search.fill("退款")
            search.press("Enter")
            table = page.get_by_role("region", name="结果列表")
            expect(table.get_by_role("button", name="退款规则", exact=False)).to_be_visible()
            assert len(initial_queries) == 1
            initial_queries[0].abort()
            expect(table.get_by_role("button", name="日报", exact=False)).to_have_count(0)
            query.get_by_role("button", name="清除筛选", exact=True).click()
            expect(table.get_by_role("button", name="日报", exact=False)).to_be_visible()
            table.get_by_role("button", name="退款规则", exact=False).click()
            context = page.get_by_role("complementary", name="所选资料")
            expect(context.get_by_text("来自原文", exact=True)).to_be_visible()
            context.get_by_role("button", name="修改业务模块", exact=True).click()
            context.get_by_role("textbox", name="业务模块").fill("人工付款")
            context.get_by_role("button", name="保存属性", exact=True).click()
            try:
                expect(context.get_by_text("人工付款", exact=True)).to_be_visible()
            except AssertionError as error:
                raise AssertionError(errors) from error
            expect(context.get_by_text("文档设置", exact=True)).to_be_visible()
            page.get_by_role("textbox", name="搜索资料").fill("退款")
            page.get_by_role("button", name="应用筛选", exact=True).click()
            expect(table.get_by_role("button", name="日报", exact=False)).to_have_count(0)
            page.get_by_role("button", name="保存为新视图", exact=True).click()
            modal = page.get_by_role("dialog", name="保存视图")
            modal.get_by_label("名称", exact=True).fill("退款资料及跨模块争议处理证据需要逐条核对的长名称筛选视图")
            modal.get_by_role("button", name="保存视图", exact=True).click()
            expect(modal).to_be_hidden()
            views = page.get_by_role("navigation", name="保存视图")
            views.get_by_role("button", name="全部资料", exact=True).click()
            expect(table.get_by_role("button", name="日报", exact=False)).to_be_visible()
            views.get_by_role("button", name="退款资料", exact=False).click()
            expect(table.get_by_role("button", name="退款规则", exact=False)).to_be_visible()
            expect(table.get_by_role("button", name="日报", exact=False)).to_have_count(0)
            views.get_by_role("button", name="全部资料", exact=True).click()
            table.get_by_role("checkbox", name="选择 退款规则 用于批量编辑", exact=True).check()
            table.get_by_role("checkbox", name="选择 日报 用于批量编辑", exact=True).check()
            page.get_by_role("button", name="批量编辑属性", exact=True).click()
            batch = page.get_by_role("dialog", name="批量编辑属性")
            batch.get_by_role("textbox", name="业务模块").fill("批量付款")
            batch.get_by_role("button", name="准备批量变更").click()
            expect(batch.get_by_role("heading", name="属性变更预览")).to_be_visible()
            expect(batch.get_by_text("人工付款（文档设置） → 批量付款", exact=True)).to_be_visible()
            expect(batch.get_by_text("未设置 → 批量付款", exact=True)).to_be_visible()
            batch.get_by_role("button", name="应用批量变更").click()
            receipt = batch.get_by_role("region", name="批量属性执行结果")
            try:
                expect(receipt.get_by_text("已提交", exact=True)).to_have_count(2)
            except AssertionError as error:
                raise AssertionError(
                    [errors, batch.aria_snapshot() if batch.count() else page.locator("body").aria_snapshot()]
                ) from error
            batch.get_by_role("button", name="刷新资料列表").click()
            expect(batch).to_be_hidden()
            expect(table.get_by_role("cell", name="批量付款", exact=True)).to_have_count(2)

            table.get_by_role("checkbox", name="选择 退款规则 用于批量编辑", exact=True).check()
            table.get_by_role("checkbox", name="选择 日报 用于批量编辑", exact=True).check()
            page.get_by_role("button", name="批量编辑属性", exact=True).click()
            batch.get_by_role("textbox", name="业务模块").fill("仅更新未冲突的文档")
            batch.get_by_role("button", name="准备批量变更").click()
            expect(batch.get_by_role("heading", name="属性变更预览")).to_be_visible()
            already_changed = documents(workspace)["日报"]
            ProjectTools(service).save_document(
                owner,
                pid,
                write_doc(workspace, already_changed, "# 日报\n\n第三方刚刚修改了正文。"),
                uid(),
            )
            batch.get_by_role("button", name="应用批量变更").click()
            expect(receipt.get_by_text("已提交", exact=True)).to_have_count(1)
            expect(receipt.get_by_text("有冲突", exact=True)).to_have_count(1)
            expect(receipt.get_by_text("需重新准备", exact=False)).to_be_visible()
            batch.get_by_role("button", name="刷新资料列表").click()
            expect(batch).to_be_hidden()
            expect(table.get_by_role("cell", name="仅更新未冲突的文档", exact=True)).to_have_count(1)
            table.get_by_role("checkbox", name="选择 退款规则 用于批量编辑", exact=True).check()
            page.get_by_role("button", name="批量编辑属性", exact=True).click()
            batch.get_by_label("目标属性", exact=True).select_option("converted_number")
            batch.get_by_label("批量属性操作", exact=True).select_option("convert")
            batch.get_by_label("来源属性", exact=True).select_option("prop_module")
            batch.get_by_role("button", name="准备批量变更").click()
            expect(batch.get_by_role("alert")).to_contain_text("来源值缺失或无法转换")
            expect(batch.get_by_role("alert")).to_contain_text("退款规则")
            expect(batch.get_by_role("button", name="应用批量变更")).to_have_count(0)
            batch.get_by_role("button", name="关闭对话框").click()
            views.get_by_role("button", name="退款资料", exact=False).click()
            table.get_by_role("button", name="退款规则", exact=False).press("Enter")
            expect(context).to_be_visible()
            for width in (1440, 736, 390):
                page.set_viewport_size({"width": width, "height": 844})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert query.evaluate("el => el.scrollWidth <= el.clientWidth"), width
                assert views.get_by_role("button", name="退款资料", exact=False).evaluate(
                    "el => el.scrollWidth <= el.clientWidth"
                ), width
            settings = views.get_by_role("button", name="属性设置", exact=True)
            settings.focus()
            page.keyboard.press("Enter")
            settings_dialog = page.get_by_role("dialog", name="属性设置")
            expect(settings_dialog).to_be_visible()
            assert settings_dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
            page.keyboard.press("Escape")
            expect(settings_dialog).to_be_hidden()
            expect(settings).to_be_focused()
        finally:
            browser.close()


def test_view_switch_keeps_editable_filter_and_display_columns_in_sync(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    install((service, owner, pid, aid, manager), {
        "a.md": "---\ntags: [甲]\n---\n# 第一份资料\n\n甲类。",
        "b.md": "---\ntags: [乙]\n---\n# 第二份资料\n\n乙类。",
    })
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=knowledge-workbench&knowledge_tab=library")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        query = page.get_by_role("region", name="资料库查询")
        query.get_by_text("条件、排序与显示列", exact=True).click()
        query.get_by_role("button", name="添加条件", exact=True).click()
        query.get_by_label("筛选字段", exact=True).select_option("property:prop_tags")
        tags = query.get_by_role("textbox", name="标签", exact=True)
        table = query.get_by_role("region", name="结果列表")
        for tag, name in (("甲", "甲类视图"), ("乙", "乙类视图")):
            tags.fill(tag + "，")
            expect(tags).to_have_value(tag + "，")
            query.get_by_role("button", name="保存为新视图", exact=True).click()
            dialog = page.get_by_role("dialog", name="保存视图")
            dialog.get_by_label("名称", exact=True).fill(name)
            dialog.get_by_role("button", name="保存视图", exact=True).click()
            expect(dialog).to_be_hidden()
            expect(table.get_by_role("rowheader")).to_have_count(1)
        views = page.get_by_role("navigation", name="保存视图")
        views.get_by_role("button", name="甲类视图").press("Enter")
        expect(table.get_by_role("rowheader")).to_contain_text("第一份资料")
        expect(tags).to_have_value("甲")
        views.get_by_role("button", name="乙类视图").press("Enter")
        expect(table.get_by_role("rowheader")).to_contain_text("第二份资料")
        expect(tags).to_have_value("乙")
        views.get_by_role("button", name="全部资料").press("Enter")
        module = query.get_by_role("checkbox", name="业务模块", exact=True)
        expect(module).to_have_count(1)
        expect(module).to_be_checked()
        expect(module.locator("..")).to_have_css("flex-direction", "row")
        module.uncheck()
        query.get_by_role("button", name="应用筛选").press("Enter")
        expect(table.get_by_role("columnheader", name="业务模块")).to_have_count(0)


def test_return_from_source_keeps_the_next_keyboard_selection(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    install((service, owner, pid, aid, manager), {"a.md": "# 第一份\n\n原文。", "b.md": "# 第二份\n\n原文。"})
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 390, "height": 844})
        catalogs = []
        page.on("request", lambda request: catalogs.append(request.url) if "/interactive/catalog?" in request.url else None)
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=knowledge-workbench&knowledge_tab=library")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        results = page.get_by_role("region", name="结果列表")
        selected = page.get_by_role("complementary", name="所选资料")
        results.get_by_role("button", name="第一份").press("Enter")
        assert not catalogs
        with page.expect_response(lambda response: "/interactive/catalog?" in response.url) as catalog:
            selected.get_by_role("button", name="打开原文").press("Enter")
        assert catalog.value.ok
        back = page.get_by_role("button", name="返回知识工作台")
        back.focus()
        # Release a slow frame only after the user focuses another result on the restored list.
        deferred = page.evaluate_handle("""() => {
            const frames = new Map();
            const request = window.requestAnimationFrame;
            const cancel = window.cancelAnimationFrame;
            let id = 0;
            window.requestAnimationFrame = callback => { frames.set(--id, callback); return id; };
            window.cancelAnimationFrame = frame => { if (!frames.delete(frame)) cancel(frame); };
            return () => {
                window.requestAnimationFrame = request;
                window.cancelAnimationFrame = cancel;
                for (const callback of frames.values()) callback(performance.now());
            };
        }""")
        page.keyboard.press("Enter")
        expect(results).to_be_visible()
        second = results.get_by_role("button", name="第二份")
        second.focus()
        deferred.evaluate("flush => flush()")
        deferred.dispose()
        expect(second).to_be_focused()
        page.keyboard.press("Enter")
        expect(selected.get_by_role("heading", name="第二份")).to_be_visible()
