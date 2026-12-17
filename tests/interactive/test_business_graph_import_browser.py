"""Exercise graph JSON and Codex Markdown imports through the Studio UI."""

import json
import re
from threading import Event
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import expect, sync_playwright
from vks_api import ai_gateway

from tests.interactive import test_business_graph_supplements, test_business_graphs
from tests.interactive.test_native_documents_browser import native_studio, studio_primary_action
from tests.ui.test_frontend_browser import chromium_path

materials = test_business_graphs.materials
pilot = test_business_graphs.pilot
use_test_data_directory = test_business_graphs.use_test_data_directory


def test_import_graph_json_and_attach_codex_supplements(pilot, tmp_path, monkeypatch):
    source = pilot["raw"]
    # The end-to-end assessment uses the real question-to-quote coverage gate.
    question = "收费成功后如何回写账单实收金额？"
    target = next(row for row in source["gaps"] if row["question"] == "Visible question")
    target.update(question=question, missing_evidence="回写的触发时点和目标字段")
    test_business_graphs.private_json(pilot["path"], source)
    original = pilot["path"].read_bytes()
    pid, release = source["project_id"], source["release_id"]
    test_business_graphs.private_json(pilot["path"].parent / "projects" / f"{pid}.json", {
        "schema_version": 1,
        "project_id": pid,
        "menus": [{"graph_key": "example", "source_release_id": release, "menu": source["menu"]}],
    })
    graph, pending = test_business_graph_supplements.current_gap(pilot, question)
    answer = "收费成功后按原缴费记录回写对应账单的实收金额。"
    missing = "仍缺收费结果回写的触发时点和目标字段。"
    assessment_started = Event()
    finish_assessment = Event()
    with pilot["service"].db() as session:
        session.add(ai_gateway.ModelPolicy(project_id=pid, settings=ai_gateway.PolicyInput(
            enabled=True, allow_external=True, model_id="gpt-4.1-mini", endpoint="https://api.openai.com/v1",
        ).model_dump()))

    def assess(config, body):
        assert config["model_id"] == "gpt-4.1-mini"
        decisions = []
        for item in json.loads(body["input"][-1]["content"])["gaps"]:
            complete = any(answer in excerpt for excerpt in item["excerpts"])
            if complete:
                assessment_started.set()
                assert finish_assessment.wait(15)
            decisions.append({
                "key": item["key"], "sufficient": complete,
                "reason": "补充资料已给出回写规则。" if complete else missing,
                "quote": answer if complete else "",
            })
        return {
            "output": [{"type": "message", "content": [{
                "type": "output_text", "text": json.dumps({"decisions": decisions}),
            }]}],
            "usage": {"input_tokens": 200, "output_tokens": 50},
        }

    monkeypatch.setattr(ai_gateway, "request_model", assess)
    markdown = (
        test_business_graph_supplements.manifest("example", release, graph["release_no"], graph["menu"]["page_ref"])
        + test_business_graph_supplements.gap(pending["key"], "已核实")
    )
    with native_studio(pilot["web"].app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright))
        try:
            page = browser.new_page(viewport={"width": 1320, "height": 860})
            page.goto(url + "/?graph_diagnostic=1#" + urlencode({"project": pid, "analysis": pilot["aid"], "view": "links", "reference_tab": "graph-gaps"}))
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            management = page.get_by_role("region", name="图谱管理", exact=True)
            opener = management.get_by_role("button", name="导入图谱", exact=True)
            opener.click()
            dialog = page.get_by_role("dialog", name="导入图谱", exact=True)
            dialog.get_by_label("选择图谱 JSON 文件").set_input_files({
                "name": "example.json", "mimeType": "application/json",
                "buffer": json.dumps({**source, "title": "Imported graph"}).encode(),
            })
            expect(dialog.get_by_label("目标保存版本")).to_have_value(release)
            dialog.get_by_role("button", name="校验并预览", exact=True).click()
            expect(dialog.get_by_role("heading", name="导入预览", exact=True)).to_be_visible()
            expect(dialog.get_by_text("Imported graph", exact=True)).to_be_visible()
            assert test_business_graphs.project_get(pilot, "example").json()["data"]["title"] == "Example graph"
            dialog.get_by_role("button", name="确认导入", exact=True).click()
            expect(dialog.get_by_role("heading", name="导入完成", exact=True)).to_be_visible()
            assert test_business_graphs.project_get(pilot, "example").json()["data"]["title"] == "Imported graph"
            assert pilot["path"].read_bytes() == original
            dialog.get_by_role("button", name="完成", exact=True).click()
            expect(dialog).to_have_count(0)

            opener.click()
            dialog.get_by_role("button", name="缺口补充资料 Markdown", exact=True).click()
            dialog.get_by_label("选择 Markdown 补充资料").set_input_files([
                {"name": "example.md", "mimeType": "text/markdown", "buffer": markdown.encode()},
                {"name": "覆盖总表.md", "mimeType": "text/markdown", "buffer": "# 覆盖总表\n\n用于核对。".encode()},
            ])
            dialog.get_by_role("button", name="解析并预览", exact=True).click()
            expect(dialog.get_by_role("heading", name="资料预览", exact=True)).to_be_visible(timeout=30000)
            with page.expect_response(lambda response: response.url.endswith("/gaps/assessment")
                                      and response.request.method == "POST", timeout=30000) as assessed:
                dialog.get_by_role("button", name="导入并关联", exact=True).click()
                expect(dialog.get_by_role("heading", name="补充资料已保存", exact=True)).to_be_visible(timeout=30000)
            assert assessed.value.ok, assessed.value.text()
            assert assessed.value.json()["data"]["assessed"] > 0
            expect(dialog.get_by_text("已关联 1 份文件、1 处缺口。", exact=False)).to_be_visible()
            expect(dialog.get_by_text("本次缺口状态", exact=False)).to_have_count(0)
            dialog.get_by_text("1 份文件未关联", exact=True).click()
            expect(dialog.get_by_text("覆盖总表.md", exact=True)).to_be_visible()
            [link] = test_business_graphs.project_get(pilot, "example/supplements").json()["data"]["links"]
            assert link["gap_key"] == pending["key"]
            _, still_open = test_business_graph_supplements.current_gap(pilot, question)
            assert still_open["key"] == pending["key"]
            dialog.get_by_role("button", name="完成", exact=True).click()
            page.goto(url + "/?graph_diagnostic=1#" + urlencode({
                "project": pid, "release": release, "view": "business-graph", "graph": "example",
            }))
            graph_view = page.get_by_role("region", name="图谱", exact=True)
            gap_action = graph_view.get_by_role("button", name=re.compile(r"^资料缺口 · \d+$"))
            gaps = page.get_by_role("region", name="资料缺口", exact=True)
            expect(gap_action).to_be_visible()
            expect(gaps).not_to_be_visible()
            gap_action.hover()
            expect(gaps.get_by_text(question, exact=True)).to_be_visible()
            expect(gaps.get_by_text(missing, exact=True)).to_be_visible(timeout=15000)
            expect(gaps.get_by_text("待验证", exact=True)).to_have_count(0)
            expect(gaps.get_by_role("button", name="查看补充资料")).to_have_count(0)
            gap_action.press("Escape")
            expect(gaps).not_to_be_visible()
            graph_view.locator(".graph-view-options summary").click()
            graph_view.get_by_role("button", name="查看全部数据变化", exact=True).click()
            expect(graph_view.get_by_role("region", name="数据变化表", exact=True)).to_be_visible()
            expect(gaps).not_to_be_visible()
            gap_action.click()
            expect(gaps.get_by_text(missing, exact=True)).to_be_visible()
            expect(gaps.get_by_role("button", name="查看补充资料")).to_have_count(0)

            page.goto(url + "/?graph_diagnostic=1#" + urlencode({
                "project": pid, "release": link["source_release_id"], "view": "documents",
                "doc": link["document_revision_id"], "section": link["section_revision_id"], "reader": "standard",
            }))
            expect(page.get_by_role("heading", name=link["section_label"], exact=True)).to_be_visible()
            studio_primary_action(page, "图谱").click()
            show_current = page.get_by_role("button", name="查看当前工作区的图谱", exact=True)
            expect(show_current).to_be_visible()
            expect(page.get_by_text("当前范围暂无可读图谱。", exact=True)).to_be_visible()
            assert parse_qs(urlsplit(page.url).fragment)["release"] == [link["source_release_id"]]
            show_current.click()
            expect(gap_action).to_be_visible()
            expect(gaps).not_to_be_visible()
            gap_action.click()
            expect(gaps.get_by_text(question, exact=True)).to_be_visible()
            expect(gaps.get_by_role("button", name="查看补充资料")).to_have_count(0)
            assert parse_qs(urlsplit(page.url).fragment)["release"] == [release]
            gap_action.press("Escape")
            expect(gaps).not_to_be_visible()

            overview_action = graph_view.get_by_role("button", name="资料缺口", exact=True)
            import_action = graph_view.get_by_role("button", name="导入图谱", exact=True)
            expect(overview_action).not_to_be_visible()
            expect(import_action).not_to_be_visible()
            graph_view.get_by_text("更多", exact=True).click()
            expect(import_action).to_have_count(0)
            overview_action.click()
            overview_dialog = page.get_by_role("dialog", name="图谱资料缺口", exact=True)
            overview_dialog.get_by_role("button", name="导入补充资料", exact=True).click()
            complete = (
                test_business_graph_supplements.manifest("example", release, graph["release_no"], graph["menu"]["page_ref"])
                + f"\n## 缺口 01 · 收费结果何时回写\n\n- 缺口编号 `{pending['key']}`\n\n"
                + f"### 结论与依据\n\n{answer}\n"
            )
            dialog.get_by_label("选择 Markdown 补充资料").set_input_files({
                "name": "example-complete.md", "mimeType": "text/markdown", "buffer": complete.encode(),
            })
            dialog.get_by_role("button", name="解析并预览", exact=True).click()
            expect(dialog.get_by_role("heading", name="资料预览", exact=True)).to_be_visible()
            dialog.get_by_role("button", name="导入并关联", exact=True).click()
            expect(dialog.get_by_role("heading", name="补充资料已保存", exact=True)).to_be_visible()
            expect(dialog.get_by_text("已关联 1 份文件、1 处缺口。", exact=False)).to_be_visible()
            assert assessment_started.wait(10)
            dialog.get_by_role("button", name="完成", exact=True).click()
            expect(overview_dialog).to_be_visible()
            canvas = page.locator(".business-graph-canvas")
            sidebar = page.locator(".business-graph-switcher-search input")
            expect(canvas).to_be_visible()
            expect(sidebar).to_be_visible()
            original_canvas = canvas.element_handle()
            original_sidebar = sidebar.element_handle()
            scene_refreshes = []
            other_graph_reads = []

            def track_graph_read(request):
                path = urlsplit(request.url).path
                if request.method == "GET" and path.endswith((
                    "/business-graphs/example", "/business-graphs/example/generation",
                )):
                    other_graph_reads.append(path)

            page.on("request", track_graph_read)
            scene_pattern = "**/business-graphs/example/scenarios/*"
            page.route(scene_pattern, lambda route: scene_refreshes.append(route))
            try:
                with page.expect_request(lambda request: "/business-graphs/example/scenarios/" in request.url):
                    finish_assessment.set()
                expect(overview_dialog.get_by_role("region", name="图谱资料缺口筛选和导出").get_by_text(
                    "2 处资料缺口", exact=True,
                )).to_be_visible(timeout=15000)
                assert scene_refreshes
                assert canvas.evaluate("(node, original) => node === original", original_canvas, timeout=1500)
                assert sidebar.evaluate("(node, original) => node === original", original_sidebar, timeout=1500)
                assert not other_graph_reads
            finally:
                for request in scene_refreshes:
                    request.continue_()
                page.unroute(scene_pattern)
            expect(overview_dialog.get_by_text(question, exact=True)).to_have_count(0)
            overview_dialog.get_by_text("导出", exact=True).click()
            assert pending["key"] not in overview_dialog.get_by_role("textbox", name="全部补齐提示词").input_value()
            expect(overview_dialog.get_by_role("option", name="已核实缺口", exact=True)).to_have_count(0)
            overview_dialog.get_by_role("button", name="关闭图谱资料缺口", exact=True).click()
            expect(gaps).not_to_be_visible()
            expect(gap_action).to_have_accessible_name("资料缺口 · 2")
            gap_action.click()
            expect(gaps.get_by_text("After-hidden question", exact=True)).to_be_visible()
            expect(gaps.get_by_text(question, exact=True)).to_have_count(0)
            expect(gaps.get_by_text("待验证", exact=True)).to_have_count(0)
        finally:
            finish_assessment.set()
            browser.close()
