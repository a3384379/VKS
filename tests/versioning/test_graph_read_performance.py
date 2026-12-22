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


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_management_query_budget_and_unbatched_equivalence(auto, monkeypatch):
    from sqlalchemy import event
    from vks_api import graph_inspection
    from vks_api.business_graph_overview import gap_overview
    from vks_api.business_graphs import BusinessGraphService, _graph_read_sequence, graph_snapshot
    from vks_api.graph_read_facts import read_facts

    case, pid, aid, *_ = auto
    service, actor = case["service"], case["owner"]
    reader = BusinessGraphService(service)
    form = graph_inspection.InspectionInput(analysis_set_id=aid, summary=True, limit=100)

    def overview(enabled):
        with reader.reading.db() as s, read_facts(s, pid, enabled=enabled):
            result = gap_overview(reader, actor, pid, None, aid, summary=True, construction=True, session=s)
            _graph_read_sequence(service, s, actor, pid)
            if result.can_analyze:
                graph_snapshot(s, actor, pid, aid)
            return result

    statements = []

    def observe(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement.split()[0])

    event.listen(service.engine, "before_cursor_execute", observe)
    try:
        summary = overview(True)
        report = graph_inspection.inspect_graphs(reader, actor, pid, form)
    finally:
        event.remove(service.engine, "before_cursor_execute", observe)
    assert len(statements) <= 100
    assert summary == overview(False)
    monkeypatch.setattr(graph_inspection, "read_facts", lambda s, pid: read_facts(s, pid, enabled=False))
    assert report == graph_inspection.inspect_graphs(reader, actor, pid, form)


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_prefetched_management_history_rechecks_purge_and_retention(auto):
    from vks_api.materials import MaterialTrash
    from vks_api.models import Release
    from vks_api.versioning.models import RetentionRoot

    from vks_api.graph_read_facts import read_facts
    from vks_api.service import DomainError

    case, pid, _, _, _, _, frozen = auto
    rid = frozen["release_id"]
    service = case["service"]
    reading = ReadingService(service)

    def baseline():
        with reading.db() as s, read_facts(s, pid) as facts:
            facts.prepare_history(s, {rid})
            return reading.baseline(s, case["owner"], pid, release_id=rid, graph=True)[1]

    assert baseline().id == rid
    with service.Session.begin() as s:
        s.add(MaterialTrash(project_id=pid, kind="purged_version", target_id=rid, deleted_by=case["owner"].id))
    with pytest.raises(DomainError) as error:
        baseline()
    assert error.value.status == 404
    with service.Session.begin() as s:
        s.delete(s.get(MaterialTrash, (pid, "purged_version", rid)))
        release = s.get(Release, rid)
        s.delete(s.get(RetentionRoot, ("commit", release.commit_id)))
    with pytest.raises(DomainError) as error:
        baseline()
    assert error.value.code == "VKS_CONTENT_PRUNED"


def test_canvas_status_omits_history_only_for_matching_draft_after_authorization(auto, monkeypatch):
    fixture, _, aid, base, _, _, _ = auto
    web, service = fixture["web"], fixture["service"]
    summary = fixture["prefix"] + f"/gaps/overview?analysis_set_id={aid}&summary=true"
    path = base + f"/automatic?analysis_set_id={aid}"
    minimal = {"Prefer": "return=minimal"}
    identity = graphs.import_document(auto, "# 审批退款\n\n审批退款时必须核对原实收单。\n")
    assert graphs.data(web.get(path, headers=minimal))["state"] == "queued"
    brief = {"Prefer": "return=receipt-summary"}
    assert graphs.data(web.get(path, headers=brief))["state"] == "queued"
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
    assert web.get(path, headers={**brief, **fixture["limited"]}).status_code == 403
    receipt = web.get(path, headers=brief).json()
    assert receipt["data"] is None and receipt["meta"]["graph_receipt_available"] is True
    assert receipt["meta"]["graph_snapshot"] == after
    compact = web.get(path, headers=minimal).json()
    assert compact["data"] is None and compact["meta"]["graph_snapshot"] == after


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_management_summary_and_detail_match_authorized_full_overview(auto):
    fixture, _, aid, _, _, _, frozen = auto
    web = fixture["web"]
    path = fixture["prefix"] + "/gaps/overview"
    for scope in ({"analysis_set_id": aid}, {"release_id": frozen["release_id"]}):
        for headers in ({}, fixture["full"], fixture["limited"]):
            if headers and "analysis_set_id" in scope:
                assert web.get(path, params={**scope, "graph_key": "example"}, headers=headers).status_code == 403
                continue
            def read(**params):
                return graphs.data(web.get(path, params={**scope, **params}, headers=headers))

            overview = read()
            summary = read(summary=True, construction=True)
            assert summary["gap_count"] == overview["gap_count"]
            assert not read(graph_key="absent")["modules"]
            for module in overview["modules"]:
                key = module["graph_key"]
                row = next(m for m in summary["modules"] if m["graph_key"] == key)
                assert not row["gaps"]
                assert row["open_gap_count"] == sum(g["status"] != "已核实" for g in module["gaps"])
                assert read(graph_key=key)["modules"] == [module]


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


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_management_reuses_summary_and_reads_expanded_module_once(auto, tmp_path, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    from playwright.sync_api import expect, sync_playwright

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    fixture, pid, aid, *_ = auto
    with (
        native_studio(fixture["web"].app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page()
        reads = []
        inspections = []

        def track(request):
            if "/gaps/overview?" in request.url:
                reads.append(parse_qs(urlsplit(request.url).query))
            if request.url.endswith("/business-graphs/inspection"):
                inspections.append(request.url)

        page.on("request", track)
        page.goto(url + f"/#project={pid}&analysis={aid}&view=links&reference_tab=graph-gaps")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台").click()
        tabs = page.get_by_role("navigation", name="图谱管理分类")
        results = page.get_by_role("region", name="模块缺口清单")
        expand = results.get_by_role("button", name=fixture["raw"]["menu"]["label"], exact=True)
        expect(expand).to_be_visible()
        page.wait_for_load_state("networkidle")
        assert reads == [{"analysis_set_id": [aid], "summary": ["true"], "construction": ["true"]}]
        assert len(inspections) == 1
        for name in ("构建进度", "构建记录", "业务完整性"):
            button = tabs.get_by_role("button", name=name)
            button.click()
            expect(button).to_have_attribute("aria-current", "page")
        question = results.get_by_text("审批退款超时后如何回查原单？", exact=True)
        for _ in range(2):
            expand.click()
            expect(question).to_be_visible()
            expand.click()
            expect(question).to_have_count(0)
        assert len(inspections) == 1
        assert reads[1:] == [{"analysis_set_id": [aid], "graph_key": ["example"]}]

        # An edit in another session invalidates the retained page even when
        # no automatic graph job writes to a module.
        tabs.get_by_role("button", name="构建记录").click()
        identity = graphs.import_document(auto, "# 退款核对\n\n审批退款时核对原单。\n")
        fixture["service"].process_job(identity)
        with page.expect_response(lambda r: "/gaps/overview?" in r.url and "summary=true" in r.url):
            tabs.get_by_role("button", name="业务完整性").click()
        expect(expand).to_be_visible()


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
