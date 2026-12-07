"""Exercise the authenticated Studio sidebar using server-shaped menu hierarchy data."""

from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import expect, sync_playwright

from tests.interactive import test_materials
from tests.interactive.test_native_documents_browser import native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_sidebar_and_directory_follow_server_menu_groups(materials, tmp_path, monkeypatch):
    web, _, _, _, projects = materials
    pid, aid = projects[0]
    fee_group = {"key": "fees", "label": "收费业务", "order": 5}
    report_group = {"key": "reports", "label": "业务报表", "order": 8}

    def module(key, label, *, group=None, order=None, scenes=()):
        return {
            "graph_key": key,
            "module_label": label,
            "menu": {"label": label, "package_key": "package", "page_ref": "f" * 64},
            "has_graph": True,
            "release_no": "v1",
            "scenarios": [{"key": key, "label": label} for key, label in scenes],
            "gaps": [],
            **({"menu_group": group, "menu_order": order} if group else {}),
        }

    rows = [
        module("legacy", "兼容模块"),
        module("summary", "收款汇总", group=report_group, order=0, scenes=[("reconcile", "入账摘要结果")]),
        module("desk", "收费台", group=fee_group, order=30),
        module("rules", "收费规则", group=fee_group, order=2),
    ]
    overview = {
        "analysis_set_id": aid,
        "module_count": len(rows),
        "available_count": len(rows),
        "gap_count": 0,
        "modules": rows,
    }
    base = {"project": pid, "analysis": aid}
    direct = "#" + urlencode({**base, "view": "business-graph", "graph": "desk"})
    directory_route = "#" + urlencode({**base, "view": "business-graphs", "graph_tab": "directory"})

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        try:
            page = browser.new_page(viewport={"width": 1320, "height": 880})
            page.route("**/business-graphs/gaps/overview?*", lambda request: request.fulfill(json={"data": overview}))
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
            directory = page.get_by_role("region", name="关联图谱目录", exact=True)
            expect(directory.get_by_role("list", name="收费业务", exact=True)).to_contain_text("收费规则")
            expect(directory.get_by_role("list", name="业务报表", exact=True)).to_contain_text("入账摘要结果")
            expect(directory.get_by_role("button", name="查看兼容模块图谱", exact=True)).to_be_visible()
            directory.get_by_role("searchbox", name="搜索关联图谱", exact=True).fill("业务报表")
            expect(directory.get_by_role("heading", name="收费业务", exact=True)).to_have_count(0)
            expect(directory.get_by_role("list", name="业务报表", exact=True)).to_contain_text("收款汇总")

            page.set_viewport_size({"width": 1320, "height": 880})
            page.goto(url + "/#" + urlencode({**base, "view": "documents"}))
            page.get_by_role("navigation", name="项目工作区").get_by_role("button", name="打开关联图谱").click()
            expect(tree.get_by_role("button", name="收费规则", exact=True)).to_have_attribute("aria-current", "page")
            assert parse_qs(urlsplit(page.url).fragment)["graph"] == ["rules"]
        finally:
            browser.close()
