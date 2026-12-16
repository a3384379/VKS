"""Exercise keyboard detail, project fences and reloadable catalog links in Studio."""

from urllib.parse import urlencode

from playwright.sync_api import expect, sync_playwright

from tests.interactive import test_materials
from tests.interactive.test_native_documents_browser import native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_keyboard_and_reload_in_integration_center(materials, tmp_path, monkeypatch):
    web, _, _, _, projects = materials
    [pid, aid], [other, _] = projects
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright))
        try:
            page = browser.new_page(viewport={"width": 1020, "height": 800})
            page.goto(url + "/#" + urlencode({"project": pid, "analysis": aid, "view": "integrations"}))
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            expect(page.get_by_role("heading", name="接入中心", exact=True)).to_be_visible()
            page.get_by_role("button", name="外部客户端", exact=True).click()
            expect(page.get_by_text("暂无客户端活动", exact=True)).to_be_visible()
            expect(page.get_by_text("登记客户端", exact=True)).to_have_count(0)
            page.get_by_role("button", name="工具目录", exact=True).click()
            entry = page.get_by_role("combobox", name="接入入口")
            expect(entry).to_be_enabled(timeout=30000)
            expect(entry).to_have_value("")
            cards = page.locator(".integration-tool-card")
            expect(cards).to_have_count(8)
            expect(cards.first).to_contain_text("检索知识")
            assert cards.nth(2).bounding_box()["y"] == cards.first.bounding_box()["y"]
            page.get_by_role("button", name="下一页", exact=True).click()
            expect(cards.first).not_to_contain_text("检索知识")
            entry.select_option("requirements-readonly")
            page.get_by_label("操作类型").select_option("read")
            search = page.get_by_role("searchbox", name="搜索工具名或中文用途")
            search.fill("读取文档")
            tool = page.get_by_role("link", name="读取文档 · get_workspace_document", exact=True)
            tool.focus()
            tool.press("Enter")
            detail = page.get_by_role("article", name="读取文档")
            expect(detail.get_by_text("max_chars", exact=True)).to_be_visible()
            heading = detail.get_by_role("heading", name="读取文档", exact=True)
            expect(heading).to_be_focused()
            heading.press("Escape")
            expect(detail).to_have_count(0)
            expect(search).to_have_value("读取文档")
            expect(tool).to_be_focused()
            tool.press("Enter")
            page.reload()
            expect(detail).to_be_visible()
            detail.get_by_text("输入 JSON Schema", exact=True).click()
            expect(detail.locator("details[open] pre")).to_contain_text('"release_id"')
            page.set_viewport_size({"width": 390, "height": 844})
            assert detail.bounding_box()["width"] <= 390
            detail.get_by_role("button", name="查看调用记录").click()
            expect(page.get_by_role("searchbox", name="搜索工具名或请求编号")).to_have_value("get_workspace_document")
            page.get_by_role("button", name="返回工具详情").click()
            expect(detail).to_be_visible()
            page.get_by_role("button", name="返回工具目录").click()
            page.get_by_label("当前项目").select_option(other)
            expect(detail).to_have_count(0)
            assert "integration_tool=" not in page.url and other in page.url
        finally:
            browser.close()


