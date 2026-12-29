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


def test_graph_archive_cache_bounds_and_refreshes_exact_bytes(monkeypatch):
    cache = business_graph_generation._ArchiveCache(3, 8)
    monkeypatch.setattr(business_graph_generation.GRAPH_ARCHIVE, "validate_json", lambda raw: object())
    first, second = cache(b"aaa"), cache(b"bbb")
    assert cache(b"aaa") is first
    cache(b"ccc")
    assert cache(b"aaa") is first and cache(b"bbb") is not second
    assert cache(b"oversized") is not cache(b"oversized")
    entries = {k: cache(k) for k in (b"a", b"b", b"c", b"d")}
    assert all(cache(k) is entries[k] for k in (b"b", b"c", b"d"))
    assert cache(b"a") is not entries[b"a"]


def test_concurrent_archive_validation_does_not_double_charge_or_cache_failures(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    cache = business_graph_generation._ArchiveCache(3, 6)
    gate = Barrier(2, timeout=5)

    def parse(raw):
        if raw == b"bad":
            raise ValueError
        if raw == b"one":
            gate.wait()
        return object()

    monkeypatch.setattr(business_graph_generation.GRAPH_ARCHIVE, "validate_json", parse)
    with pytest.raises(ValueError):
        cache(b"bad")
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(cache, (b"one", b"one"))
    assert a is b
    cache(b"two")
    assert cache(b"one") is a and cache._size == 6


def test_warm_archive_still_checks_storage_revision_and_origin(monkeypatch):
    from types import SimpleNamespace as Row

    from vks_api.service import DomainError

    cache = business_graph_generation._ArchiveCache(3, 1024)
    monkeypatch.setattr(business_graph_generation, "parse_progress_archive", cache)
    graph = Row(project_id="p", release_id="r", manifest_sha256="m", graph_key="menu")
    record = Row(preview_id="version", graph=graph)
    loads, parses = [], []

    def read(key, **kwargs):
        loads.append(key)
        return b"revision"

    def parse(raw):
        parses.append(raw)
        return record

    monkeypatch.setattr(business_graph_generation.GRAPH_ARCHIVE, "validate_json", parse)
    session = Row(info={"vks_graph_read_facts": True, "vks_read_only": True})
    release = Row(project_id="p", id="r", manifest_sha256="m")
    objects = Row(read=read)

    def fetch(revision="version"):
        return business_graph_generation.read_graph_object(objects, session, release, "menu", revision, "payload")

    assert fetch() is record
    with pytest.raises(DomainError) as mismatch:
        fetch("other")
    assert mismatch.value.code == "VKS_OBJECT_CORRUPT"
    release.project_id = "other"
    with pytest.raises(DomainError):
        fetch()
    assert loads == ["payload"] * 3 and parses == [b"revision"]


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
                graph_snapshot(s, actor, pid, aid, service)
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
    monkeypatch.setattr(ReadingService, "inspection_rows", lambda *args: None)
    assert report == graph_inspection.inspect_graphs(reader, actor, pid, form)


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_history_prefetch_seeks_requested_versions_and_keeps_the_project_filter(auto):
    from sqlalchemy import event
    from vks_api.graph_read_facts import read_facts
    from vks_api.service import uid

    case, pid, _, _, _, _, frozen = auto
    service = case["service"]
    rid = frozen["release_id"]
    if service.engine.dialect.name != "sqlite":
        pytest.skip("SQLite query plan")
    plans = []

    def plan(connection, cursor, statement, parameters, context, many):
        if "FROM knowledge_release" in statement and "json_each" in statement:
            raw = connection.connection.driver_connection
            plans.append([row[3] for row in raw.execute("EXPLAIN QUERY PLAN " + statement, parameters)])

    event.listen(service.engine, "before_cursor_execute", plan)
    try:
        for project in (pid, uid()):
            with ReadingService(service).db() as s, read_facts(s, project) as facts:
                facts.prepare_history(s, [rid, uid(), uid()])
                assert set(facts.releases) == ({rid} if project == pid else set())
    finally:
        event.remove(service.engine, "before_cursor_execute", plan)
    assert plans
    for steps in plans:
        assert any("SEARCH knowledge_release " in step and "id=?" in step for step in steps)
        assert not any("SEARCH knowledge_release " in step and step.endswith("(project_id=?)") for step in steps)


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
        summaries = []
        page.on("response", lambda r: summaries.append(r) if "/gaps/overview?" in r.url else None)
        page.goto(url + f"/#project={pid}&analysis={aid}&view=links&reference_tab=graph-gaps")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台").click()
        tabs = page.get_by_role("navigation", name="图谱管理分类")
        results = page.get_by_role("region", name="模块缺口清单")
        expand = results.get_by_role("button", name=fixture["raw"]["menu"]["label"], exact=True)
        expect(expand).to_be_visible()
        page.wait_for_load_state("networkidle")
        assert reads == [{"analysis_set_id": [aid], "summary": ["true"], "construction": ["true"]}]
        assert summaries[0].json()["meta"]["inspection"]["modules"]
        assert not inspections
        with page.expect_response(lambda r: "/graphs/automatic?" in r.url):
            page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        page.wait_for_load_state("networkidle")
        assert not inspections
        with page.expect_response(lambda r: "/gaps/comparison?" in r.url) as comparison:
            page.get_by_role("button", name="对比核实状态").click()
        assert comparison.value.ok
        expect(page.get_by_role("region", name="核实状态对比")).to_contain_text("全部模块 · 已匹配")
        assert len(reads) == 1
        page.get_by_role("button", name="收起对比").click()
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
        assert not inspections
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


def test_inspection_preserves_prefix_matches_without_plan_hints():
    from types import SimpleNamespace

    from vks_api.graph_outcomes import OutcomeSources

    doc = SimpleNamespace(id="d", name="管理")
    section = SimpleNamespace(name="操作", content="月卡办理调用 CardServiceImpl")
    sources = {("d", "s"): (doc, section)}
    menu = "月卡办理业务管理"
    full = OutcomeSources(sources, [menu])
    summary = OutcomeSources(sources, [menu], include_hints=False)
    assert summary.by_menu == full.by_menu
    assert summary.sections == full.sections
    assert full.hints(menu, [SimpleNamespace(document_revision_id="d")]) == ["CardServiceImpl"]
    assert not summary.by_document


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_comparison_reads_both_authorized_scopes_and_keeps_identity(auto, monkeypatch):
    from uuid import uuid4

    from sqlalchemy import event
    from vks_api.business_graph_contracts import GraphGapOverview
    from vks_api.business_graph_overview import compare_statuses
    from vks_api.business_graphs import BusinessGraphService
    from vks_api.graph_read_facts import read_facts, workspace_key

    fixture, pid, aid, _, csrf, _, frozen = auto
    web = fixture["web"]
    prefix = fixture["prefix"] + "/gaps/"
    scope = {"analysis_set_id": aid, "release_id": frozen["release_id"]}
    statements = []

    def count(*args):
        statements.append(args[2])

    engine = fixture["service"].engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        overview = web.get(prefix + "overview", params={
            "analysis_set_id": aid, "summary": True, "construction": True,
        }, headers={"Prefer": "include-inspection"})
        result = graphs.data(web.get(prefix + "comparison", params=scope))
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert len(statements) <= 100
    standalone = graphs.data(web.post(
        fixture["prefix"] + "/inspection", headers={"X-CSRF-Token": csrf},
        json={"analysis_set_id": aid, "summary": True, "limit": 100},
    ))
    assert overview.json()["meta"]["inspection"] == standalone

    service = fixture["service"]
    reader = BusinessGraphService(service)

    def fresh_key():
        with reader.reading.db() as s, read_facts(s, pid):
            return workspace_key(reader, s, fixture["owner"], pid, aid)

    cached, _ = service._graph_comparison_source
    assert fresh_key() == cached
    # An upgrade without a document edit must still invalidate persisted graph projections.
    with monkeypatch.context() as patch:
        patch.setattr("vks_api.graph_read_facts._REVIEW_POLICY_VERSION", 1)
        assert fresh_key() != cached
    assert fresh_key() == cached
    # A rolled-back write must not invalidate the previous committed read.
    with service.Session() as s:
        s.execute(text("UPDATE analysis_set SET name=name WHERE id=:aid"), {"aid": aid})
        s.rollback()
    assert fresh_key() == cached
    with service.Session.begin() as s:
        s.execute(text("UPDATE analysis_set SET name=name WHERE id=:aid"), {"aid": aid})
    assert fresh_key() != cached
    assert graphs.data(web.get(prefix + "comparison", params=scope)) == result
    assert result == {**scope, "matched": 1, "unmatched": 0, "changed": []}
    for headers in (fixture["full"], fixture["limited"]):
        assert web.get(prefix + "comparison", params=scope, headers=headers).status_code == 403
    for key in scope:
        assert web.get(prefix + "comparison", params={**scope, key: str(uuid4())}).status_code == 404

    def read(key):
        return GraphGapOverview.model_validate(graphs.data(web.get(prefix + "overview", params={key: scope[key]})))

    saved, current = read("release_id"), read("analysis_set_id")
    assert compare_statuses(saved, current).model_dump(mode="json", exclude_none=True) == result
    prior = saved.modules[0].gaps[0]
    module = current.modules[0]
    gap = module.gaps[0]
    gap.gap_id = prior.gap_id or prior.key
    gap.key = "a" * 64
    gap.status = "已核实"
    diff = compare_statuses(saved, current)
    assert diff.matched == 1 and diff.unmatched == 0
    assert [(row.before, row.gap) for row in diff.changed] == [(prior, gap)]
    serialized = diff.model_dump(mode="json")["changed"][0]
    for side in ("gap", "before"):
        assert not {"locations", "evidence", "assessment_state"} & serialized[side].keys()
    module.gaps.append(gap.model_copy())
    duplicate = compare_statuses(saved, current)
    assert (duplicate.matched, duplicate.unmatched, duplicate.changed) == (0, 2, [])


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_inspection_projection_checks_selection_and_falls_back_for_restricted_reads(auto, monkeypatch):
    fixture, pid, aid, *_ = auto
    reader = ReadingService(fixture["service"])
    owner = fixture["owner"]
    with reader.db() as session:
        analysis, release = reader.baseline(session, owner, pid, analysis_set_id=aid)
        choices, _ = reader.selections(session, analysis, release)
        rows = reader.inspection_rows(session, owner, pid, choices)
        assert rows
        entity, revision = rows[0]
        assert choices[entity.id] == revision.id
        assert reader.inspection_rows(session, owner, pid, {"different": revision.id}) == []
        for grants in ((True, False), (False, True), (False, False)):
            monkeypatch.setattr(reader, "permissions", lambda *_, grants=grants: grants)
            assert reader.inspection_rows(session, owner, pid, choices) is None


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_directory_and_initial_scene_share_budget_and_match_independent_reads(auto, monkeypatch):
    from sqlalchemy import event
    from vks_api.business_graphs import BusinessGraphService

    fixture, pid, aid, *_ = auto
    service, actor = fixture["service"], fixture["owner"]
    graphs_api = BusinessGraphService(service)
    statements = []

    def observe(*args):
        statements.append(args[2])

    event.listen(service.engine, "before_cursor_execute", observe)
    try:
        overview = graphs.data(fixture["web"].get(
            fixture["prefix"] + "/gaps/overview",
            params={"analysis_set_id": aid, "summary": True, "directory": True},
        ))
        key = next(item["graph_key"] for item in overview["modules"] if item["has_graph"])
        summary = graphs_api.summary(actor, pid, None, key, aid=aid, canvas=True)
    finally:
        event.remove(service.engine, "before_cursor_execute", observe)
    assert len(statements) <= 100
    scene = summary.initial_scene
    assert scene and scene.start_step
    args = actor, pid, None, key, scene.key
    assert summary.initial_node == graphs_api.scenario(*args, aid=aid, node=scene.start_step, compact=True)
    assert summary.initial_gaps == graphs_api.scenario(*args, aid=aid, part="gaps").gaps
    assert summary.initial_node == graphs_api.scenario(*args, aid=aid, node=scene.start_step, compact=True)
    assert service.projections.stats["canvas-node", "hit"]

    assert graphs_api.summary(actor, pid, None, key, aid=aid, canvas=True) == summary
    assert service.projections.stats["canvas", "hit"]
    from dataclasses import replace
    from vks_api.service import DomainError

    with pytest.raises(DomainError):
        graphs_api.summary(replace(actor, scopes=frozenset()), pid, None, key, aid=aid, canvas=True)
    with pytest.raises(DomainError):
        graphs_api.scenario(replace(actor, scopes=frozenset()), *args[1:], aid=aid, node=scene.start_step, compact=True)
    from vks_api.graph_editions import folder, save
    from vks_api.graph_governance import path
    from unittest.mock import Mock

    render = Mock(wraps=graphs_api._read_scene)
    monkeypatch.setattr(graphs_api, "_read_scene", render)
    for source in (folder(service, pid, key, scene.key) / "active.json", path(service, pid, key, scene.key)):
        source.parent.mkdir(parents=True, exist_ok=True)
        save(source, {})
        assert summary.initial_node == graphs_api.scenario(*args, aid=aid, node=scene.start_step, compact=True)
        assert render.called
        render.reset_mock()
        assert graphs_api.summary(actor, pid, None, key, aid=aid, canvas=True) == summary
        assert render.called
        render.reset_mock()
        assert graphs_api.summary(actor, pid, None, key, aid=aid, canvas=True) == summary
        assert not render.called
    hits = service.projections.stats["canvas", "hit"]
    monkeypatch.setattr(graphs_api.reading, "permissions", lambda *_: (True, False))
    with graphs_api.reading.db() as session:
        from vks_api.business_graphs import workspace_projection_key
        from vks_api.graph_read_facts import read_facts

        with read_facts(session, pid):
            assert workspace_projection_key(graphs_api, session, actor, pid, aid)[1] is None
    assert service.projections.stats["canvas", "hit"] == hits


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_idle_inspection_prepares_authorized_landing_and_comparison(auto):
    case, pid, aid, *_ = auto
    cache = case["service"].projections
    cache._prepare("inspection", pid, aid)
    # The first inspection can already produce the landing canvas in its
    # authorized snapshot. Only a cache hit or busy stripe needs a follow-up.
    assert ("canvas", pid, aid) not in cache.pending
    from vks_api.business_graphs import BusinessGraphService
    api = BusinessGraphService(case["service"])
    before = cache.stats["canvas", "hit"]
    summary = api.summary(case["owner"], pid, None, "example", aid=aid, canvas=True)
    assert summary.initial_scene and cache.stats["canvas", "hit"] == before + 1
    path = summary.initial_scene.main_path
    if len(path) > 1:
        node = path[1]
        hits = cache.stats["canvas-node", "hit"]
        args = (case["owner"], pid, None, "example", summary.initial_scene.key)
        actual = api.scenario(*args, aid=aid, node=node, compact=True)
        assert cache.stats["canvas-node", "hit"] == hits + 1
        cache.enabled = False
        try:
            assert actual == api.scenario(*args, aid=aid, node=node, compact=True)
        finally:
            cache.enabled = True
    assert ("comparison", pid, aid) in cache.pending
    for stage in ("comparison", "canvas", "next-node"):
        if action := cache.pending.pop((stage, pid, aid), None):
            action()
            assert not cache.stats[stage, "unavailable"]
    prefix = case["prefix"] + "/gaps/"
    query = {"analysis_set_id": aid, "summary": True, "construction": True}
    result = case["web"].get(prefix + "overview", params=query, headers={"Prefer": "include-inspection"})
    assert result.is_success and result.json()["meta"]["inspection"]
    assert cache.stats["inspection", "hit"]


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_idle_comparison_selects_only_visible_history(auto):
    from dataclasses import replace
    from vks_api.materials import MaterialService, MaterialTrash

    case, pid, aid, *_ = auto
    service, owner = case["service"], case["owner"]
    manager = MaterialService(service)

    def check():
        versions = manager.history(owner, pid, aid)["versions"]
        with ReadingService(service).db() as session:
            assert manager.latest_visible_version(session, owner, pid) == (versions[0]["id"] if versions else None)
            limited = replace(owner, scopes=owner.scopes - {"source:read"})
            assert manager.latest_visible_version(session, limited, pid) is None
        return versions

    saved = check()
    assert saved
    with service.db() as session:
        session.add(MaterialTrash(project_id=pid, kind="version", target_id=saved[0]["id"], deleted_by=owner.id))
    assert saved[0] not in check()


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_unchanged_modules_skip_scene_restore_after_authorized_reprojection(auto, monkeypatch):
    from vks_api.business_graphs import BusinessGraphService, management_summary, workspace_projection_key
    from vks_api.graph_inspection import InspectionScenes
    from vks_api.graph_read_facts import read_facts

    fixture, pid, aid, *_ = auto
    service, actor = fixture["service"], fixture["owner"]
    api = BusinessGraphService(service)
    cache = service.projections

    def inspect():
        with api.reading.db() as session, read_facts(session, pid, actor=actor, aid=aid):
            _, key = workspace_projection_key(api, session, actor, pid, aid)
            assert key is not None
            slot = cache._slot("inspection", key)
            (cache.root / slot).unlink(missing_ok=True)
            cache.hot.clear()
            cache.bytes = 0
            return management_summary(api, session, actor, pid, aid)[1]["inspection"]

    first = inspect()
    assert first["modules"]
    with monkeypatch.context() as patch:
        patch.setattr(InspectionScenes, "_restore", staticmethod(lambda group: pytest.fail("reloaded scene")))
        assert inspect() == first
    cache.enabled = False
    with api.reading.db() as session, read_facts(session, pid, actor=actor, aid=aid):
        assert management_summary(api, session, actor, pid, aid)[1]["inspection"] == first


def test_module_cache_tracks_gap_evidence_resolved_by_other_scenes():
    from types import SimpleNamespace

    from vks_api.graph_inspection import _citation_inputs

    ref = SimpleNamespace(document_revision_id="doc", section_revision_id="section", claim="claim")
    gaps = [SimpleNamespace(evidence=[ref])]
    corpus = SimpleNamespace(sections={})
    key = ("doc", "section", "claim")
    unresolved = _citation_inputs((), gaps, corpus, {})
    assert unresolved == [(key, None, None)]
    assert _citation_inputs((), gaps, corpus, {key: (True, "updated")}) != unresolved
    assert _citation_inputs((), gaps, corpus, {("doc", "section", "other"): (True, "other")}) == unresolved
    corpus.sections[key[:2]] = ("document", "chapter")
    assert _citation_inputs((key,), gaps, corpus, {}) == [(key, ("document", "chapter"), None)]


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_dashboard_counts_reuse_only_the_authorized_workspace_snapshot(auto, monkeypatch):
    fixture, pid, aid, *_ = auto
    web, service = fixture["web"], fixture["service"]
    cache = service.projections
    url = fixture["prefix"] + "/gaps/overview"
    params = {"analysis_set_id": aid, "summary": True}

    def dashboard():
        return graphs.data(web.get(url, params=params))

    with monkeypatch.context() as patch:
        patch.setattr(cache, "enabled", False)
        expected = dashboard()
    assert expected["gap_count"] and "dependency_status" not in expected["modules"][0]
    assert "gap_count" not in graphs.data(web.get(url, params={**params, "directory": True}))
    hits = cache.stats["dashboard", "hit"]
    assert dashboard() == expected
    assert cache.stats["dashboard", "hit"] == hits
    assert dashboard() == expected
    assert cache.stats["dashboard", "hit"] == hits + 1
    assert web.get(url, params=params, headers=fixture["limited"]).status_code == 403

    # Invalidate the authorized inputs without changing the output.
    with service.Session.begin() as session:
        session.execute(text("UPDATE analysis_set SET name=name WHERE id=:aid"), {"aid": aid})
    assert dashboard() == expected
    assert cache.stats["dashboard", "hit"] == hits + 1
    # The existing background inspection can also supply the smaller projection.
    with service.Session.begin() as session:
        session.execute(text("UPDATE analysis_set SET name=name WHERE id=:aid"), {"aid": aid})
    graphs.data(web.get(url, params={**params, "construction": True}, headers={"Prefer": "include-inspection"}))
    assert dashboard() == expected
    assert cache.stats["dashboard", "hit"] == hits + 2

    # Coverage receipts are atomically published outside the SQLite epoch.
    directory = service.data_dir / "business-graphs" / "supplement-coverage" / pid
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "unused.json").write_text("{}")
    assert dashboard() == expected
    assert cache.stats["dashboard", "hit"] == hits + 2
