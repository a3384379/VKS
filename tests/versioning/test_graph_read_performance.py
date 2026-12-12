"""Graph overview cold start, status tracking and maintenance read regression."""

import pytest
from sqlalchemy import text
from vks_api import business_graph_generation, graph_auto_evolution
from vks_api.knowledge_maintenance import list_issues
from vks_api.reading import ReadingService

from tests.versioning import test_graph_auto_evolution as graphs

impact_sidecar = graphs.test_business_graphs.impact_sidecar
materials = graphs.materials
pilot = graphs.pilot
auto = graphs.auto


def test_canvas_status_omits_history_only_for_matching_draft_after_authorization(auto, monkeypatch):
    fixture, _, aid, base, _, _, _ = auto
    web, service = fixture["web"], fixture["service"]
    summary = fixture["prefix"] + f"/gaps/overview?analysis_set_id={aid}&summary=true"
    path = base + f"/automatic?analysis_set_id={aid}"
    minimal = {"Prefer": "return=minimal"}
    identity = graphs.import_document(auto, "# 审批退款\n\n审批退款时必须核对原实收单。\n")
    assert graphs.data(web.get(path, headers=minimal))["state"] == "queued"
    before = web.get(summary).json()["meta"]["graph_snapshot"]
    service.process_job(identity)
    after = web.get(summary).json()["meta"]["graph_snapshot"]
    assert before != after
    assert graphs.data(web.get(path))["updates"]
    assert "graph_snapshot" not in web.get(summary, headers=fixture["limited"]).json()["meta"]
    assert web.get(path, headers={**minimal, **fixture["limited"]}).status_code == 403

    def no_history(*args):
        pytest.fail("stable canvas should not replay completed automatic updates")

    monkeypatch.setattr(graph_auto_evolution, "_status", no_history)
    compact = web.get(path, headers=minimal).json()
    assert compact["data"] is None and compact["meta"]["graph_snapshot"] == after


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_scoped_maintenance_and_summary_reuse_facts_and_recheck_visibility(auto, monkeypatch):
    fixture, pid, aid, _, _, _, frozen = auto
    web, service = fixture["web"], fixture["service"]
    path = fixture["prefix"] + "/gaps/overview"
    params = {"release_id": frozen["release_id"], "summary": True}
    full = graphs.data(web.get(path, params=params, headers=fixture["full"]))
    assert full["available_count"] == 1 and full["gap_count"] == 1
    assert "dependency_status" not in full["modules"][0]

    def no_archive(*args, **kwargs):
        pytest.fail("summary can use existing outlines")

    with monkeypatch.context() as patch:
        patch.setattr(business_graph_generation, "read_graph_object", no_archive)
        restricted = graphs.data(web.get(path, params=params, headers=fixture["limited"]))
        assert restricted["gap_count"] == 0

    with service.Session.begin() as s:
        s.execute(text("DELETE FROM graph_read_selection"))
        s.execute(text("DELETE FROM graph_read_outline"))
    assert graphs.data(web.get(path, params=params, headers=fixture["full"])) == full
    with ReadingService(service).db() as s:
        assert s.scalar(text("SELECT count(*) FROM graph_read_selection")) > 0
        expected = list_issues(service, s, fixture["owner"], pid, aid, limit=1)
        assert len(expected) == 1
        _, key, gap = expected[0]
        assert expected == list_issues(service, s, fixture["owner"], pid, aid, graph_key=key, gap_key=gap.key)
        assert not list_issues(service, s, fixture["owner"], pid, aid, offset=1)
        assert "vks_graph_read_facts" not in s.info


def test_canvas_deduplicates_history_and_revalidates_on_new_version(auto, tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    fixture, pid, aid, _, _, _, _ = auto
    web, service = fixture["web"], fixture["service"]
    job = graphs.import_document(auto, "# 审批退款\n\n审批退款时必须核对原实收单。\n")
    service.process_job(job)
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page()
        reads = []
        page.on("request", lambda req: reads.append(req.url) if "/gaps/overview?" in req.url else None)
        page.goto(url + f"/#project={pid}&analysis={aid}&view=business-graphs")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台").click()
        node = page.locator(".business-graph-canvas-node, .business-graph-node").first
        expect(node).to_be_visible(timeout=15000)
        with page.expect_response(lambda r: "/graphs/automatic?" in r.url) as status:
            page.evaluate("window.dispatchEvent(new Event('focus'))")
        assert status.value.json()["meta"]["graph_snapshot"]
        assert len(reads) == 1

        newer = graphs.import_document(auto, "# 审批退款\n\n审批退款时必须核对次日归档清单。\n", "later.md")
        service.process_job(newer)
        with page.expect_response(lambda r: "/gaps/overview?" in r.url):
            page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(node).to_be_visible()
        assert len(reads) == 2


def test_maintenance_filter_still_projects_cross_graph_gaps(pilot, impact_sidecar):
    source, target, _, sidecar, _ = impact_sidecar
    web, service = pilot["web"], pilot["service"]
    pid, aid = source["project_id"], pilot["aid"]
    service.catalogue_writes = True
    pilot["path"].unlink()
    graphs.VersionService(service).save_workspace(pilot["owner"], pid, {"name": "原资料", "analysis_set_id": aid}, "scope")
    graphs.test_business_graphs.private_json(pilot["path"], source)
    graphs.test_business_graphs.private_json(pilot["path"].parent / "projects" / f"{pid}.json", {
        "schema_version": 1, "project_id": pid,
        "menus": [{"graph_key": row["graph_key"], "menu": row["menu"], "source_release_id": row["release_id"]}
                  for row in (source, target)],
    })
    csrf = graphs.login(web)
    path = f"/api/v5/projects/{pid}/graphs/adoption"
    preview = graphs.data(web.get(path))
    graphs.data(web.post(path, json={"fingerprint": preview["fingerprint"]},
                         headers={"X-CSRF-Token": csrf, "Idempotency-Key": "adopt"}))
    with ReadingService(service).db() as s:
        all_issues = list_issues(service, s, pilot["owner"], pid, aid)
        found = [row for row in all_issues if row[1] == "example"]
        assert any(gap.target_key == sidecar["impacts"][0]["key"] for _, _, gap in found)
        assert found == list_issues(service, s, pilot["owner"], pid, aid, graph_key="example")