def test_sync_receipt_navigation_keeps_exact_revision_and_request_filter(materials, tmp_path, monkeypatch):
    from urllib.parse import parse_qs, urlsplit
    from uuid import uuid4

    web, _, _, _, [(pid, aid), _] = materials
    sync_id, call_id, document_id, revision_id, graph_id, release_id = (str(uuid4()) for _ in range(6))
    stamp = "2026-12-05T06:05:21Z"
    operation = "save_workspace_document"
    call_page_two = str(uuid4())
    child_id = str(uuid4())
    next_child_id = str(uuid4())
    newer_change_id = str(uuid4())
    request = {
        "id": call_id, "operation": operation, "origin": "site", "state": "succeeded",
        "created_at": stamp, "duration_ms": 281, "http_status": 200, "sync_id": sync_id,
    }
    sync = {
        "id": sync_id, "title": "开票同步验收", "client_label": "合成客户端", "state": "completed",
        "created_at": stamp, "closed_at": stamp, "last_activity_at": stamp,
        "failures": [{"id": "unresolved-step", "action": "graph", "target_ids": [release_id],
                      "graph_key": "invoice", "error_code": "VKS_VERSION_CONFLICT", "updated_at": stamp}],
        "events": [{"id": f"progress-{i}", "phase": f"对照开票 {i}", "created_at": stamp, "source": "client"} for i in range(1, 32)],
        "changes": [
            {"kind": "graph_scan", "target_id": str(uuid4()), "role": "coalesced", "job_state": "queued"},
            {"kind": "document", "stable_id": document_id, "target_id": revision_id,
             "role": "created", "title": "开票说明", "created_at": stamp},
            {"kind": "graph", "stable_id": "invoice", "target_id": graph_id,
             "scope_id": release_id, "role": "created", "title": "开票图谱", "created_at": stamp},
        ],
    }

    calls_reads = []
    fail_sync = False

    def fixture_response(route):
        path, query = urlsplit(route.request.url).path, parse_qs(urlsplit(route.request.url).query)
        meta = {}
        if path.endswith("/requests"):
            if query.get("sync_id") == [sync_id]:
                calls_reads.append(len(calls_reads))
                if query.get("cursor") == ["calls-page-2"]:
                    data = [{**request, "id": call_page_two, "operation": "关联第 2 页调用"}]
                else:
                    data = [request]
                    meta["next_cursor"] = "calls-page-2"
            else:
                data = [request] if query.get("search", [""])[0] in operation else []
        elif path.endswith(("/requests/" + call_id, "/requests/" + call_page_two)):
            data = {**request, "id": path.rsplit("/", 1)[-1]}
            if path.endswith(call_page_two):
                child = {**request, "id": child_id, "operation": "首个内部请求"}
                more = {**child, "id": next_child_id, "operation": "追加内部请求"}
                extra = {**sync["changes"][0], "target_id": newer_change_id, "title": "追加回执"}
                data.update(
                    children=[more] if query.get("children_cursor") else [child],
                    children_next_cursor=None if query.get("children_cursor") else "child-page-2",
                    changes=[extra] if query.get("changes_cursor") else sync["changes"][:1],
                    changes_next_cursor=None if query.get("changes_cursor") else "change-page-2",
                )
        elif path.endswith("/sync-sessions/" + sync_id):
            if fail_sync:
                return route.fulfill(status=503, json={"error": {"message": "模拟同步读取中断"}})
            offset = int(query.get("events_offset", ["0"])[0])
            data = {**sync, "events": sync["events"][offset:offset + 30], "events_more": offset == 0}
        elif path.endswith("/document-revisions/" + revision_id):
            data = {"document_id": document_id, "entity_revision_id": revision_id,
                    "title": "开票说明", "markdown": "这是本次同步写入的原文。"}
        else:
            return route.continue_()
        return route.fulfill(json={"data": data, "meta": meta})

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright))
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.route("**/integrations/**", fixture_response)
            page.goto(url + "/#" + urlencode({
                "project": pid, "analysis": aid, "view": "integrations", "integration_tab": "catalog",
            }))
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            page.get_by_role("link", name="保存文档 · save_workspace_document", exact=True).click()
            page.get_by_role("button", name="查看调用记录").click()
            search = page.get_by_role("searchbox", name="搜索工具名或请求编号")
            expect(search).to_have_value(operation)
            partial = "save_workspace"
            search.fill(partial)
            page.get_by_role("button", name="筛选", exact=True).click()
            page.get_by_role("button", name=operation, exact=True).click()
            page.get_by_role("button", name="查看关联同步").click()

            heading = page.get_by_role("heading", name=sync["title"], exact=True)
            expect(heading).to_be_visible()
            scan = page.locator(".integration-changes li").filter(has_text="独立图谱扫描")
            expect(scan).to_contain_text("已并入排队任务")
            expect(scan).to_contain_text("排队中")
            expect(scan.get_by_role("button", name="查看任务")).to_be_visible()
            expect(page.get_by_text("客户端上报", exact=True).first).to_be_visible()
            assert page.get_by_text("VKS 记录", exact=True).count() > 0
            stage = page.locator("section.integration-panel").filter(has=page.get_by_role("heading", name="阶段记录", exact=True))
            expect(stage.get_by_text("对照开票 31", exact=True)).to_have_count(0)
            stage.get_by_role("button", name="下一页").click()
            expect(stage.get_by_text("对照开票 31", exact=True)).to_be_visible()
            expect(stage.get_by_text("对照开票 1", exact=True)).to_have_count(0)
            expect(page.get_by_role("link", name="打开图谱修订")).to_be_visible()
            expect(page.get_by_role("button", name=operation, exact=True)).to_be_visible()
            before_refresh = len(calls_reads)
            fail_sync = True
            page.get_by_role("button", name="刷新", exact=True).click()
            expect(page.get_by_role("alert")).to_contain_text("模拟同步读取中断")
            expect(stage.get_by_text("对照开票 31", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name=operation, exact=True)).to_be_visible()
            assert len(calls_reads) > before_refresh
            fail_sync = False
            page.get_by_role("button", name="刷新", exact=True).click()
            expect(page.get_by_role("alert")).to_have_count(0)
            expect(page.get_by_role("heading", name="关联工具调用")).to_be_visible()
            expect(page.get_by_role("region", name="待处理写入")).to_contain_text("VKS_VERSION_CONFLICT")
            calls = page.locator("section.integration-panel").filter(
                has=page.get_by_role("heading", name="关联工具调用", exact=True))
            calls.get_by_role("button", name="下一页").click()
            second_call = calls.get_by_role("button", name="关联第 2 页调用", exact=True)
            expect(second_call).to_be_visible()
            second_call.press("Enter")
            show_children = page.get_by_role("button", name="加载更多内部请求")
            expect(show_children).to_be_visible()
            show_children.press("Enter")
            expect(page.get_by_role("button", name="追加内部请求")).to_be_visible()
            expect(page.get_by_role("button", name="首个内部请求")).to_have_count(1)
            expect(show_children).to_have_count(0)
            assert page.locator("#integration-request-children").get_by_role("row").count() == 3
            page.get_by_role("button", name="加载更多相关变更").click()
            expect(page.get_by_text("追加回执", exact=False).first).to_be_visible()
            page.get_by_role("button", name="返回同步详情").click()
            expect(stage.get_by_text("对照开票 31", exact=True)).to_be_visible()
            expect(second_call).to_be_focused()
            page.set_viewport_size({"width": 390, "height": 844})
            second_call.press("Enter")
            expect(page.get_by_role("button", name="返回同步详情")).to_be_visible()
            page.go_back()
            expect(second_call).to_be_focused()
            expect(stage.get_by_text("对照开票 31", exact=True)).to_be_visible()
            graph_link = page.get_by_role("link", name="打开图谱修订")
            params = parse_qs(urlsplit(graph_link.get_attribute("href")).fragment)
            assert params["graph_revision"] == [graph_id] and params["release"] == [release_id]
            page.get_by_role("link", name="打开原文修订").click()
            expect(page.get_by_text("这是本次同步写入的原文。")).to_be_visible()
            assert revision_id in page.url
            page.reload()
            expect(page.get_by_text("这是本次同步写入的原文。")).to_be_visible()
            page.get_by_role("button", name="返回同步详情").click()
            expect(heading).to_be_visible()
            page.set_viewport_size({"width": 390, "height": 844})
            assert page.evaluate("document.documentElement.scrollWidth") == 390
            page.go_back()
            detail = page.get_by_role("article", name="保存文档")
            expect(detail).to_be_visible()
            detail.get_by_role("button", name="返回请求列表").click()
            expect(search).to_have_value(partial)
            expect(page.get_by_role("button", name=operation, exact=True)).to_be_focused()
            page.get_by_role("button", name="返回工具详情").click()
            expect(page.get_by_role("article", name="保存文档")).to_be_visible()
        finally:
            browser.close()


