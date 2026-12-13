"""Exercise the same server-shaped menu hierarchy across Studio graph views."""

from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import expect, sync_playwright

from tests.interactive import test_materials
from tests.interactive.test_native_documents_browser import native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_graph_views_follow_server_menu_groups(materials, tmp_path, monkeypatch):
    web, _, _, _, projects = materials
    pid, aid = projects[0]
    fee_group = {"key": "fees", "label": "收费业务", "order": 5}
    report_group = {"key": "reports", "label": "业务报表", "order": 8}

    def module(key, label, *, group=None, order=None, scenes=(), gaps=()):
        return {
            "graph_key": key,
            "module_label": label,
            "menu": {"label": label, "package_key": "package", "page_ref": "f" * 64},
            "has_graph": True,
            "release_no": "v1",
            "scenarios": [{"key": key, "label": label} for key, label in scenes],
            "gaps": list(gaps),
            "open_gap_count": sum(row["status"] != "已核实" for row in gaps),
            **({"menu_group": group, "menu_order": order} if group else {}),
        }

    missing_rule = {
        "key": "missing", "target_key": "rules", "target_kind": "module", "target_label": "收费规则",
        "question": "审批阈值是什么？", "missing_evidence": "缺少稽核依据", "status": "待补资料",
        "locations": [], "evidence": [],
    }
    rows = [
        module("legacy", "兼容模块"),
        module("summary", "收款汇总", group=report_group, order=0, scenes=[("reconcile", "入账摘要结果")]),
        module("desk", "收费台", group=fee_group, order=30),
        module("rules", "收费规则", group=fee_group, order=2, gaps=[missing_rule]),
    ]
    overview = {
        "analysis_set_id": aid,
        "module_count": len(rows),
        "available_count": len(rows),
        "gap_count": 1,
        "can_analyze": True,
        "modules": rows,
    }
    base = {"project": pid, "analysis": aid}
    direct = "#" + urlencode({**base, "view": "business-graph", "graph": "desk"})
    directory_route = "#" + urlencode({**base, "view": "business-graphs", "graph_tab": "directory"})

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        try:
            page = browser.new_page(viewport={"width": 1320, "height": 880})
            overview_requests = []

            def serve_overview(route):
                params = parse_qs(urlsplit(route.request.url).query)
                overview_requests.append(params)
                data = overview
                if params.get("construction") == ["true"]:
                    data = {**overview, "modules": [{**row, "dependency_status": "current"} for row in rows]}
                route.fulfill(json={"data": data})

            page.route("**/business-graphs/gaps/overview?*", serve_overview)
            page.goto(url + "/" + direct)
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()

            side = page.get_by_role("complementary", name="图谱模块", exact=True)
            tree = side.get_by_role("list", name="可选图谱模块", exact=True)
            fees = tree.get_by_role("button", name="收费业务", exact=True)
            reports = tree.get_by_role("button", name="业务报表", exact=True)
            selected = tree.get_by_role("button", name="收费台", exact=True)
            legacy = tree.get_by_role("button", name="兼容模块", exact=True)
            summary = tree.get_by_role("button", name="收款汇总", exact=True)
            expect(fees).to_have_attribute("aria-expanded", "true")
            expect(reports).to_have_attribute("aria-expanded", "false")
            expect(selected).to_have_attribute("aria-current", "page")
            expect(legacy).to_be_visible()
            expect(tree.locator(":scope > li > button")).to_have_count(3)
            assert tree.locator(":scope > li > button").all_text_contents() == ["收费业务", "业务报表", "兼容模块"]
            assert tree.get_by_role("list", name="收费业务", exact=True).get_by_role("button").all_text_contents() == [
                "收费规则", "收费台",
            ]

            fees.focus()
            fees.press("Space")
            expect(fees).to_have_attribute("aria-expanded", "false")
            expect(selected).to_have_count(0)
            search = side.get_by_role("searchbox", name="搜索图谱模块", exact=True)
            search.fill("收费业务")
            expect(fees).to_have_attribute("aria-expanded", "true")
            expect(selected).to_be_visible()
            expect(reports).to_have_count(0)
            search.fill("")
            expect(fees).to_have_attribute("aria-expanded", "false")
            search.fill("业务报表 摘要结果")
            expect(reports).to_have_attribute("aria-expanded", "true")
            summary.click()
            expect(summary).to_have_attribute("aria-current", "page")
            assert parse_qs(urlsplit(page.url).fragment)["scenario"] == ["reconcile"]
            search.fill("")
            expect(reports).to_have_attribute("aria-expanded", "true")

            page.set_viewport_size({"width": 390, "height": 840})
            disclosure = side.get_by_role("button", name="切换图谱模块", exact=True)
            expect(disclosure).to_have_attribute("aria-expanded", "false")
            disclosure.click()
            expect(reports).to_have_attribute("aria-expanded", "true")
            expect(summary).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")

            page.goto(url + "/" + directory_route)
            page.set_viewport_size({"width": 1320, "height": 880})
            expect(summary).to_have_attribute("aria-current", "page")
            migrated = parse_qs(urlsplit(page.url).fragment)
            assert migrated["graph"] == ["summary"] and migrated["scenario"] == ["reconcile"]
            assert "graph_tab" not in migrated
            expect(page.get_by_role("region", name="关联图谱目录", exact=True)).to_have_count(0)

            nav = page.get_by_role("navigation", name="项目工作区")
            nav.get_by_label("项目管理", exact=True).click()
            nav.get_by_role("button", name="关联管理", exact=True).click()
            page.get_by_role("navigation", name="关联管理分类").get_by_role("button", name="图谱管理", exact=True).click()
            gaps_panel = page.get_by_role("region", name="资料缺口", exact=True)
            gap_tree = gaps_panel.get_by_role("list", name="资料缺口业务分组")
            gap_fees = gap_tree.get_by_role("button", name="收费业务", exact=True)
            gap_reports = gap_tree.get_by_role("button", name="业务报表", exact=True)
            expect(gap_fees).to_have_attribute("aria-expanded", "false")
            expect(gap_fees).to_have_accessible_description("1 个模块 · 1 处待补资料")
            expect(gap_reports).to_have_count(0)
            gaps_panel.get_by_role("combobox", name="筛选模块状态").select_option("all")
            expect(gap_fees).to_have_accessible_description("2 个模块 · 1 处待补资料")
            expect(gap_reports).to_have_attribute("aria-expanded", "false")
            expect(gap_tree.get_by_role("checkbox", name="选择模块：收费规则")).to_have_count(0)
            select_all = gaps_panel.get_by_role("checkbox", name="全选当前结果", exact=True)
            select_fees = gap_tree.get_by_role("checkbox", name="选择分组：收费业务", exact=True)
            all_box = select_all.bounding_box()
            all_text = gaps_panel.get_by_text("全选当前结果", exact=True).bounding_box()
            group_box = select_fees.bounding_box()
            group_row = gap_fees.bounding_box()
            assert abs(all_box["x"] - group_box["x"]) < 1
            assert all_text["x"] >= all_box["x"] + all_box["width"]
            assert abs(all_box["y"] + all_box["height"] / 2 - all_text["y"] - all_text["height"] / 2) < 1
            assert abs(group_box["y"] + group_box["height"] / 2 - group_row["y"] - group_row["height"] / 2) < 1
            expect(select_fees).not_to_be_checked()
            select_fees.press("Space")
            expect(gaps_panel.get_by_text("已选 2 个模块", exact=True)).to_be_visible()
            expect(gap_fees).to_have_attribute("aria-expanded", "false")
            expect(select_all).to_have_js_property("indeterminate", True)
            select_all.click()
            expect(gaps_panel.get_by_text("已选 4 个模块", exact=False)).to_be_visible()
            expect(gap_fees).to_have_attribute("aria-expanded", "false")
            select_all.uncheck()
            expect(select_fees).not_to_be_checked()
            expect(gaps_panel.get_by_role("button", name="分析缺口", exact=True)).to_be_disabled()

            select_fees.check()
            gap_fees.press("Enter")
            fee_modules = gap_tree.get_by_role("list", name="收费业务", exact=True)
            expect(fee_modules.get_by_role("heading")).to_have_text(["收费规则", "收费台"])
            checkbox = fee_modules.get_by_role("checkbox", name="选择模块：收费规则")
            desk_checkbox = fee_modules.get_by_role("checkbox", name="选择模块：收费台")
            expect(checkbox).to_be_checked()
            expect(desk_checkbox).to_be_checked()
            desk_checkbox.uncheck()
            expect(select_fees).to_have_js_property("indeterminate", True)
            select_fees.click()
            expect(desk_checkbox).to_be_checked()
            gap_fees.click()
            gap_search = gaps_panel.get_by_role("searchbox", name="搜索图谱资料缺口")
            overview_reads_before_filter = len(overview_requests)
            gap_search.fill("稽核依据")
            expect(gap_fees).to_have_attribute("aria-expanded", "true")
            expect(checkbox).to_be_checked()
            expect(gap_reports).to_have_count(0)
            expect(gap_tree.get_by_role("heading", name="收费台")).to_have_count(0)
            select_all.uncheck()
            expect(checkbox).not_to_be_checked()
            expect(select_fees).not_to_be_checked()
            selection = gaps_panel.get_by_role("group", name="已选模块操作")
            expect(selection.get_by_role("status")).to_have_text("已选 1 个模块 · 1 个在筛选范围外")
            expect(selection.get_by_role("button", name="清空选择", exact=True)).to_be_visible()
            select_fees.check()
            expect(checkbox).to_be_checked()
            page.set_viewport_size({"width": 390, "height": 840})
            fee_modules.get_by_role("button", name="收费规则", exact=True).click()
            expect(fee_modules.get_by_text("缺少稽核依据")).to_be_visible()
            assert gaps_panel.evaluate("el => el.scrollWidth === el.clientWidth")
            gap_search.clear()
            expect(gap_fees).to_have_attribute("aria-expanded", "false")
            expect(gaps_panel.get_by_text("已选 2 个模块", exact=True)).to_be_visible()
            expect(select_fees).to_be_checked()
            select_fees.uncheck()
            expect(gaps_panel.get_by_role("button", name="分析缺口", exact=True)).to_be_disabled()
            assert len(overview_requests) == overview_reads_before_filter

            overview_requests.clear()
            build_reads = []

            def serve_tasks(route):
                params = parse_qs(urlsplit(route.request.url).query)
                if params.get("build_summary") != ["true"]:
                    route.continue_()
                    return
                light = params.get("include_latest_builds") == ["false"]
                build_reads.append(light)
                running = len(build_reads) == 1
                task = {
                    "id": "build", "kind": "graph_generation_preview", "graph_key": "rules",
                    "state": "running" if running else "succeeded",
                }
                route.fulfill(json={"data": [task], "meta": {
                    "active_count": int(running), "build_visibility": "test-scope",
                    **({} if light else {"latest_builds": [task]}),
                }})

            page.route("**/tasks?*", serve_tasks)
            page.get_by_role("navigation", name="图谱管理分类").get_by_role("button", name="构建进度", exact=True).click()
            build = page.get_by_role("region", name="构建进度", exact=True)
            build_tree = build.get_by_role("list", name="构建业务分组")
            expect(build_tree.get_by_role("checkbox")).to_have_count(0)
            build_fees = build_tree.get_by_role("button", name="收费业务", exact=True)
            expect(build_fees).to_have_accessible_description("2 / 2 张可读")
            expect(build_fees).to_have_attribute("aria-expanded", "false")
            build_fees.click()
            build_fee_modules = build_tree.get_by_role("list", name="收费业务", exact=True)
            expect(build_fee_modules.get_by_text("收费规则")).to_be_visible()
            expect(build_fee_modules.get_by_text("1 处资料缺口")).to_be_visible()
            expect(build_fee_modules.get_by_text("引用资料一致")).to_have_count(2)
            assert overview_requests == [{"analysis_set_id": [aid], "summary": ["true"], "construction": ["true"]}]
            expect(build.get_by_role("heading", name="近期图谱任务")).to_be_visible()
            expect(build_fee_modules.get_by_text("已完成", exact=True)).to_be_visible()
            assert build_reads[:3] == [False, True, False]
            build_search = build.get_by_role("searchbox", name="查找构建菜单")
            build_search.fill("摘要结果")
            build_reports = build_tree.get_by_role("button", name="业务报表", exact=True)
            expect(build_reports).to_have_attribute("aria-expanded", "true")
            expect(build_tree.get_by_text("收款汇总")).to_be_visible()
            expect(build_fees).to_have_count(0)
            assert page.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")
            build_search.clear()
            expect(build_fees).to_have_attribute("aria-expanded", "true")
            build_fee_modules.get_by_role("listitem").filter(has_text="收费规则").get_by_role("button", name="查看图谱").click()
            page.get_by_role("button", name="返回构建进度", exact=True).click()
            expect(build_fees).to_have_attribute("aria-expanded", "true")
        finally:
            browser.close()
