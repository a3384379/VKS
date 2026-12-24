from sqlalchemy import select
from vks_api.models import Relation

from test_audit_navigation import audit_site as audit_site  # pytest fixture registration
from pathlib import Path
from playwright.sync_api import expect
from test_audit_navigation import signed_page
from vks_api.scenarios import ScenarioService
from vks_api.knowledge import KnowledgeService
from packages.source_snapshots.snapshots import Snapshot, bundle_bytes

ROOT = Path(__file__).resolve().parents[2]


def test_graph_uses_bounded_server_data_and_scrolls_all_100_nodes_instead_of_radial_13(audit_site):
    s = audit_site
    service = s["service"]
    actor = s["owner"]
    clone = KnowledgeService(service).clone(actor, s["pid"], s["a"], "Map fixture", "map-fixture-clone")
    aid = clone["id"]
    content = (
        '<main data-vks-page="ui.page.map-many"><h1>Map fixture</h1>'
        + "".join(f'<button data-vks-action="ui.action.map-{i}">Map action {i}</button>' for i in range(150))
        + "</main>"
    ).encode()
    raw = bundle_bytes(
        Snapshot("local", "map", {"map.html": content}),
        "charge-demo",
        "map-fixture",
        source_key="map-ui",
        role="prototype",
    )
    with service.db() as db:
        service._commit_bundle(db, s["pid"], actor.id, service._parse(raw, "charge-demo"), aid)
    entity = next(
        row for row in service.workspace(actor, s["pid"], aid)["pages"] if row["stable_key"] == "ui.page.map-many"
    )
    with signed_page(s, f"/#view=graph&project={s['pid']}&baseline=draft:{aid}&entity={entity['entity_id']}") as page:
        expect(page.locator(".graph-node")).to_have_count(100)
        expect(page.get_by_text("已达到 100 节点上限", exact=False)).to_be_visible()
        assert page.locator(".v2-graph-scroll").evaluate("(el)=>el.scrollHeight>el.clientHeight")
        output = ROOT / "output/playwright"
        output.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(output / "v2-bounded-knowledge-map.png"), full_page=True)
        # Add permission-backed links among visible neighbors, then expand the
        # same root to exercise the dense vector paths and keyboard edge list.
        with service.db() as db:
            links = sorted(db.scalars(select(Relation).where(
                Relation.analysis_set_id == aid, Relation.from_revision_id == entity["entity_revision_id"]
            )), key=lambda row: row.to_revision_id)
            db.add_all(Relation(
                project_id=s["pid"], analysis_set_id=aid, from_revision_id=left.to_revision_id,
                to_revision_id=right.to_revision_id, relation_type="depends_on", evidence_ids=left.evidence_ids,
            ) for left in links[:15] for right in links[15:30])
        with page.expect_response(lambda r: "/knowledge-map?" in r.url and "depth=2" in r.url) as loaded:
            page.get_by_label("展开层级").select_option("2")
        edge_count = len(loaded.value.json()["data"]["edges"])
        assert edge_count > 300
        expect(page.locator(".graph-count")).to_contain_text(f"{edge_count} 条关系")
        expect(page.locator(".graph-edges text")).to_have_count(16)
        assert page.locator(".graph-inner *").count() < 1000
        details = page.locator(".graph-detail details")
        details.locator("summary").press("Enter")
        expect(details.locator("li")).to_have_count(40)
        details.get_by_role("button", name="下一页").press("Enter")
        expect(details.get_by_role("status")).to_have_text("2 / 3")
        with service.db() as db:
            for relation in db.scalars(
                select(Relation).where(
                    Relation.analysis_set_id == aid, Relation.from_revision_id == entity["entity_revision_id"]
                )
            ):
                relation.validity_status = "stale"
        page.get_by_label("仅有效关系", exact=True).check()
        expect(page.locator(".graph-node")).to_have_count(1)
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth+1")