def test_request_filters_restore_and_long_client_layout(materials, tmp_path, monkeypatch):
    from vks_api.integration_models import AccessRequest, ExternalClient
    from vks_api.models import uid

    web, service, owner, _, projects = materials
    pid, aid = projects[0]
    cid = uid()
    with service.db() as session:
        session.add(ExternalClient(id=cid, project_id=pid, label="私有 Sites · " + "长客户端名称" * 12, created_by=owner.id))
        session.flush()
        for operation in ("list_workspace_documents", "save_workspace_document", "GET /" + "long_route" * 15):
            session.add(AccessRequest(
                id=uid(), client_id=cid, project_id=pid, origin="rest" if operation.startswith("GET") else "site",
                operation=operation, duration_ms=1239, state="succeeded", http_status=200,
            ))
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright)) as browser,
    ):
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(url + "/#" + urlencode({
            "project": pid, "analysis": aid, "view": "integrations", "integration_tab": "requests",
        }))
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        table = page.locator(".integration-request-table")
        rows = table.locator("tbody tr")
        expect(rows).to_have_count(3)
        more = page.get_by_role("button", name="筛选", exact=True)
        more.click()
        expect(page.get_by_label("筛选客户端")).to_be_visible()
        for width in (1900, 1024, 800, 736, 390):
            page.set_viewport_size({"width": width, "height": 900})
            assert page.locator(".integration-history, .integration-toolbar, .integration-request-table").evaluate_all(
                "els => els.every(el => el.scrollWidth <= el.clientWidth + 1)"
            ), width
            if width >= 800:
                assert rows.evaluate_all("els => els.every(el => el.offsetHeight <= 80)"), width
        page.set_viewport_size({"width": 1200, "height": 900})
        page.get_by_label("筛选客户端").select_option(cid)
        page.get_by_label("筛选来源").select_option("site")
        page.get_by_label("筛选读写类型").select_option("read")
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text("查找工作区文档")
        rows.locator(".integration-caller").click()
        page.get_by_label("标记本次用途").select_option("deployment")
        page.get_by_role("button", name="保存用途").click()
        expect(page.locator("dd").get_by_text("部署验证", exact=True)).to_be_visible()
        page.get_by_role("button", name="返回请求列表").click()
        expect(page.get_by_label("筛选来源")).to_have_value("site")
        expect(page.get_by_text("没有匹配的请求记录")).to_be_visible()
        page.get_by_role("button", name="检查与验证", exact=True).click()
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text("部署验证")
        page.get_by_role("button", name="重置", exact=True).click()
        expect(rows).to_have_count(2)
        page.get_by_role("button", name="全部", exact=True).click()
        expect(rows).to_have_count(3)
