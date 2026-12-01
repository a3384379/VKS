"""An exported, single-file Studio graph works without an application server."""

import re
from urllib.parse import parse_qs, urlsplit

import numpy as np
import pytest
from playwright.sync_api import expect, sync_playwright
from vks_api import readonly_export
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
    source, target, target_path, _, _ = impact_sidecar
    project = source["project_id"]
    fixed_release = pilot["other_release"]["id"] if linked else source["release_id"]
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
        browser_errors = []
        page.on("request", lambda request: online_requests.append(request.url)
                if request.url.startswith(("https:", "http:")) else None)
        page.on("pageerror", lambda error: browser_errors.append(str(error)))
        try:
            page.goto(file.as_uri())
            page.get_by_role("navigation", name="知识库视图").get_by_role("button", name="关联图谱", exact=True).click()
            graph = page.get_by_role("region", name="关联图谱", exact=True)
            sidebar = graph.get_by_role("complementary", name="图谱模块")
            sidebar.get_by_role("button", name=source["menu"]["label"], exact=True).click()
            expect(graph.get_by_role("heading", name="Example graph", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="scene normal", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="step start", exact=False).first).to_be_visible()
            page.get_by_role("button", name="scene private_scenario", exact=True).click()
            expect(page.get_by_role("button", name="step wait", exact=False).first).to_be_visible()
            page.get_by_role("button", name="scene normal", exact=True).click()
            page.get_by_role("button", name="影响范围", exact=True).click()
            influence = graph.get_by_role("region", name="影响范围")
            influence.get_by_role("button", name=re.compile("Projected metric")).click()
            details = graph.get_by_role("complementary", name="选中项详情")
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
            page.go_back()
            expect(graph.get_by_role("heading", name="Example graph", exact=True)).to_be_visible()
            graph.get_by_role("button", name="打开模块原型", exact=True).click()
            expect(page.locator("iframe.prototype-frame")).to_be_visible()
            page.go_back()
            expect(graph.get_by_role("heading", name="Example graph", exact=True)).to_be_visible()
            assert not online_requests
            assert not browser_errors
        finally:
            browser.close()
