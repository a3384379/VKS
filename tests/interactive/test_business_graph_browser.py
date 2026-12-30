"""Click through the versioned business graph using an isolated real Studio."""

import re
from io import BytesIO
from urllib.parse import parse_qs, urlencode, urlsplit
from zipfile import ZipFile

from playwright.sync_api import expect, sync_playwright
from vks_api.business_graph_contracts import BusinessGraphInput
from vks_api.business_graph_generation import StoredGraphProposal, generated_graph_path
from vks_api.interactive import InteractiveKnowledgeService
from vks_api.models import Revision, uid
from vks_api.prototype_previews import PrototypePreviews

from packages.private_files import write_private_file
from tests.interactive import test_materials
from tests.interactive.test_native_documents_browser import native_studio, studio_menu_action, studio_primary_action
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_only_registered_menu_opens_graph_and_source_round_trip(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    title = (
        '<title>试点菜单</title><main><h1>试点菜单</h1>'
        '<button onclick="detail.showModal()">打开收款弹窗</button>'
        '<dialog id="detail" aria-label="收款弹窗"><button onclick="detail.close()">关闭弹窗</button></dialog></main>'
    )
    archive = BytesIO()
    with ZipFile(archive, "w") as bundle:
        bundle.writestr("index.html", title)
        bundle.writestr("detail.html", "<title>收款详情</title><h1>收款详情</h1>")
        bundle.writestr("another.html", "<title>另一菜单</title><h1>另一菜单</h1>")
    menu = test_materials.stage(
        service, owner, manager, pid, aid, "prototype", archive.getvalue(), name="菜单包", filename="site.zip",
    )
    other = test_materials.stage(
        service, owner, manager, pid, aid, "prototype", title + "<p>另一原型</p>", name="同名页面"
    )
    doc = test_materials.stage(
        service, owner, manager, pid, aid, "documents",
        "# 测试业务手册\n\n" + "阅读定位之前的段落。\n\n" * 90 + "## 原单核对\n\n按原本次订单核对处理结果。",
    )
    test_materials.activate(service, owner, manager, pid, aid, [menu, other, doc])
    reader = InteractiveKnowledgeService(service)
    published = manager.checkpoint(owner, pid, aid, "试点图谱版", uid())
    release_id = published["id"]
    catalog = reader.catalog(owner, pid, release_id=release_id)
    document_id = catalog["documents"][0]["revision_id"]
    section_id = next(s["revision_id"] for s in reader.document(owner, pid, document_id, release_id=release_id)["sections"]
                      if s["name"] == "原单核对")
    preview = PrototypePreviews(service)
    with reader.reader.reading.db() as db:
        _, release, choices, _ = reader.reader.scope(db, owner, pid, None, release_id)
        pages = {(row.package["id"], row.page["route"]): row for row in preview._html_pages(db, owner, pid, choices)}
        exact = pages[menu["artifact_id"], "/index.html"]
        detail = pages[menu["artifact_id"], "/detail.html"]
        unpopulated = pages[menu["artifact_id"], "/another.html"]
        same_name = pages[other["artifact_id"], "/"]
        manifest_hash = release.manifest_sha256
        section_hash = db.get(Revision, section_id).content_sha256

    long_step = "查原订单，按渠道流水核对原交易与逐明细缴费记录"
    long_condition = "扫码后断网、关窗或暂时无法确认支付结果时回查原单"
    graph = {
        "schema_version": 1, "project_id": pid, "release_id": release_id, "manifest_sha256": manifest_hash,
        "graph_key": "browser-pilot", "title": "测试菜单关联图谱", "default_scenario_key": "first",
        "evidence_keys": ["handbook"],
        "menu": {"kind": "menu", "label": "试点菜单", "package_key": exact.package["package_key"],
                 "page_ref": exact.page["page_ref"]},
        "modules": [{"key": "desk", "kind": "menu", "label": "试点菜单", "prototype_refs": [
            {"label": "打开详情原型", "package_key": detail.package["package_key"], "page_ref": detail.page["page_ref"]}
        ]}],
        "scenarios": [
            {"key": "first", "label": "初始场景", "applicability": "适用于合成测试",
             "start_step": "initial", "main_path": ["initial"], "step_keys": ["initial"],
             "terminal_steps": ["initial"], "transition_keys": [], "evidence_keys": ["handbook"]},
            {"key": "second", "label": "扫码收款", "applicability": "适用于合成测试",
             "start_step": "check", "main_path": ["check", "initial"], "step_keys": ["check", "initial", "pending"],
             "terminal_steps": ["initial", "pending"], "transition_keys": ["checked", "check-unclear"],
             "evidence_keys": ["handbook"]},
        ],
        "steps": [
            {"key": key, "module_key": "desk", "label": label, "action": "以原单为据核对结果",
             "evidence_keys": ["handbook"]}
            for key, label in (("initial", "办理收款"), ("check", long_step), ("pending", "收款待确认"))
        ],
        "transitions": [
            {"key": "checked", "from_step": "check", "to_step": "initial", "kind": "conditional",
             "condition": "核对完成", "outcome": "恢复办理收款", "evidence_keys": ["handbook"]},
            {"key": "check-unclear", "from_step": "check", "to_step": "pending", "kind": "conditional",
             "condition": f"4. {long_condition}", "outcome": "回查原订单", "evidence_keys": ["handbook"]},
        ],
        "data_objects": [{"key": "order", "label": "原订单", "evidence_keys": ["handbook"]}],
        "effects": [{"key": "read-order", "step_key": "pending", "object_key": "order", "operation": "read",
                     "timing": "回查时", "condition": "结果未知", "before": "待确认",
                     "after": "读取原订单状态", "evidence_keys": ["handbook"]}],
        "gaps": [{
            "target_key": "check", "question": "退款时如何核对原单？",
            "missing_evidence": "缺少已归档的退款规则。", "evidence_keys": ["handbook"],
        }],
        "evidence": [{"key": "handbook", "claim": "读原单规则", "document_revision_id": document_id,
                      "section_revision_id": section_id, "content_sha256": section_hash}],
    }
    graph["steps"][1]["action"] = "flowchart LR\n A[核对订单] --> B[完成]"
    graph["steps"][1]["knowledge"] = [{
        "kind": "rule", "evidence_key": "handbook", "text": "```mermaid\nflowchart TD\n A --> B\n```",
    }]
    graph_dir = service.data_dir / "business-graphs"
    graph_dir.mkdir(mode=0o700)
    write_private_file(graph_dir / f"{release_id}.json", BusinessGraphInput.model_validate(graph).model_dump_json().encode())
    from vks_api.business_graph_contracts import WorkspaceGraphMenus

    projects_dir = graph_dir / "projects"
    projects_dir.mkdir(mode=0o700)
    registrations = WorkspaceGraphMenus.model_validate({
        "schema_version": 1, "project_id": pid, "menus": [
            {"graph_key": "browser-pilot", "menu": graph["menu"], "source_release_id": release_id},
            {"graph_key": "another-menu", "menu": {"kind": "menu", "label": "另一菜单",
             "package_key": unpopulated.package["package_key"], "page_ref": unpopulated.page["page_ref"]}},
        ],
    })
    write_private_file(projects_dir / f"{pid}.json", registrations.model_dump_json().encode())

    next_release = manager.checkpoint(owner, pid, aid, "后续图谱版", uid())
    new_release_id = next_release["id"]
    generated_graph = BusinessGraphInput.model_validate({
        **graph, "release_id": new_release_id, "manifest_sha256": next_release["manifest_sha256"],
    })
    generated_record = StoredGraphProposal(
        preview_id=uid(), created_by=owner.id, analysis_set_id=aid, graph=generated_graph,
        inputs=generated_graph.evidence, input_fingerprint="0" * 64, existing_version="0" * 64,
    )
    generation_reads = []
    generated = []
    replacements = []

    def generation_response(route):
        method = route.request.method
        if method == "GET":
            query = parse_qs(urlsplit(route.request.url).query)
            generation_reads.append(query)
            candidate = next_release if "analysis_set_id" in query else published
            status = {"can_generate": True, "release_id": candidate["id"],
                      "release_no": candidate["release_no"], "has_existing_graph": True}
            route.fulfill(json={"data": status})
            return
        body = route.request.post_data_json
        candidate = next_release if "analysis_set_id" in body else published
        if urlsplit(route.request.url).path.endswith("/confirm"):
            replacements.append(body)
            if candidate == next_release:
                path = generated_graph_path(graph_dir, new_release_id, generated_graph.graph_key)
                path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                write_private_file(path, generated_record.model_dump_json().encode())
            route.fulfill(json={"data": {"graph_key": "browser-pilot",
                                        "release_id": candidate["id"], "release_no": candidate["release_no"]}})
            return
        generated.append(body)
        if body["instruction"] == "资料不足":
            route.fulfill(status=422, json={"error": {"message": "现有章节不足以生成图谱"}})
            return
        initial = graph["steps"][0]
        route.fulfill(json={"data": {
            "preview_id": "preview-1", "title": "扫码校验预览",
            "release_id": candidate["id"], "release_no": "graph-source-" + candidate["id"],
            "scenarios": [{"key": "first", "label": "初始场景", "main_path": [initial["label"]]}],
            "detail": [{
                "key": "first", "label": "初始场景", "applicability": "测试当前材料",
                "start_step": initial["key"], "terminal_steps": [initial["key"]],
                "main_path": [initial["key"]], "steps": [initial], "modules": graph["modules"],
                "transitions": [], "data_objects": [], "effects": [], "evidence": [],
            }],
            "step_count": 1,
            "gaps": [{"question": "退款条件？", "missing_evidence": "缺少已核验的退款规则"}],
            "has_existing_graph": True,
        }})

    def location(url, target, *, saved=False):
        scope = {"release": release_id} if saved else {"analysis": aid}
        return url + "/?graph_diagnostic=1#" + urlencode({
            "project": pid, **scope, "view": "prototype",
            "package": target.package["package_key"], "page_ref": target.page["page_ref"],
        })

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p))
        page = browser.new_page(viewport={"width": 1330, "height": 840})
        page.route("**/business-graphs/browser-pilot/generation*", generation_response)
        page.route("**/business-graphs/browser-pilot/generation/confirm", generation_response)
        page.add_init_script("if (window.top === window) localStorage.setItem('vks.studio.auto-associate','off')")
        page_errors = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        try:
            page.goto(location(url, exact))
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            entry = page.locator(".business-graph-entry")
            expect(entry).to_be_visible()
            expect(page.locator("header.topbar")).to_contain_text("当前资料")
            module_list = page.get_by_role("complementary", name="图谱模块", exact=True)
            module_search = module_list.get_by_role("searchbox", name="搜索图谱模块", exact=True)
            pilot_module = module_list.get_by_role("button", name=re.compile("试点菜单"))
            pending_module = module_list.get_by_role("button", name=re.compile("另一菜单"))
            prototype_location = parse_qs(urlsplit(page.url).fragment)
            with page.expect_response(lambda response: "/gaps/overview?" in response.url and "summary=true" in response.url) as directory_read:
                studio_primary_action(page, "图谱").click()
            assert parse_qs(urlsplit(directory_read.value.url).query) == {"analysis_set_id": [aid], "summary": ["true"]}
            expect(pilot_module).to_have_attribute("aria-current", "page")
            expect(page.get_by_role("heading", name="测试菜单关联图谱", exact=True)).to_be_visible()
            assert module_list.bounding_box()["width"] >= 235
            module_list.get_by_role("button", name="收起图谱模块").click()
            expect(module_search).not_to_be_visible()
            module_list.get_by_role("button", name="展开图谱模块").click()
            expect(module_search).to_be_visible()
            page.locator(".graph-view-options summary").click()
            page.get_by_role("button", name="收起节点详情", exact=True).click()
            expect(page.locator(".business-graph-details-slot")).not_to_be_visible()
            page.locator(".graph-view-options summary").click()
            page.get_by_role("button", name="展开节点详情", exact=True).click()
            expect(page.locator(".business-graph-details-slot")).to_be_visible()
            opened = parse_qs(urlsplit(page.url).fragment)
            assert opened["view"] == ["business-graph"] and opened["graph"] == ["browser-pilot"]
            assert opened["release"] == [release_id] and "analysis" not in opened

            # Hold the real graph requests so a short response cannot hide a page reset.
            modules = module_list.get_by_role("list", name="可选图谱模块", exact=True)
            module_search.fill("菜单")
            scroll = modules.evaluate("""list => {
                list.style.maxHeight = "60px";
                list.scrollTop = list.scrollHeight;
                return list.scrollTop;
            }""")
            assert scroll > 0
            shell = [
                "header.topbar", ".business-graph-workspace", ".business-graph-switcher",
                ".business-graph-switcher input", ".business-graph-switcher ul",
                ".business-graph", ".business-graph-frame",
            ]
            scene_shell = [
                ".business-graph-layout", ".business-graph-content", ".business-graph-details",
                ".business-graph-scenarios", ".business-graph-tabs",
            ]
            layout = page.locator(".business-graph-layout")
            graph_loading = layout.get_by_role("status")
            graph_canvas = page.get_by_role("region", name="业务流程节点画布", exact=True)
            scene_controls = page.get_by_role("group", name="业务场景", exact=True)
            first_scene = scene_controls.get_by_role("button", name="初始场景", exact=True)
            second_scene = scene_controls.get_by_role("button", name="扫码收款", exact=True)
            expect(graph_canvas.get_by_text("办理收款", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="AI 生成图谱", exact=True)).to_be_visible()
            layout_height = layout.bounding_box()["height"]
            page.evaluate("""selectors => {
                window.vksGraphShell = Object.fromEntries(
                    selectors.map(selector => [selector, document.querySelector(selector)])
                );
            }""", shell + scene_shell)

            def assert_shell_preserved(selectors):
                replaced = page.evaluate("""selectors => selectors.filter(selector =>
                    !window.vksGraphShell?.[selector] ||
                    window.vksGraphShell[selector] !== document.querySelector(selector)
                )""", selectors)
                assert not replaced, f"Remounted graph regions: {replaced}"
                expect(module_search).to_have_value("菜单")
                assert modules.evaluate("list => list.scrollTop") == scroll

            graph_reads = []

            def remember_graph_read(request):
                prefix = f"/api/v3/projects/{pid}/business-graphs/"
                path = urlsplit(request.url).path
                if request.method == "GET" and path.startswith(prefix):
                    graph_reads.append(path.removeprefix(prefix))

            page.on("request", remember_graph_read)
            held = []
            second_scene_path = "**/business-graphs/browser-pilot/scenarios/second?*"
            page.route(second_scene_path, lambda route: held.append(route))
            try:
                with page.expect_request(second_scene_path):
                    second_scene.click()
                expect(second_scene).to_have_attribute("aria-pressed", "true")
                expect(graph_loading).to_contain_text("正在读取业务场景…")
                expect(graph_canvas).to_have_count(0)
                assert_shell_preserved(shell + scene_shell)
                assert layout.bounding_box()["height"] >= layout_height - 1
                assert graph_reads == ["browser-pilot/scenarios/second"]
            finally:
                for held_route in held:
                    held_route.continue_()
                held.clear()
                page.unroute(second_scene_path)
            expect(graph_canvas.get_by_text(long_step, exact=True)).to_be_visible()
            assert_shell_preserved(shell + scene_shell)
            layout_height = layout.bounding_box()["height"]

            pending_graph_path = "**/business-graphs/another-menu?*"
            page.route(pending_graph_path, lambda route: held.append(route))
            graph_reads.clear()
            try:
                with page.expect_request(pending_graph_path):
                    pending_module.click()
                expect(pending_module).to_have_attribute("aria-current", "page")
                expect(graph_loading).to_contain_text("正在读取关联图谱…")
                expect(graph_canvas).to_have_count(0)
                assert_shell_preserved(shell + scene_shell)
                assert layout.bounding_box()["height"] >= layout_height - 1
                assert "gaps/overview" not in graph_reads
            finally:
                for held_route in held:
                    held_route.continue_()
                page.unroute(pending_graph_path)
            expect(page.get_by_role("heading", name="另一菜单", exact=True)).to_be_visible()
            expect(graph_canvas).to_have_count(0)
            assert_shell_preserved(shell)
            assert "gaps/overview" not in graph_reads
            page.remove_listener("request", remember_graph_read)

            page.go_back()
            expect(first_scene).to_have_attribute("aria-pressed", "true")
            expect(graph_canvas.get_by_text("办理收款", exact=True)).to_be_visible()
            page.go_forward()
            expect(pending_module).to_have_attribute("aria-current", "page")
            expect(page.get_by_role("heading", name="另一菜单", exact=True)).to_be_visible()
            page.go_back()
            expect(first_scene).to_have_attribute("aria-pressed", "true")
            page.go_back()
            expect(entry).to_be_visible()
            assert parse_qs(urlsplit(page.url).fragment) == prototype_location
            studio_primary_action(page, "图谱").click()
            expect(pilot_module).to_have_attribute("aria-current", "page")
            module_search.fill("扫码收款")
            expect(pending_module).to_have_count(0)
            pilot_module.click()
            searched_location = parse_qs(urlsplit(page.url).fragment)
            assert searched_location["release"] == [release_id] and searched_location["scenario"] == ["second"]
            studio_primary_action(page, "文档").click()
            page.reload()
            studio_primary_action(page, "图谱").click()
            expect(page.get_by_role("button", name="扫码收款", exact=True)).to_have_attribute("aria-pressed", "true")
            expect(studio_primary_action(page, "图谱")).to_have_attribute("aria-current", "page")
            expect(page.get_by_role("button", name="返回图谱目录", exact=True)).to_have_count(0)
            module_search.fill("另一菜单")
            expect(pilot_module).to_have_count(0)
            pending_module.click()
            expect(page.get_by_role("heading", name="另一菜单", exact=True)).to_be_visible()
            expect(pending_module).to_have_attribute("aria-current", "page")
            switched_location = parse_qs(urlsplit(page.url).fragment)
            assert switched_location["analysis"] == [aid] and switched_location["graph"] == ["another-menu"]
            assert {"release", "scenario", "step", "edge"}.isdisjoint(switched_location)
            studio_menu_action(page, "知识管理").click()
            page.get_by_role("navigation", name="知识管理分类").get_by_role("button", name="图谱管理", exact=True).click()
            gap_panel = page.get_by_role("region", name="资料缺口", exact=True)
            gap_panel.get_by_role("button", name="试点菜单", exact=True).click()
            gap_panel.get_by_role("button", name=f"查看扫码收款 · {long_step}", exact=True).click()
            preview = page.get_by_role("dialog", name="测试菜单关联图谱 · 图谱预览", exact=True)
            expect(preview.locator(".business-graph-canvas-pane")).to_be_visible()
            views = preview.get_by_role("group", name="图谱预览视图")
            views.get_by_role("button", name="数据变化", exact=True).click()
            expect(preview.get_by_role("region", name="数据变化表")).to_contain_text("收款待确认 · 分支")
            views.get_by_role("button", name="影响范围", exact=True).click()
            expect(preview.get_by_role("checkbox", name="显示全部影响连线")).to_be_visible()
            expect(preview.locator('[data-node-id="effect:read-order"]')).to_be_visible()
            fullscreen = page.get_by_role("dialog", name=re.compile("图谱全屏"))
            preview.get_by_role("button", name="全屏查看", exact=True).click()
            expect(fullscreen.get_by_role("checkbox", name="显示全部影响连线")).to_be_visible()
            expect(fullscreen.get_by_role("region", name="预览选中项")).not_to_be_visible()
            fullscreen.get_by_role("button", name="打开节点详情", exact=True).click()
            expect(fullscreen.get_by_role("region", name="预览选中项")).to_be_visible()
            page.keyboard.press("Escape")
            expect(fullscreen).to_have_count(0)
            expect(preview.get_by_role("region", name="预览选中项")).to_be_visible()
            expect(preview.get_by_role("button", name="全屏查看", exact=True)).to_be_focused()
            views.get_by_role("button", name="业务流程", exact=True).click()
            expect(preview.get_by_role("region", name="业务流程节点画布")).to_be_visible()
            assert "view=links" in page.url
            preview.get_by_role("button", name="打开完整图谱", exact=True).click()
            expect(page.get_by_role("button", name="返回业务完整性", exact=True)).to_be_visible()
            gap_location = parse_qs(urlsplit(page.url).fragment)
            assert gap_location["release"] == [release_id] and gap_location["step"] == ["check"]
            page.get_by_role("button", name="返回业务完整性", exact=True).click()
            expect(gap_panel).to_be_visible()
            studio_primary_action(page, "图谱").click()
            expect(page.get_by_role("heading", name="测试菜单关联图谱", exact=True)).to_be_visible()
            studio_menu_action(page, "资料管理").click()
            expect(page.get_by_role("heading", name="资料包", exact=True)).to_be_visible()
            assert parse_qs(urlsplit(page.url).fragment) == {"project": [pid], "analysis": [aid], "view": ["materials"]}
            page.goto(location(url, exact))
            expect(entry).to_be_visible()
            expect(page.get_by_role("button", name="资料缺口", exact=True)).to_have_count(0)
            prototype = page.frame_locator('iframe[title="原 HTML 原型"]').frame_locator("#material").frame_locator("#actualPage")
            prototype.get_by_role("button", name="打开收款弹窗").click()
            expect(prototype.get_by_role("dialog", name="收款弹窗")).to_be_visible()
            expect(entry).to_have_count(0)
            prototype.get_by_role("button", name="关闭弹窗").click()
            expect(entry).to_be_visible()
            start_url = page.url
            iframe = page.locator('iframe[title="原 HTML 原型"]').element_handle()
            entry.click()
            preview_graph = page.get_by_role("dialog", name="关联图谱预览")
            expect(preview_graph.locator(".react-flow__node").first).to_be_visible()
            preview_graph.get_by_role("button", name="打开节点详情").click()
            expect(preview_graph.get_by_label("选中项详情")).to_be_visible()
            preview_graph.get_by_role("button", name="影响范围", exact=True).click()
            expect(preview_graph.locator(".business-graph-canvas[data-expanded=true]")).to_be_visible()
            assert page.url == start_url
            page.keyboard.press("Escape")
            expect(preview_graph).to_have_count(0)
            expect(entry).to_be_focused()
            assert iframe.evaluate("frame => frame.isConnected")
            assert page.url == start_url
            desktop = page.viewport_size
            page.set_viewport_size({"width": 390, "height": 844})
            entry.click()
            scenes = preview_graph.get_by_role("combobox", name="预览场景")
            expect(scenes).to_be_visible()
            assert scenes.bounding_box()["width"] >= 120
            expect(preview_graph.get_by_role("button", name="关闭预览")).to_be_in_viewport()
            scenes.select_option(index=1)
            expect(preview_graph.locator(".react-flow__node").first).to_be_visible()
            preview_graph.get_by_role("button", name="关闭预览").click()
            page.set_viewport_size(desktop)
            assert iframe.evaluate("frame => frame.isConnected")
            assert page.url == start_url
            entry.click()
            page.get_by_role("dialog", name="关联图谱预览").get_by_role("button", name="进入图谱").click()
            expect(page.get_by_role("heading", name="测试菜单关联图谱", exact=True)).to_be_visible()
            more = page.locator(".business-graph-more > summary")
            expect(page.get_by_role("button", name="复制链接", exact=True)).to_have_count(0)
            gap_button = page.get_by_role("button", name="资料缺口", exact=True)
            gap_dialog = page.get_by_role("dialog", name="图谱资料缺口", exact=True)
            with page.expect_response(lambda response: "/gaps/overview?" in response.url and "summary=true" not in response.url) as current_gaps:
                more.click()
                gap_button.click()
            assert parse_qs(urlsplit(current_gaps.value.url).query) == {"analysis_set_id": [aid]}
            expect(gap_dialog.get_by_text("2 个模块 · 1 张图谱", exact=True)).to_be_visible()
            expect(gap_dialog.get_by_role("region", name="图谱资料缺口筛选和导出").get_by_text(
                "1 处资料缺口", exact=True,
            )).to_be_visible()
            gap_dialog.get_by_role("button", name="打开另一菜单图谱入口", exact=True).click()
            expect(page.get_by_role("status").filter(has_text="该模块暂无可查看的图谱资料")).to_be_visible()
            assert parse_qs(urlsplit(page.url).fragment)["analysis"] == [aid]
            page.get_by_role("button", name="返回来源图谱", exact=True).click()
            expect(page.get_by_role("heading", name="测试菜单关联图谱", exact=True)).to_be_visible()
            assert parse_qs(urlsplit(page.url).fragment)["release"] == [release_id]
            more.click()
            gap_button.click()
            prompt_box = gap_dialog.locator('textarea[aria-label="全部补齐提示词"]')
            expect(prompt_box).to_have_count(0)
            gap_dialog.get_by_role("searchbox", name="搜索图谱资料缺口", exact=True).fill("退款")
            gap_dialog.get_by_role("combobox", name="筛选模块状态", exact=True).select_option("gaps")
            expect(gap_dialog.get_by_text("当前显示 1 个模块 · 1 处待补资料", exact=True)).to_be_visible()
            expect(gap_dialog.get_by_role("heading", name="另一菜单", exact=True)).to_have_count(0)
            gap_dialog.get_by_text("导出", exact=True).click()
            prompt = prompt_box.input_value()
            assert "另一菜单" in prompt
            page.evaluate("""Object.defineProperty(navigator, 'clipboard', { configurable: true,
                value: {writeText: async text => { window.copiedGapPrompt = text; }} })""")
            gap_dialog.get_by_role("button", name="复制全部补齐提示词").click()
            expect(gap_dialog.get_by_text("已复制全部补齐提示词", exact=True)).to_be_visible()
            assert page.evaluate("window.copiedGapPrompt") == prompt
            with page.expect_download() as prompt_download:
                gap_dialog.get_by_role("button", name="下载 Markdown").click()
            assert prompt_download.value.path().read_text(encoding="utf-8") == prompt
            prompt_box.press("Escape")
            expect(prompt_box).to_have_count(0)
            gap_dialog.get_by_text("导出", exact=True).click()
            expect(prompt_box).to_have_value(prompt)
            prompt_box.press("Escape")
            gap_dialog.get_by_role("button", name="试点菜单", exact=True).click()
            gap_dialog.get_by_role("button", name=f"查看扫码收款 · {long_step}", exact=True).click()
            expect(preview.locator(".business-graph-canvas-pane")).to_be_visible()
            preview.press("Escape")
            expect(preview).to_have_count(0)
            expect(gap_dialog.get_by_role("searchbox", name="搜索图谱资料缺口")).to_have_value("退款")
            gap_dialog.get_by_role("button", name=f"查看扫码收款 · {long_step}", exact=True).click()
            preview.get_by_role("button", name="打开完整图谱", exact=True).click()
            expect(gap_dialog).to_have_count(0)
            gap_hash = parse_qs(urlsplit(page.url).fragment)
            assert gap_hash["scenario"] == ["second"] and gap_hash["step"] == ["check"]
            expect(pilot_module).to_have_text("试点菜单")
            generation_button = page.get_by_role("button", name="AI 生成图谱", exact=True)
            dialog = page.get_by_role("dialog", name="AI 图谱生成", exact=True)
            generation_button.click()
            expect(dialog.get_by_role("button", name="新增场景", exact=True)).to_have_attribute("aria-pressed", "true")
            dialog.get_by_role("button", name="替换整张图谱", exact=True).click()
            expect(dialog.get_by_text(
                f"生成依据 {next_release['release_no']} · 当前查看 {published['release_no']}", exact=True,
            )).to_be_visible()
            assert {"analysis_set_id": [aid]} in generation_reads
            direction = dialog.get_by_role("textbox", name="生成方向（可选）", exact=True)
            direction.fill("资料不足")
            dialog.get_by_role("button", name="生成图谱预览", exact=True).click()
            expect(dialog.get_by_role("alert")).to_have_text("现有章节不足以生成图谱")
            expect(dialog.get_by_role("button", name="替换图谱", exact=True)).to_have_count(0)
            direction.fill("核对退款条件")
            dialog.get_by_role("button", name="生成图谱预览", exact=True).click()
            expect(dialog.get_by_role("region", name="图谱预览", exact=True)).to_contain_text("缺少已核验的退款规则")
            expect(dialog).to_contain_text("生成依据 图谱资料快照")
            expect(dialog).not_to_contain_text("graph-source-")
            generated_views = dialog.get_by_role("group", name="图谱预览视图")
            generated_views.get_by_role("button", name="数据变化", exact=True).click()
            expect(dialog.get_by_text("当前范围暂无可读取的数据变化。", exact=True)).to_be_visible()
            generated_views.get_by_role("button", name="业务流程", exact=True).click()
            expect(dialog.get_by_role("button", name="替换图谱", exact=True)).to_be_disabled()
            page.set_viewport_size({"width": 390, "height": 720})
            dialog.get_by_role("button", name="全屏查看", exact=True).click()
            expect(fullscreen.get_by_role("button", name="退出全屏", exact=True)).to_be_visible()
            assert fullscreen.evaluate("frame => frame.clientWidth === innerWidth && frame.clientHeight === innerHeight")
            fullscreen.get_by_role("button", name="退出全屏", exact=True).click()
            expect(dialog.get_by_role("button", name="全屏查看", exact=True)).to_be_focused()
            assert dialog.evaluate("""dialog => {
                const { left, right, height } = dialog.getBoundingClientRect();
                return left >= 0 && right <= innerWidth && height <= innerHeight &&
                    dialog.scrollWidth <= dialog.clientWidth &&
                    dialog.querySelector('header h2').scrollWidth <= dialog.querySelector('header h2').clientWidth;
            }""")
            dialog.get_by_role("button", name="关闭", exact=True).click()
            page.set_viewport_size({"width": 1330, "height": 840})
            assert not replacements
            expect(page.get_by_role("heading", name="测试菜单关联图谱", exact=True)).to_be_visible()
            generation_button.click()
            dialog.get_by_role("button", name="替换整张图谱", exact=True).click()
            dialog.get_by_role("button", name="生成图谱预览", exact=True).click()
            dialog.get_by_role("checkbox", name="确认替换此版本的已有图谱", exact=True).check()
            dialog.get_by_role("button", name="替换图谱", exact=True).click()
            expect(dialog).to_have_count(0)
            assert replacements == [{"analysis_set_id": aid, "preview_id": "preview-1", "replace_existing": True}]
            assert generated[1] == {"analysis_set_id": aid, "instruction": "核对退款条件", "operation": "replace"}
            expect(pilot_module).to_have_text("试点菜单")
            scenarios = page.get_by_role("group", name="业务场景")
            other_scenario = scenarios.get_by_role("button", name="初始场景", exact=True)
            scan_scenario = scenarios.get_by_role("button", name="扫码收款", exact=True)
            scan_scenario.click()
            expect(scan_scenario).to_have_attribute("aria-pressed", "true")
            expect(other_scenario).to_have_attribute("aria-pressed", "false")
            details = page.get_by_role("complementary", name="选中项详情")
            canvas = page.get_by_role("region", name="业务流程节点画布", exact=True)
            all_nodes_fit = """() => {
                const pane = document.querySelector('.business-graph-canvas-pane');
                const nodes = pane?.querySelectorAll('.business-graph-canvas-node');
                if (!nodes?.length) return false;
                const bounds = pane.getBoundingClientRect();
                return [...nodes].every(node => {
                    const box = node.getBoundingClientRect();
                    return box.width > 0 && box.left >= bounds.left + 2 && box.top >= bounds.top + 2 &&
                        box.right <= bounds.right - 2 && box.bottom <= bounds.bottom - 2;
                });
            }"""
            branch = canvas.locator('[data-node-id="step:pending"]')
            expect(branch).to_be_visible()
            page.wait_for_function(all_nodes_fit)
            long_node = canvas.locator('[data-node-id="step:check"]')
            expect(long_node.locator("strong")).to_have_text(long_step)
            assert long_node.evaluate("""node => {
                const title = node.querySelector('strong');
                return title.scrollWidth <= title.clientWidth + 1 &&
                    title.getBoundingClientRect().bottom <= node.getBoundingClientRect().bottom &&
                    node.scrollHeight <= node.clientHeight + 1;
            }""")
            caption = canvas.locator(".business-graph-canvas-edge-label").filter(has_text=long_condition)
            expect(caption).to_have_text(long_condition)
            expect(caption).to_be_visible()
            assert caption.evaluate("""button => {
                const label = button.getBoundingClientRect();
                const canvas = button.closest('.business-graph-canvas-pane');
                const pane = canvas.getBoundingClientRect();
                if (label.left < pane.left || label.top < pane.top || label.right > pane.right || label.bottom > pane.bottom)
                    return false;
                return [...canvas.querySelectorAll('.business-graph-canvas-node')].every(node => {
                    const box = node.getBoundingClientRect();
                    return label.right <= box.left || label.left >= box.right ||
                        label.bottom <= box.top || label.top >= box.bottom;
                });
            }""")
            viewport = canvas.locator(".react-flow__viewport")
            original_transform = viewport.evaluate("element => element.style.transform")
            locate = canvas.get_by_role("button", name="定位选中项", exact=True)
            fit = canvas.get_by_role("button", name="显示完整画布", exact=True)

            def locate_and_restore(node):
                route = page.url
                locate.press("Enter")
                expect(locate).to_be_focused()
                assert node.evaluate("""node => {
                    const pane = node.closest('.business-graph-canvas-pane').getBoundingClientRect();
                    const box = node.getBoundingClientRect();
                    const scale = new DOMMatrix(getComputedStyle(node.closest('.react-flow__viewport')).transform).a;
                    return scale >= 1 && Math.abs(box.left + box.width/2 - pane.left - pane.width/2) < 2 &&
                        Math.abs(box.top + box.height/2 - pane.top - pane.height/2) < 2;
                }""")
                assert page.url == route
                fit.press("Enter")
                page.wait_for_function(all_nodes_fit)

            expect(branch).to_have_attribute("data-neighbor", "downstream")
            expect(caption).to_have_attribute("data-direction", "downstream")
            locate_and_restore(long_node)
            caption.press("Enter")
            expect(caption).to_have_attribute("aria-pressed", "true")
            locate_and_restore(branch)
            branch.click()
            expect(long_node).to_have_attribute("data-neighbor", "upstream")
            expect(caption).to_have_attribute("data-direction", "upstream")
            expect(canvas.locator('[data-node-id="step:initial"]')).not_to_have_attribute("data-neighbor", "downstream")
            assert canvas.locator(".react-flow__edge-path").evaluate_all("""edges =>
                edges.some(path => path.style.strokeWidth === '3.2' && path.hasAttribute('marker-end')) &&
                edges.some(path => path.style.opacity === '0.25')""")
            expect(branch).to_have_attribute("aria-pressed", "true")
            assert branch.evaluate("""node => {
                const style = getComputedStyle(node);
                const rgb = value => value.match(/\\d+/g).slice(0, 3).map(Number);
                const [r, g, b] = rgb(style.borderColor);
                return rgb(style.backgroundColor).every(v => v > 220) &&
                    rgb(style.color).every(v => v < 100) && r > g && g > b;
            }""")
            expect(details.get_by_role("heading", name="收款待确认", exact=True)).to_be_visible()
            assert viewport.evaluate("element => element.style.transform") == original_transform
            pane = canvas.locator(".business-graph-canvas-pane")
            box = pane.bounding_box()
            assert box is not None
            cursor = [box["x"] + box["width"] * 0.4, box["y"] + box["height"] * 0.45]
            wheel_view = """([x, y]) => {
                const view = document.querySelector('.react-flow__viewport');
                const scale = new DOMMatrixReadOnly(getComputedStyle(view).transform).a;
                const bounds = view.getBoundingClientRect();
                return {
                    zoom: scale,
                    x: (x - bounds.left) / scale,
                    y: (y - bounds.top) / scale,
                    scroll: [window.scrollY, view.closest('.business-graph').scrollTop],
                };
            }"""
            selected_url = page.url
            page.mouse.move(*cursor)
            before_wheel = page.evaluate(wheel_view, cursor)
            page.mouse.wheel(0, -120)
            page.wait_for_function(
                "zoom => new DOMMatrixReadOnly(getComputedStyle(document.querySelector('.react-flow__viewport')).transform).a > zoom",
                arg=before_wheel["zoom"],
                timeout=5000,
            )
            zoomed_in = page.evaluate(wheel_view, cursor)
            page.mouse.wheel(0, 120)
            page.wait_for_function(
                "zoom => new DOMMatrixReadOnly(getComputedStyle(document.querySelector('.react-flow__viewport')).transform).a < zoom",
                arg=zoomed_in["zoom"],
                timeout=5000,
            )
            zoomed_out = page.evaluate(wheel_view, cursor)
            for position in (zoomed_in, zoomed_out):
                assert abs(position["x"] - before_wheel["x"]) < 1
                assert abs(position["y"] - before_wheel["y"]) < 1
                assert position["scroll"] == before_wheel["scroll"]
            assert abs(zoomed_out["zoom"] - before_wheel["zoom"]) < 0.01
            page.mouse.wheel(0, 120)
            page.wait_for_function(
                "zoom => new DOMMatrixReadOnly(getComputedStyle(document.querySelector('.react-flow__viewport')).transform).a < zoom",
                arg=before_wheel["zoom"] * 0.95,
                timeout=5000,
            )
            for _ in range(3):
                page.mouse.wheel(0, 1200)
            next_frame = "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
            page.evaluate(next_frame)
            clamped = page.evaluate(wheel_view, cursor)
            assert before_wheel["zoom"] * 0.50 <= clamped["zoom"] < before_wheel["zoom"] * 0.75
            page.mouse.wheel(0, 1200)
            page.evaluate(next_frame)
            assert abs(page.evaluate(wheel_view, cursor)["zoom"] - clamped["zoom"]) < 0.01
            assert clamped["scroll"] == before_wheel["scroll"]
            for _ in range(3):
                page.mouse.wheel(0, -1200)
            page.wait_for_function(
                "zoom => new DOMMatrixReadOnly(getComputedStyle(document.querySelector('.react-flow__viewport')).transform).a > zoom",
                arg=clamped["zoom"],
            )
            assert page.evaluate(wheel_view, cursor)["zoom"] <= 1.81
            canvas.get_by_role("button", name="显示完整画布", exact=True).click()
            page.wait_for_function(all_nodes_fit)
            assert abs(page.evaluate(wheel_view, cursor)["zoom"] - before_wheel["zoom"]) < 0.01
            assert page.url == selected_url
            expect(branch).to_have_attribute("aria-pressed", "true")
            expect(details.get_by_role("heading", name="收款待确认", exact=True)).to_be_visible()
            locate.press("Enter")
            inline_transform = viewport.evaluate("element => element.style.transform")
            canvas.get_by_role("button", name="全屏查看", exact=True).press("Enter")
            expect(fullscreen.get_by_role("button", name="退出全屏", exact=True)).to_be_focused()
            page.wait_for_function(all_nodes_fit)
            floating = fullscreen.get_by_role("region", name="节点详情浮窗", exact=True)
            launcher = fullscreen.get_by_role("button", name="打开节点详情", exact=True)
            expect(launcher).to_have_attribute("aria-expanded", "false")
            expect(floating).not_to_be_visible()
            icon = launcher.bounding_box()
            pane_bounds = canvas.locator(".business-graph-canvas-pane").bounding_box()
            assert icon and pane_bounds and icon["width"] == icon["height"] == 44
            assert abs(icon["x"] + icon["width"] - pane_bounds["x"] - pane_bounds["width"] + 16) < 2
            launcher.press("Enter")
            collapse = floating.get_by_role("button", name="收起节点详情", exact=True)
            expect(collapse).to_be_focused()
            expect(floating.get_by_role("heading", name="收款待确认", exact=True)).to_be_visible()
            original = floating.bounding_box()
            assert original and original["x"] + original["width"] >= page.viewport_size["width"] - 20
            assert original["y"] >= fullscreen.locator("header").first.bounding_box()["height"]
            fullscreen_transform = viewport.evaluate("element => element.style.transform")

            def drag(handle, dx, dy):
                size = handle.bounding_box()
                assert size
                x, y = size["x"] + size["width"] / 2, size["y"] + size["height"] / 2
                page.mouse.move(x, y)
                page.mouse.down()
                page.mouse.move(x + dx, y + dy, steps=8)
                page.mouse.up()

            grip = floating.get_by_role("button", name=re.compile("移动节点详情"))
            drag(grip, -190, 40)
            moved = floating.bounding_box()
            assert moved and abs(moved["x"] - original["x"] + 190) < 2 and abs(moved["y"] - original["y"] - 40) < 2
            resize = floating.get_by_role("button", name=re.compile("调整节点详情大小.*右下"))
            drag(resize, 80, 60)
            resized = floating.bounding_box()
            assert resized and abs(resized["width"] - moved["width"] - 80) < 2
            assert abs(resized["height"] - moved["height"] - 60) < 2
            assert viewport.evaluate("element => element.style.transform") == fullscreen_transform
            collapse.click()
            expect(floating).not_to_be_visible()
            expect(launcher).to_be_focused()
            launcher.click()
            expect(floating).to_be_visible()
            assert floating.bounding_box() == resized
            fullscreen.get_by_role("button", name="放大画布", exact=True).click()
            page.keyboard.press("Escape")
            expect(canvas.get_by_role("button", name="全屏查看", exact=True)).to_be_focused()
            expect(details.get_by_role("heading", name="收款待确认", exact=True)).to_be_visible()
            assert viewport.evaluate("element => element.style.transform") == inline_transform
            assert page.url == selected_url
            expect(branch).to_have_attribute("aria-pressed", "true")
            fit.press("Enter")
            page.wait_for_function(all_nodes_fit)
            flow_tab = page.get_by_role("button", name="业务流程", exact=True)
            impact_tab = page.get_by_role("button", name="影响范围", exact=True)
            effect_node = canvas.locator('[data-node-id="effect:read-order"]')
            expect(page.get_by_role("button", name="数据与下游影响", exact=True)).to_have_count(0)
            expect(effect_node).to_have_count(0)
            flow_transform = viewport.evaluate("element => element.style.transform")
            impact_tab.click()
            expect(impact_tab).to_have_attribute("aria-current", "page")
            expect(effect_node).to_be_visible()
            all_connections = canvas.get_by_role("checkbox", name="显示全部影响连线")
            data_edge = canvas.get_by_test_id("rf__edge-data:read-order")
            expect(all_connections).not_to_be_checked()
            expect(data_edge).to_have_count(1)
            long_node.click()
            expect(data_edge).to_have_count(0)
            all_connections.check()
            expect(data_edge).to_have_count(1)
            all_connections.uncheck()
            expect(data_edge).to_have_count(0)
            branch.click()
            expect(data_edge).to_have_count(1)
            expect(page.locator(".business-graph-impact")).to_have_count(0)
            page.wait_for_function(all_nodes_fit)
            overview_transform = viewport.evaluate("element => element.style.transform")
            canvas.get_by_role("button", name="显示完整画布", exact=True).click()
            page.wait_for_function(
                "transform => document.querySelector('.react-flow__viewport').style.transform === transform",
                arg=overview_transform,
            )
            effect_node.click()
            expect(details.get_by_role("heading", name="原订单", exact=True)).to_be_visible()
            expect(details).to_contain_text("读取原订单状态")
            effect_route = parse_qs(urlsplit(page.url).fragment)
            assert effect_route["effect"] == ["read-order"] and effect_route["panel"] == ["impact"]
            locate_and_restore(effect_node)
            before_export = viewport.evaluate("element => element.style.transform")
            export_url = page.url
            more.click()
            with page.expect_download(timeout=10000) as export:
                page.get_by_role("button", name="导出 PNG", exact=True).click()
            image = export.value
            assert image.suggested_filename.endswith(".png")
            assert "测试菜单关联图谱" in image.suggested_filename and "扫码收款" in image.suggested_filename
            png = image.path().read_bytes()
            assert png.startswith(b"\x89PNG\r\n\x1a\n") and png[12:16] == b"IHDR"
            assert int.from_bytes(png[16:20], "big") > 200 and int.from_bytes(png[20:24], "big") > 100
            assert viewport.evaluate("element => element.style.transform") == before_export
            assert page.url == export_url
            expect(details.get_by_role("heading", name="原订单", exact=True)).to_be_visible()

            legacy_hash = urlencode({**effect_route, "panel": ["flow"]}, doseq=True)
            page.evaluate("hash => { location.hash = hash; }", legacy_hash)
            expect(page).to_have_url(re.compile(r"panel=flow"))
            expect(impact_tab).to_have_attribute("aria-current", "page")
            expect(effect_node).to_have_attribute("aria-pressed", "true")
            page.go_back()
            expect(page).to_have_url(export_url)
            flow_tab.click()
            expect(flow_tab).to_have_attribute("aria-current", "page")
            expect(effect_node).to_have_count(0)
            expect(details.get_by_role("heading", name="收款待确认", exact=True)).to_be_visible()
            page.wait_for_function(
                "transform => document.querySelector('.react-flow__viewport')?.style.transform === transform",
                arg=flow_transform,
            )
            details.get_by_text("读取资料（1）", exact=True).click()
            details.get_by_role("button", name="读取 原订单", exact=True).click()
            expect(impact_tab).to_have_attribute("aria-current", "page")
            expect(effect_node).to_have_attribute("aria-pressed", "true")
            assert parse_qs(urlsplit(page.url).fragment)["panel"] == ["impact"]
            flow_tab.click()
            page.locator(".graph-view-options summary").click()
            page.get_by_role("button", name="切换为列表", exact=True).click()
            node = page.get_by_role("button", name=f"试点菜单 {long_step}", exact=True)
            expect(node).to_be_visible()
            assert node.evaluate("(node) => node.scrollWidth <= node.clientWidth")
            documents = details.get_by_role("region", name="关联文档")
            prototypes = details.get_by_role("region", name="关联原型")
            edge = page.get_by_role("button", name="查看连线", exact=False)
            for width in (1330, 390):
                page.set_viewport_size({"width": width, "height": 840})
                first_button = other_scenario.bounding_box()
                second_button = scan_scenario.bounding_box()
                for dimension in ("y", "width", "height"):
                    assert first_button[dimension] == second_button[dimension]
                assert edge.evaluate("""(edge, vertical) => {
                    const source = edge.parentElement.previousElementSibling.lastElementChild.getBoundingClientRect();
                    const target = edge.nextElementSibling.getBoundingClientRect();
                    const control = edge.getBoundingClientRect();
                    const icon = edge.querySelector('svg').getBoundingClientRect();
                    const label = edge.querySelector('small').getBoundingClientRect();
                    const before = vertical ? 'top' : 'left';
                    const after = vertical ? 'bottom' : 'right';
                    const midpoint = (source[after] + target[before]) / 2;
                    return control[before] > source[after] && control[after] < target[before] &&
                        [control, icon, label].every(rect =>
                            Math.abs((rect[before] + rect[after]) / 2 - midpoint) <= 1
                        );
                }""", width == 390)
            page.locator(".graph-view-options summary").click()
            page.get_by_role("button", name="切换为画布", exact=True).click()
            canvas.get_by_role("button", name="全屏查看", exact=True).click()
            expect(fullscreen.get_by_role("button", name="退出全屏", exact=True)).to_be_visible()
            fullscreen.get_by_role("button", name="退出全屏", exact=True).click()
            page.locator(".graph-view-options summary").click()
            page.get_by_role("button", name="切换为列表", exact=True).click()
            expect(edge).to_be_visible()
            page.set_viewport_size({"width": 1330, "height": 840})
            edge.click()
            expect(edge).to_have_attribute("aria-pressed", "true")
            expect(documents.get_by_role("button", name="原单核对", exact=False)).to_be_visible()
            expect(prototypes).to_have_count(0)
            expect(scenarios.get_by_role("button", name="收款待确认")).to_have_count(0)
            main_path = page.get_by_role("list", name="主路径", exact=True)
            expect(main_path.get_by_text("收款待确认", exact=True)).to_have_count(0)
            branch_summary = page.locator(".business-graph-branches > button")
            expect(branch_summary).to_contain_text("收款待确认")
            branch_summary.click()
            page.get_by_role("button", name="查看目标步骤 收款待确认", exact=True).click()
            expect(details.get_by_role("heading", name="收款待确认", exact=True)).to_be_visible()
            page.locator(".graph-view-options summary").click()
            page.get_by_role("button", name="查看全部数据变化", exact=True).click()
            expect(page.get_by_role("region", name="数据变化表")).to_contain_text("收款待确认 · 分支")
            page.get_by_role("button", name="业务流程", exact=True).click()
            node.click()
            # Native details hide descendants but do not normally defer their rendering.
            expect(details.locator('[aria-label="此步骤的分支"]')).to_have_count(0)
            details.get_by_role("button", name="详情", exact=True).click()
            node_dialog = page.get_by_role("dialog", name=re.compile("节点详情"))
            expect(node_dialog.get_by_role("img", name="Mermaid 图表")).to_have_count(2, timeout=15000)
            node_dialog.get_by_role("button", name="分支与影响").click()
            expect(node_dialog.get_by_role("region", name="此步骤的分支").get_by_role(
                "button", name="收款待确认", exact=False,
            )).to_be_visible()
            node_dialog.get_by_role("button", name="最大化窗口").click()
            page.keyboard.press("Escape")
            expect(node_dialog).to_have_count(0)
            expect(prototypes.get_by_role("button", name="打开详情原型", exact=True)).to_be_visible()
            expect(documents.get_by_role("button")).to_have_count(1)
            expect(prototypes.get_by_role("button")).to_have_count(1)
            page.get_by_role("button", name="影响范围", exact=True).click()
            graph_hash = parse_qs(urlsplit(page.url).fragment)
            assert graph_hash["release"] == [new_release_id] and graph_hash["step"] == ["check"]
            original_url = page.url
            document_source = documents.get_by_role("button", name="原单核对", exact=False)
            page.locator(".graph-view-options summary").click()
            page.get_by_role("button", name="切换为画布", exact=True).click()
            canvas.get_by_role("button", name="全屏查看", exact=True).click()
            fullscreen.get_by_role("button", name="打开节点详情", exact=True).click()
            expect(fullscreen.get_by_role("complementary", name="选中项详情")).to_be_visible()
            document_source.click()
            document_preview = page.get_by_role("dialog", name="关联文档预览", exact=True)
            expect(document_preview.locator("#section-" + section_id)).to_be_in_viewport()
            expect(document_preview.locator("header")).to_have_css("background-color", "rgb(246, 247, 251)")
            page.keyboard.press("Escape")
            expect(document_preview).to_have_count(0)
            expect(document_source).to_be_focused()
            page.keyboard.press("Escape")
            expect(fullscreen).to_have_count(0)
            page.locator(".graph-view-options summary").click()
            page.get_by_role("button", name="切换为列表", exact=True).click()
            document_source.scroll_into_view_if_needed()
            graph_scroll = page.locator(".business-graph").evaluate("node => node.scrollTop")
            document_source.click()
            document_preview = page.get_by_role("dialog", name="关联文档预览", exact=True)
            expect(document_preview.locator("#section-" + section_id)).to_be_in_viewport()
            assert page.url == original_url
            page.go_back()
            expect(document_preview).to_have_count(0)
            expect(document_source).to_be_focused()
            assert page.url == original_url
            assert page.locator(".business-graph").evaluate("node => node.scrollTop") == graph_scroll
            document_source.click()
            document_preview.get_by_role("button", name="打开文档原文", exact=True).click()
            expect(page.locator("#section-" + section_id)).to_be_in_viewport()
            expect(page.get_by_role("status").filter(has_text="已定位到指定章节")).to_be_visible()
            assert page.locator("header.topbar").bounding_box()["y"] == 0
            assert page.evaluate("window.scrollY") == 0
            page.get_by_role("button", name="返回图谱", exact=True).click()
            expect(page.get_by_role("heading", name="测试菜单关联图谱", exact=True)).to_be_visible()
            assert parse_qs(urlsplit(page.url).fragment) == graph_hash
            prototype_source = prototypes.get_by_role("button", name="打开详情原型", exact=True)
            prototype_requests = []
            def record_prototype(request):
                if "/interactive/packages/" in request.url and "/content?" in request.url:
                    prototype_requests.append(request.url)
            page.on("request", record_prototype)
            preview_route = "**/interactive/previews/read"
            page.route(preview_route, lambda route: route.fulfill(json={
                "data": {"status": "available"},
                "image_base64": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jR9sAAAAASUVORK5CYII=",
            }))
            prototype_source.click()
            prototype_preview = page.get_by_role("dialog", name="关联原型预览", exact=True)
            expect(prototype_preview.get_by_role("img", name="打开详情原型", exact=True)).to_be_visible()
            assert not prototype_requests
            prototype_preview.get_by_role("button", name="返回图谱", exact=True).click()
            expect(prototype_preview).to_have_count(0)
            expect(prototype_source).to_be_focused()
            assert page.url == original_url
            page.unroute(preview_route)

            prototype_source.click()
            preview_frame = prototype_preview.frame_locator('iframe[title="只读原型预览"]').frame_locator("#material").frame_locator("#actualPage")
            expect(preview_frame.get_by_role("heading", name="收款详情", exact=True)).to_be_visible(timeout=10000)
            expect(prototype_preview.get_by_role("button", name="打开原型", exact=True)).to_be_visible()
            assert page.url == original_url
            assert prototype_preview.locator(".business-graph-preview-runtime").evaluate("node => node.inert")
            page.keyboard.press("Escape")
            expect(prototype_preview).to_have_count(0)
            expect(prototype_source).to_be_focused()
            assert page.url == original_url
            prototype_source.click()
            prototype_preview.get_by_role("button", name="打开原型", exact=True).click()
            expect(prototype.get_by_role("heading", name="收款详情", exact=True)).to_be_visible()
            assert len(prototype_requests) <= 1
            page.remove_listener("request", record_prototype)
            expect(page.locator(".navigation-feedback")).to_have_count(0)
            expect(entry).to_have_count(0)
            page.get_by_role("button", name="返回图谱", exact=True).click()
            expect(page.get_by_role("heading", name="测试菜单关联图谱", exact=True)).to_be_visible()
            assert parse_qs(urlsplit(page.url).fragment) == graph_hash
            page.get_by_role("button", name="返回试点菜单", exact=True).click()
            expect(entry).to_be_visible(timeout=10000)
            assert parse_qs(urlsplit(page.url).fragment)["analysis"] == [aid]
            page.goto(location(url, unpopulated))
            entry.click()
            page.get_by_role("dialog", name="关联图谱预览").get_by_role("button", name="进入图谱").click()
            expect(page.get_by_role("status").filter(has_text="该模块暂无可查看的图谱资料")).to_be_visible()
            page.goto(location(url, same_name))
            expect(page.get_by_role("combobox", name="当前原型包")).to_have_value(same_name.package["package_key"])
            expect(page.locator(".navigation-feedback")).to_have_count(0)
            expect(entry).to_have_count(0)
            page.goto(location(url, exact, saved=True))
            expect(entry).to_be_visible()
            saved_prototype_location = parse_qs(urlsplit(page.url).fragment)
            with page.expect_response(lambda response: "/gaps/overview?" in response.url and "summary=true" in response.url) as saved_first:
                studio_primary_action(page, "图谱").click()
            assert parse_qs(urlsplit(saved_first.value.url).query) == {"release_id": [release_id], "summary": ["true"]}
            expect(pilot_module).to_have_attribute("aria-current", "page")
            expect(page.get_by_role("heading", name="测试菜单关联图谱", exact=True)).to_be_visible()
            saved_opened = parse_qs(urlsplit(page.url).fragment)
            assert saved_opened["view"] == ["business-graph"] and saved_opened["graph"] == ["browser-pilot"]
            assert saved_opened["release"] == [release_id] and "analysis" not in saved_opened
            page.go_back()
            expect(entry).to_be_visible()
            assert parse_qs(urlsplit(page.url).fragment) == saved_prototype_location
            entry.click()
            page.get_by_role("dialog", name="关联图谱预览").get_by_role("button", name="进入图谱").click()
            with page.expect_response(lambda response: "/gaps/overview?" in response.url and "summary=true" not in response.url) as saved_gaps:
                more.click()
                gap_button.click()
            assert parse_qs(urlsplit(saved_gaps.value.url).query) == {"release_id": [release_id]}
            gap_dialog.get_by_role("button", name="关闭图谱资料缺口", exact=True).click()
            generation_button.click()
            assert generation_reads[-1] == {"release_id": [release_id]}
            dialog.get_by_role("button", name="替换整张图谱", exact=True).click()
            dialog.get_by_role("button", name="生成图谱预览", exact=True).click()
            expect(dialog.get_by_role("region", name="图谱预览", exact=True)).to_be_visible()
            assert generated[-1] == {"release_id": release_id, "instruction": "", "operation": "replace"}
            dialog.get_by_role("button", name="关闭", exact=True).click()
            old_saved_bookmark = {"project": pid, "release": release_id, "view": "business-graphs", "graph_tab": "directory"}
            page.goto(url + "/?graph_diagnostic=1#" + urlencode(old_saved_bookmark))
            expect(page.get_by_role("heading", name="测试菜单关联图谱", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="返回图谱目录", exact=True)).to_have_count(0)
            expect(generation_button).to_be_visible()
            assert generation_reads[-1] == {"release_id": [release_id]}
            for width in (320, 390, 790):
                page.set_viewport_size({"width": width, "height": 840})
                assert page.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")

            page.set_viewport_size({"width": 1330, "height": 840})
            page.goto(location(url, exact))
            entry.click()
            page.get_by_role("dialog", name="关联图谱预览").get_by_role("button", name="进入图谱").click()
            expect(pending_module).to_be_visible()
            prototype_graph = parse_qs(urlsplit(page.url).fragment)
            pending_module.click()
            expect(page.get_by_role("heading", name="另一菜单", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="返回图谱目录", exact=True)).to_have_count(0)
            page.go_back()
            expect(page.get_by_role("heading", name="测试菜单关联图谱", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="返回试点菜单", exact=True)).to_be_visible()
            assert parse_qs(urlsplit(page.url).fragment) == prototype_graph

            page.set_viewport_size({"width": 390, "height": 840})
            direct_saved_graph = {
                "project": pid, "release": release_id, "view": "business-graph", "graph": "browser-pilot",
                "scenario": "second", "step": "check",
            }
            page.goto(url + "/?switcher=saved#" + urlencode(direct_saved_graph))
            expect(page.get_by_role("heading", name="测试菜单关联图谱", exact=True)).to_be_visible()
            mobile_switch = page.get_by_role("button", name="切换图谱模块", exact=True)
            expect(mobile_switch).to_have_attribute("aria-expanded", "false")
            expect(module_search).to_be_hidden()
            mobile_switch.click()
            expect(mobile_switch).to_have_attribute("aria-expanded", "true")
            expect(module_search).to_be_visible()
            pending_module.click()
            expect(page.get_by_role("heading", name="另一菜单", exact=True)).to_be_visible()
            expect(mobile_switch).to_have_attribute("aria-expanded", "false")
            historical_location = parse_qs(urlsplit(page.url).fragment)
            assert historical_location["release"] == [release_id] and historical_location["graph"] == ["another-menu"]
            assert {"analysis", "scenario", "step", "edge"}.isdisjoint(historical_location)
            assert page.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")
            expect(page.get_by_role("button", name="返回图谱目录", exact=True)).to_have_count(0)

            page.goto(url + "/?version=saved#" + urlencode({**direct_saved_graph, "panel": "data"}))
            expect(page.locator(".business-graph-title")).to_contain_text(
                "历史版本（只读） · " + published["release_no"],
            )
            expect(module_list.get_by_role("combobox", name="图谱版本", exact=True)).to_have_count(0)
            expect(page.locator("header.topbar")).not_to_contain_text("知识快照（只读）")
            mobile_switch.click()
            expect(pilot_module).to_have_text("试点菜单")
            # An explicit saved-version link still keeps its selected graph.
            next_graph = {key: value for key, value in direct_saved_graph.items() if key != "step"}
            page.goto(url + "/?version=next#" + urlencode({**next_graph, "release": new_release_id, "panel": "data"}))
            expect(page.locator(".business-graph-title")).to_contain_text(
                "历史版本（只读） · " + next_release["release_no"],
            )
            switched = parse_qs(urlsplit(page.url).fragment)
            assert switched["view"] == ["business-graph"] and switched["release"] == [new_release_id]
            assert switched["graph"] == ["browser-pilot"] and switched["scenario"] == ["second"]
            assert switched["panel"] == ["data"] and "step" not in switched
            assert page.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")
            page.locator(".contextbar").get_by_role("button", name="返回工作草稿", exact=True).click()
            expect(page).to_have_url(re.compile(rf"analysis={aid}(?:&|$)"))

            page.set_viewport_size({"width": 1330, "height": 840})
            page.goto(location(url, exact))
            expect(entry).to_be_visible()
            overview_pattern = "**/gaps/overview?*"

            def pending_first_overview(request):
                response = request.fetch()
                overview = response.json()
                overview["data"]["modules"].reverse()
                request.fulfill(response=response, json=overview)

            page.route(overview_pattern, pending_first_overview)
            studio_primary_action(page, "图谱").click()
            expect(pilot_module).to_have_attribute("aria-current", "page")
            expect(page.get_by_role("heading", name="测试菜单关联图谱", exact=True)).to_be_visible()
            assert parse_qs(urlsplit(page.url).fragment)["graph"] == ["browser-pilot"]
            page.go_back()
            expect(entry).to_be_visible()
            page.unroute(overview_pattern, pending_first_overview)
            page.route(overview_pattern, lambda request: request.fulfill(json={"data": {
                "analysis_set_id": aid, "module_count": 0, "available_count": 0, "gap_count": 0, "modules": [],
            }}))
            studio_primary_action(page, "图谱").click()
            expect(page.get_by_role("status").filter(has_text="当前范围暂无可读图谱。")).to_be_visible()
            expect(page.get_by_role("button", name="打开图谱管理", exact=True)).to_be_visible()
            assert parse_qs(urlsplit(page.url).fragment) == {"project": [pid], "analysis": [aid], "view": ["business-graphs"]}
            page.unroute(overview_pattern)

            # A graph selected from the draft can borrow an archived release.
            # Global navigation must open the draft even after a refresh.
            page.goto(location(url, exact))
            expect(entry).to_be_visible()
            studio_primary_action(page, "图谱").click()
            expect(page.get_by_role("heading", name="测试菜单关联图谱", exact=True)).to_be_visible()
            expect(page.locator(".business-graph-title")).to_contain_text("当前工作区")
            expect(page.locator("header.topbar")).not_to_contain_text("知识快照（只读）")
            assert parse_qs(urlsplit(page.url).fragment).get("release")
            page.reload()
            expect(page.get_by_role("heading", name="测试菜单关联图谱", exact=True)).to_be_visible()
            studio_menu_action(page, "知识管理").click()
            page.get_by_role("navigation", name="知识管理分类").get_by_role("button", name="自动维护").click()
            expect(page.locator(".contextbar")).to_contain_text("当前工作草稿")
            expect(page).to_have_url(re.compile(rf"analysis={aid}(?:&|$)"))
            working = parse_qs(urlsplit(page.url).fragment)
            assert working["analysis"] == [aid] and "release" not in working

            # Direct historical links keep the requested release unless the
            # reader explicitly returns to the working draft.
            page.goto(url + "/?archive=explicit#" + urlencode(direct_saved_graph))
            expect(page.get_by_role("heading", name="测试菜单关联图谱", exact=True)).to_be_visible()
            studio_menu_action(page, "知识管理").click()
            page.get_by_role("navigation", name="知识管理分类").get_by_role("button", name="自动维护").click()
            expect(page.locator(".contextbar")).to_contain_text("固定保存版")
            assert parse_qs(urlsplit(page.url).fragment)["release"] == [release_id]
            page.set_viewport_size({"width": 390, "height": 840})
            exit_snapshot = page.locator(".contextbar").get_by_role("button", name="返回工作草稿", exact=True)
            expect(exit_snapshot).to_be_in_viewport()
            exit_snapshot.click()
            expect(page.locator(".contextbar")).to_contain_text("当前工作草稿")
            expect(page).to_have_url(re.compile(rf"analysis={aid}(?:&|$)"))
            working = parse_qs(urlsplit(page.url).fragment)
            assert working["analysis"] == [aid] and "release" not in working
            # A fresh directory shows the registered page before loading the runtime.
            page.goto(url + "/?prototype=directory#" + urlencode({"project": pid, "analysis": aid, "view": "prototypes"}))
            prototype_directory = page.get_by_role("region", name="原型目录")
            expect(prototype_directory).to_be_visible()
            expect(page.locator('iframe[title="原 HTML 原型"]')).to_have_count(0)
            prototype_directory.get_by_role("combobox", name="选择原型包").select_option(exact.package["package_key"])
            prototype_directory.get_by_role("searchbox", name="搜索原型页面").fill("收款详情")
            prototype_directory.get_by_role("button", name="搜索", exact=True).click()
            prototype_directory.get_by_role("button", name="收款详情", exact=True).click()
            expect(prototype.get_by_role("heading", name="收款详情", exact=True)).to_be_visible()
            assert parse_qs(urlsplit(page.url).fragment)["page_ref"] == [detail.page["page_ref"]]
            page.get_by_role("button", name="返回原型目录", exact=True).click()
            expect(prototype_directory).to_be_visible()
            page.get_by_role("button", name="搜索知识", exact=True).click()
            search = page.get_by_role("dialog", name="检索知识")
            search.get_by_role("button", name="业务图谱", exact=True).click()
            search.get_by_role("searchbox").fill("试点菜单")
            search.get_by_role("button", name=re.compile("试点菜单")).click()
            expect(page.get_by_role("heading", name="测试菜单关联图谱", exact=True)).to_be_visible()
            expect(mobile_switch).to_have_attribute("aria-expanded", "false")
            mobile_switch.click()
            expect(pilot_module).to_have_attribute("aria-current", "page")
            assert page.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")
            # Simulate an older source release while retaining the real API for
            # catalog, package content and read-only positioning.
            def use_older_source(route):
                response = route.fetch()
                payload = response.json()
                payload["data"]["source_release_id"] = release_id
                route.fulfill(response=response, json=payload)

            page.set_viewport_size({"width": 1330, "height": 840})
            page.route("**/business-graphs/browser-pilot?*", use_older_source)
            page.goto(url + "/?cross=preview#" + urlencode({**direct_saved_graph, "release": new_release_id}))
            expect(prototype_source).to_be_visible()
            before_preview = page.url
            with page.expect_request(lambda request: "/interactive/catalog?" in request.url and
                                     parse_qs(urlsplit(request.url).query).get("release_id") == [release_id]):
                prototype_source.click()
            expect(preview_frame.get_by_role("heading", name="收款详情", exact=True)).to_be_visible(timeout=10000)
            assert page.url == before_preview
            page.keyboard.press("Escape")
            expect(prototype_source).to_be_focused()

            # Delay the next node while the user returns to the already cached
            # one. Highlighting and the old node's sources must not wait for it.
            graph_reads.clear()
            page.on("request", remember_graph_read)
            delayed = "**/scenarios/second/nodes/pending?*"
            held.clear()
            page.route(delayed, lambda route: held.append(route))
            try:
                with page.expect_request(delayed):
                    branch.click()
                expect(details.get_by_role("heading", name="收款待确认", exact=True)).to_be_visible()
                expect(details.get_by_text("正在读取节点资料…")).to_be_visible()
                long_node.click()
                expect(details.get_by_role("heading", name=long_step, exact=True)).to_be_visible()
                expect(prototype_source).to_be_visible()
                assert graph_reads == ["browser-pilot/scenarios/second/nodes/pending"]
            finally:
                for interrupted in held:
                    interrupted.abort()
                page.unroute(delayed)
                page.remove_listener("request", remember_graph_read)
            assert not page_errors
        finally:
            browser.close()
