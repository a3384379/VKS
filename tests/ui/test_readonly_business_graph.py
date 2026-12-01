"""An exported, single-file Studio graph works without an application server."""

import re
from urllib.parse import parse_qs, urlsplit

import numpy as np
import pytest
from playwright.sync_api import expect, sync_playwright
from vks_api import readonly_export
from vks_api.business_graph_contracts import BusinessGraphInput
from vks_api.business_graphs import graph_source_sha256
from vks_api.models import uid
from vks_connect.library import read_library
from vks_connect.local_embeddings import DIMENSIONS

from tests.interactive import test_business_graphs as graph_fixtures
from tests.ui.test_frontend_browser import chromium_path

impact_sidecar = graph_fixtures.impact_sidecar
materials = graph_fixtures.materials
pilot = graph_fixtures.pilot


@pytest.mark.parametrize(("document_mode", "linked", "width"), [("project", True, 1280), ("original", False, 390)])
def test_exported_graph_opens_flow_impact_data_and_exact_evidence(
    pilot, impact_sidecar, document_mode, linked, width, tmp_path, monkeypatch,
):
    monkeypatch.delenv("VKS_BUSINESS_GRAPH_DIR", raising=False)
    source, target, target_path, sidecar, sidecar_path = impact_sidecar
    project = source["project_id"]
    fixed_release = pilot["other_release"]["id"] if linked else source["release_id"]
    condition = "巡检记录已同步且设备编号、位置与值班交接记录全部一致，允许归档并写入设备状态汇总。"
    outcome = "巡检记录归档，设备状态汇总新增一条结果。"
    transition = next(edge for edge in source["transitions"] if edge["key"] == "finish")
    transition.update(kind="conditional", condition=condition, outcome=outcome)
    graph_fixtures.private_json(pilot["path"], source)
    sidecar["source_graph_sha256"] = graph_source_sha256(BusinessGraphInput.model_validate(source))
    graph_fixtures.private_json(sidecar_path, sidecar)
    target["title"] = "Downstream report graph"
    graph_fixtures.private_json(target_path, target)
    graph_fixtures.private_json(pilot["path"].parent / "projects" / f"{project}.json", {
        "schema_version": 1,
        "project_id": project,
        "menus": [
            {"graph_key": graph["graph_key"], "menu": graph["menu"], "source_release_id": graph["release_id"]}
            for graph in (source, target)
        ],
    })

    class LocalIndexModel:
        def passage_chunks(self, title, content):
            return [[1]]

        def run(self, rows):
            return np.ones((len(rows), DIMENSIONS), dtype=np.float32)

    monkeypatch.setattr(readonly_export, "encoder", lambda _: LocalIndexModel())
    service = pilot["service"]
    actor = pilot["owner"]
    job = service.export(actor, project, {
        "release_id": fixed_release,
        "format": "readonly_html",
        "include_source": True,
        "local_vectors": True,
        "document_mode": document_mode,
        "include_linked_graphs": linked,
    }, uid())
    service.process_job(job["id"])
    result = service.get_job(actor, job["id"])
    assert result["state"] == "succeeded", result
    raw, _ = service.download_export(actor, project, job["id"])
    file = tmp_path / "export.html"
    file.write_bytes(raw)
    library, _ = read_library(file)
    assert library.snapshot_id == fixed_release
    assert source["evidence"][0]["section_revision_id"] in library.sections

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        page = browser.new_page(viewport={"width": width, "height": 890}, offline=True)
        online_requests = []
        document_requests = []
        browser_errors = []

        def track_request(request):
            if request.url.startswith(("https:", "http:")):
                online_requests.append(request.url)
            if request.resource_type == "document" and request.frame == page.main_frame:
                document_requests.append(request.url)

        page.on("request", track_request)
        page.on("pageerror", lambda error: browser_errors.append(str(error)))
        try:
            page.goto(file.as_uri())
            navigation = page.get_by_role("navigation", name="知识库视图")
            navigation.get_by_role("button", name="关联图谱", exact=True).click()
            graph = page.get_by_role("region", name="关联图谱", exact=True)
            sidebar = graph.get_by_role("complementary", name="图谱模块")
            source_module = sidebar.get_by_role("button", name=source["menu"]["label"], exact=True)
            target_module = sidebar.get_by_role("button", name=target["menu"]["label"], exact=True)
            target_module.press("Enter")
            expect(target_module).to_be_focused()
            expect(target_module).to_have_attribute("aria-current", "page")
            source_module.press("Enter")
            expect(source_module).to_be_focused()
            expect(source_module).to_have_attribute("aria-current", "page")
            expect(graph.get_by_role("heading", name="Example graph", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="scene normal", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="step start", exact=False).first).to_be_visible()
            details = graph.get_by_role("complementary", name="选中项详情")
            if width > 650:
                canvas = graph.get_by_role("region", name="业务流程节点画布", exact=True)
                edge = canvas.locator(".business-graph-canvas-edge-label").filter(has_text="巡检记录已同步")
                expect(edge).to_be_visible()
                lines = edge.locator("span").all_text_contents()
                assert len(lines) > 1 and "".join(lines) == condition
                assert edge.evaluate("""button =>
                    button.scrollWidth <= button.clientWidth + 1 &&
                    button.scrollHeight <= button.clientHeight + 1
                """)
                edge.click()
                expect(edge).to_have_attribute("aria-pressed", "true")
            else:
                flow = graph.get_by_role("region", name="业务流程", exact=True)
                flow.get_by_role("button", name="step secret_step", exact=False).click()
                details.get_by_role("button", name="条件分支 → step after", exact=True).click()
            expect(details.get_by_text("条件", exact=True)).to_be_visible()
            expect(details.get_by_text(condition, exact=True)).to_be_visible()
            expect(details.get_by_text("结果", exact=True)).to_be_visible()
            expect(details.get_by_text(outcome, exact=True)).to_be_visible()
            assert parse_qs(urlsplit(page.url).fragment)["edge"] == ["finish"]
            if width > 650:
                page.screenshot(path=tmp_path / "graph-edge-desktop.png")
            other_scene = page.get_by_role("button", name="scene private_scenario", exact=True)
            other_scene.press("Enter")
            expect(other_scene).to_be_focused()
            expect(other_scene).to_have_attribute("aria-pressed", "true")
            expect(page.get_by_role("button", name="step wait", exact=False).first).to_be_visible()
            page.get_by_role("button", name="scene normal", exact=True).click()
            impact_tab = page.get_by_role("button", name="影响范围", exact=True)
            impact_tab.press("Enter")
            expect(impact_tab).to_be_focused()
            expect(impact_tab).to_have_attribute("aria-pressed", "true")
            influence = graph.get_by_role("region", name="影响范围")
            influence.get_by_role("button", name=re.compile("Projected metric")).click()
            expect(details.get_by_text("Per account period", exact=True)).to_be_visible()
            details.get_by_role("button", name="查看下游图谱", exact=True).click()
            expect(graph.get_by_role("heading", name="Downstream report graph", exact=True)).to_be_visible()
            page.go_back()
            expect(graph.get_by_role("heading", name="Example graph", exact=True)).to_be_visible()
            page.get_by_role("button", name="数据变化", exact=True).click()
            changes = graph.get_by_role("region", name="数据变化")
            changes.get_by_role("button", name=re.compile("Example amount")).first.click()
            expect(details.get_by_text("unknown", exact=True)).to_be_visible()
            page.get_by_role("button", name="业务流程", exact=True).click()
            evidence = details.get_by_role("button", name=re.compile("Public sample")).first
            evidence.click()
            section_id = source["evidence"][0]["section_revision_id"]
            assert parse_qs(urlsplit(page.url).fragment)["section"] == [section_id]
            expect(page.get_by_text("The example.", exact=True).first).to_be_visible()
            prototype_tab = navigation.get_by_role("button", name="交互原型", exact=True)
            document_tab = navigation.get_by_role("button", name="知识文档", exact=True)
            prototype_tab.click()
            expect(prototype_tab).to_have_attribute("aria-pressed", "true")
            assert parse_qs(urlsplit(page.url).fragment) == {"view": ["prototype"]}
            page.go_back()
            expect(document_tab).to_have_attribute("aria-pressed", "true")
            expect(page.get_by_role("button", name="返回关联图谱", exact=True)).to_be_visible()
            page.go_forward()
            expect(prototype_tab).to_have_attribute("aria-pressed", "true")
            page.go_back()
            expect(document_tab).to_have_attribute("aria-pressed", "true")
            page.go_back()
            expect(graph.get_by_role("heading", name="Example graph", exact=True)).to_be_visible()
            graph.get_by_role("button", name="打开模块原型", exact=True).click()
            expect(page.locator("iframe.prototype-frame")).to_be_visible()
            page.go_back()
            expect(graph.get_by_role("heading", name="Example graph", exact=True)).to_be_visible()
            assert document_requests == [file.as_uri()]
            assert not online_requests
            assert not browser_errors
        finally:
            browser.close()