def test_saved_trajectory_comparison_shows_exact_observation_without_business_requests(audit_site):
    s = audit_site
    record = ScenarioService(s["service"]).captures(s["owner"], s["pid"])[0]
    with signed_page(s, f"/#view=workbench&project={s['pid']}&baseline=draft:{s['a']}") as page:
        expect(page.get_by_label("右侧轨迹", exact=True).locator("option")).not_to_have_count(0)
        page.get_by_label("右侧轨迹", exact=True).select_option("capture:" + record["id"])
        requests = []
        page.on("request", lambda r: requests.append((r.method, r.url)))
        page.get_by_role("button", name="比较已保存轨迹", exact=True).click()
        expect(page.get_by_label("右侧轨迹观察快照", exact=True)).to_be_visible()
        expect(page.get_by_text("固定比较摘要：", exact=False)).to_be_visible()
        assert not [row for row in requests if row[0] in ("POST", "PUT", "DELETE")]
        assert all(url.startswith(s["url"]) or url.startswith("data:") for _, url in requests)


def test_late_state_replay_response_keeps_selected_trajectory_and_completed_comparison(audit_site):
    s = audit_site
    record = ScenarioService(s["service"]).captures(s["owner"], s["pid"])[0]
    held, requests = [], []

    def prepare(page):
        # Hold the actual read request. The comparison completes first, then the
        # original state response arrives; no fabricated API payload or sleep.
        page.route("**/api/v2/projects/*/state-replay?*", lambda route: held.append(route))
        page.on("request", lambda request: requests.append(request.url))

    with signed_page(s, f"/#view=workbench&project={s['pid']}&baseline=draft:{s['a']}", prepare=prepare) as page:
        left = page.get_by_label("左侧轨迹", exact=True)
        right = page.get_by_label("右侧轨迹", exact=True)
        left.select_option("capture:" + record["id"])
        right.select_option("capture:" + record["id"])
        page.get_by_role("button", name="比较已保存轨迹", exact=True).click()
        expect(page.get_by_label("右侧轨迹观察快照", exact=True)).to_be_visible()
        before = page.get_by_text("固定比较摘要：", exact=False).text_content()
        assert held
        option_requests = sum("/trajectory-options?" in url for url in requests)
        # Vite's development StrictMode may start then abort an initial effect.
        # Release every held request without turning an aborted one into a retry.
        for route in held:
            route.continue_()
        held.clear()
        expect(page.get_by_label("回放场景", exact=True)).to_be_visible()
        expect(left).to_have_value("capture:" + record["id"])
        expect(page.get_by_label("右侧轨迹观察快照", exact=True)).to_be_visible()
        expect(page.get_by_text("固定比较摘要：", exact=False)).to_have_text(before)
        assert sum("/trajectory-options?" in url for url in requests) == option_requests
        assert sum("/trajectory-comparison?" in url for url in requests) == 1


def test_revoked_sensitive_grants_clear_previously_loaded_trajectory_on_workspace_refresh(audit_site):
    from vks_api.models import Member
    from vks_api.knowledge_tasks import KnowledgeTaskService, TaskInput

    s = audit_site
    record = ScenarioService(s["service"]).captures(s["owner"], s["pid"])[0]
    job = KnowledgeTaskService(s["service"]).create(
        s["owner"],
        s["pid"],
        TaskInput(analysis_set_id=s["a"], task_kind="project_overview").model_dump(),
        "ui-role-refresh",
    )
    try:
        with signed_page(s, f"/#view=workbench&project={s['pid']}&baseline=draft:{s['a']}") as page:
            page.get_by_label("右侧轨迹", exact=True).select_option("capture:" + record["id"])
            page.get_by_role("button", name="比较已保存轨迹", exact=True).click()
            expect(page.get_by_label("右侧轨迹观察快照", exact=True)).to_be_visible()
            with s["service"].db() as db:
                db.get(Member, (s["pid"], s["owner"].id)).role = "editor"
            # An unrelated queued task causes the normal workspace/session poll.
            # Membership changes do not advance the knowledge selection version.
            expect(page.get_by_label("右侧轨迹观察快照", exact=True)).not_to_be_visible(timeout=10000)
            expect(
                page.get_by_label("右侧轨迹", exact=True).locator(f'option[value="capture:{record["id"]}"]')
            ).to_have_count(0)
    finally:
        with s["service"].db() as db:
            db.get(Member, (s["pid"], s["owner"].id)).role = "admin"
        s["service"].cancel_job(s["owner"], job["id"])
