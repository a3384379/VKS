"""Exercise event delivery, pinned scopes and project rollout controls."""

from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from vks_api import identity
from vks_api.business_graphs import BusinessGraphService
from vks_api.graph_evolution import GraphEvolution
from vks_api.graph_evolution_models import (
    GraphEvolutionEvent,
    GraphEvolutionEventDelivery,
    GraphEvolutionRun,
    GraphEvolutionSchedule,
)
from vks_api.graph_evolution_runs import GraphScanService
from vks_api.graph_evolution_scan_contracts import GraphScheduleInput
from vks_api.graph_evolution_schedule import configure, dispatch_graph_events, record_event
from vks_api.materials import MaterialService
from vks_api.models import Artifact, Job, KnowledgeOriginEvent, Project, Revision, now
from vks_api.service import ALL_SCOPES, Actor
from vks_api.versioning.restore import RestoreService
from vks_api.versioning.service import VersionService

from tests.interactive import test_materials
from tests.interactive.test_document_navigation import zip_docs
from tests.versioning import test_graph_business_issues, test_graph_evolution
from tests.versioning.test_fixed_library_export import data, login

materials = test_graph_business_issues.materials
pilot = test_graph_business_issues.pilot
evolution = test_graph_business_issues.evolution
notification = test_graph_business_issues.notification


def schedule(case, mode, key):
    web = case["web"]
    if "_schedule_csrf" not in case:
        case["_schedule_csrf"] = login(web)
    csrf = case["_schedule_csrf"]
    return data(web.put(case["base"] + "/schedule", params={"analysis_set_id": case["aid"]},
                        json={"mode": mode}, headers={"X-CSRF-Token": csrf, "Idempotency-Key": key}))


def runs(case):
    return data(case["web"].get(case["base"] + "/runs", params={"analysis_set_id": case["aid"]}))


def test_scan_scope_requires_renewed_preview_after_a_visible_document_changes(notification):
    case, proofs = notification
    svc, pid, web, owner = (case[key] for key in ("service", "pid", "web", "owner"))
    route = case["base"] + "/runs"
    form = {"analysis_set_id": case["aid"], "mode": "project"}
    headers = {"X-CSRF-Token": login(web), "Idempotency-Key": "start-from-preview"}
    versions = VersionService(svc)
    before = versions.context(owner, pid)["commit_id"]

    def preview(selection):
        return data(web.post(route + "/preview", json=selection, headers=headers))

    original = preview(form)
    saved = {**form, "target_release_id": proofs["requirement"]["release_id"]}
    saved_scope = preview(saved)
    assert proofs["requirement"]["passage"]["document_revision_id"] in {
        row["document_revision_id"] for row in saved_scope["documents"]
    }
    assert original["chapters"] == sum(row["chapters"] for row in original["documents"])
    assert versions.context(owner, pid)["commit_id"] == before and not runs(case)
    test_graph_evolution.save_sources(case, "changed-after-preview", refund="# 新退款条款\n\n退款后须复核。\n")
    assert preview(saved) == saved_scope
    current = versions.context(owner, pid)["commit_id"]
    response = web.post(route, json=form, headers={**headers, "If-Match": f'"{original["fingerprint"]}"'})
    assert response.status_code == 412
    assert versions.context(owner, pid)["commit_id"] == current and not runs(case)

    renewed = preview(form)
    headers["If-Match"] = f'"{renewed["fingerprint"]}"'
    response = web.post(route, json=form, headers=headers)
    assert response.status_code == 202, response.text
    receipt = response.json()["data"]
    assert receipt["coverage"]["total"] == renewed["chapters"]
    replay = web.post(route, json=form, headers=headers)
    assert replay.status_code == 202 and replay.json()["data"]["id"] == receipt["id"]


def test_event_delivery_pins_input_and_coalesces_workspace_and_saved_version_events(notification):
    case, _ = notification
    svc, pid, web = case["service"], case["pid"], case["web"]
    assert not runs(case)
    dispatch_graph_events(svc)
    assert not runs(case)
    assert schedule(case, "shadow", "enable-shadow")["mode"] == "shadow"
    dispatch_graph_events(svc)
    [first] = runs(case)
    assert first["automatic"] and not first["review_allowed"]
    assert first["coverage"]["queued"] > 0

    changed = "# 普通退款规则\n\n退款后必须复核原实收单。\n"
    test_graph_evolution.save_sources(case, "one-authorized-chapter-changed", refund=changed)
    dispatch_graph_events(svc)
    assert [row["id"] for row in runs(case)] == [first["id"]]
    svc.process_job(first["job_id"])
    old = data(web.get(case["base"] + f"/runs/{first['id']}"))
    assert old["state"] == "ready"
    assert old["coverage"]["failed"] == 0
    assert old["coverage"]["analyzed"] == first["coverage"]["queued"]
    dispatch_graph_events(svc)
    second, previous = runs(case)
    assert previous["id"] == first["id"]
    assert second["coverage"]["queued"] == 1
    assert second["coverage"]["reused"] >= 4
    svc.process_job(second["job_id"])

    with svc.db() as s:
        kinds = set(s.scalars(select(GraphEvolutionEvent.kind).where(GraphEvolutionEvent.project_id == pid)))
        assert {"configuration", "workspace", "saved_version"} <= kinds
        delivery = s.scalars(select(GraphEvolutionEventDelivery).where(GraphEvolutionEventDelivery.run_id == second["id"]))
        assert len(list(delivery)) >= 2
        assert s.scalar(select(KnowledgeOriginEvent.id).where(
            KnowledgeOriginEvent.project_id == pid, KnowledgeOriginEvent.processed.is_(False),
        ))
        record_event(s, pid, "workspace")
        record_event(s, pid, "workspace")
    dispatch_graph_events(svc)
    assert [row["id"] for row in runs(case)] == [second["id"], first["id"]]
    with svc.db() as s:
        assert len(list(s.scalars(select(GraphEvolutionEventDelivery).where(
            GraphEvolutionEventDelivery.run_id == second["id"], GraphEvolutionEventDelivery.outcome == "unchanged",
        )))) == 2


def test_manifest_reconciliation_after_missing_event_and_shadow_promotion_guard(notification, monkeypatch):
    case, proofs = notification
    svc, pid, web = case["service"], case["pid"], case["web"]
    schedule(case, "shadow", "start-shadow-policy")
    dispatch_graph_events(svc)
    [first] = runs(case)
    svc.process_job(first["job_id"])
    root = case["base"] + f"/runs/{first['id']}/discoveries"
    discoveries = data(web.get(root, params={"state": "verification_needed"}))["items"]
    requirement = next(row for row in discoveries if row["passage"]["quote"] == test_graph_business_issues.PROOFS["requirement"][1])
    choice = next(row for row in data(web.get(root + "/targets/example")) if row["step_key"] == "secret_step")
    body = {"section_id": requirement["section_id"], "fact_digest": requirement["fact_digest"],
            "action": "map", "target": choice, "reason": "核对退款通知步骤。"}
    csrf = {"X-CSRF-Token": case["_schedule_csrf"]}
    assert web.patch(root + "/decisions", json=body, headers=csrf).status_code == 409
    assert schedule(case, "review", "open-review")["mode"] == "review"
    assert data(web.patch(root + "/decisions", json=body, headers=csrf))["state"] == "mapped"
    proposal = test_graph_evolution.created(web.post(root + "/proposal", json={
        "section_id": body["section_id"], "fact_digest": body["fact_digest"], "kind": "rule",
        "target_release_id": proofs["requirement"]["release_id"],
    }, headers={**csrf, "Idempotency-Key": "draft-from-automatic-run"}))
    assert proposal["origin_run_id"] == first["id"]

    schedule(case, "shadow", "disable-review")
    blocked = web.post(case["base"] + f"/proposals/{proposal['id']}/apply",
                       json=test_graph_evolution.apply_request(proposal, 0),
                       headers={**csrf, "Idempotency-Key": "try-shadow-apply"})
    assert blocked.status_code == 409
    changed = "# 普通退款规则\n\n收款已回写时必须复核原实收单编号。\n"
    test_graph_evolution.save_sources(case, "changed-without-usable-event", refund=changed)
    with svc.db() as s:
        already_seen = select(GraphEvolutionEventDelivery.event_id)
        s.execute(delete(GraphEvolutionEvent).where(GraphEvolutionEvent.project_id == pid, GraphEvolutionEvent.id.not_in(already_seen)))
        s.get(GraphEvolutionSchedule, pid).next_check_at = now()
    monkeypatch.setenv("VKS_GRAPH_EVOLUTION_SCHEDULE", "0")
    dispatch_graph_events(svc)
    assert [row["id"] for row in runs(case)] == [first["id"]]
    monkeypatch.delenv("VKS_GRAPH_EVOLUTION_SCHEDULE")
    dispatch_graph_events(svc)
    latest, _ = runs(case)
    assert latest["id"] != first["id"] and latest["coverage"]["queued"] == 1
    with svc.db() as s:
        assert s.get(GraphEvolutionRun, latest["id"]).scope["automatic"]["commit_id"]


def test_rights_change_invalidates_queued_automatic_worker(notification):
    case, _ = notification
    svc, owner, pid = case["service"], case["owner"], case["pid"]
    user = identity.create_user(svc, owner, {
        "username": "scan-editor", "display_name": "扫描编辑者", "password": "isolated-test-password",
    })

    def as_role(role):
        with svc.Session() as s:
            version = s.get(Project, pid).row_version
        identity.set_member(svc, owner, pid, {"user_id": user["id"], "role": role, "status": "active"}, version)

    as_role("admin")
    actor = Actor(user["id"], frozenset(ALL_SCOPES), True)
    scanner = GraphScanService(GraphEvolution(BusinessGraphService(svc)))
    configure(scanner, actor, pid, case["aid"], GraphScheduleInput(mode="review"), "other-admin-config")
    dispatch_graph_events(svc)
    with svc.Session() as s:
        [run] = s.scalars(select(GraphEvolutionRun).where(GraphEvolutionRun.actor_id == actor.id))
        job_id = run.job_id
    as_role("viewer")
    svc.process_job(job_id)
    dispatch_graph_events(svc)
    with svc.Session() as s:
        job = s.get(Job, job_id)
        assert job.state == "failed" and job.error_json["code"] == "VKS_FORBIDDEN"
        assert s.get(GraphEvolutionSchedule, pid).status == "access_changed"
        event = s.scalar(select(GraphEvolutionEvent).where(
            GraphEvolutionEvent.project_id == pid, GraphEvolutionEvent.kind == "visibility",
        ).order_by(GraphEvolutionEvent.created_at.desc()).limit(1))
        assert s.get(GraphEvolutionEventDelivery, ("graph_evolution", event.id)).outcome == "access_changed"


def test_removal_and_restore_advance_the_scan_without_reextracting_unchanged_chapters(notification):
    case, _ = notification
    svc, owner, pid = (case[name] for name in ("service", "owner", "pid"))
    versions = VersionService(svc)
    before = versions.context(owner, pid)["commit_id"]
    schedule(case, "review", "enable-before-delete")
    dispatch_graph_events(svc)
    [first] = runs(case)
    svc.process_job(first["job_id"])
    test_graph_evolution.save_sources(case, "retire-source-auto", remove=True)
    dispatch_graph_events(svc)
    retired, _ = runs(case)
    assert retired["coverage"]["removed"] == 1 and retired["coverage"]["queued"] == 0
    svc.process_job(retired["job_id"])
    generation = versions.context(owner, pid)["workspace_generation"]
    restore = RestoreService(versions)
    plan = restore.prepare(owner, pid, before, "project", None, generation)
    receipt = restore.apply(owner, pid, plan["plan_id"], plan["fingerprint"], "undo-source-removal")
    dispatch_graph_events(svc)
    restored, *_ = runs(case)
    assert restored["id"] != retired["id"]
    assert restored["coverage"]["removed"] == 0 and restored["coverage"]["queued"] == 0
    assert restored["coverage"]["reused"] == first["coverage"]["total"]
    with svc.Session() as s:
        assert s.get(GraphEvolutionRun, restored["id"]).scope["automatic"]["commit_id"] == receipt["commit_id"]


def test_embed_dependency_change_only_requeues_affected_chapters(notification):
    case, _ = notification
    svc, owner, pid, aid = (case[name] for name in ("service", "owner", "pid", "aid"))
    manager = MaterialService(svc)

    def install(text, package_id=None):
        archive = zip_docs([
            ("host.md", "# 业务说明\n\n## 适用条件\n\n办理时必须核对 ![[生效规则#限制]]。\n\n## 无关章节\n\n记录处理历史。"),
            ("rules.md", "# 生效规则\n\n## 限制\n\n" + text),
        ])
        package = test_materials.stage(svc, owner, manager, pid, aid, "documents", archive,
                                       filename="embeds.zip", package_id=package_id)
        test_materials.activate(svc, owner, manager, pid, aid, [package])
        return package["package_id"]

    package = install("单笔退款必须核对原单。")
    schedule(case, "shadow", "enable-embed-tracking")
    dispatch_graph_events(svc)
    [first] = runs(case)
    svc.process_job(first["job_id"])
    install("原单金额超过门槛时必须人工复核。", package)
    dispatch_graph_events(svc)
    refreshed, _ = runs(case)
    with svc.Session() as s:
        a = s.get(GraphEvolutionRun, first["id"]).scope["automatic"]["dependencies"]
        b = s.get(GraphEvolutionRun, refreshed["id"]).scope["automatic"]["dependencies"]
    assert len(a) == len(b) == 1 and a.keys() == b.keys() and a != b
    assert refreshed["coverage"]["queued"] == 2


def test_auto_scan_resumes_remaining_chapters_in_the_same_run(notification, monkeypatch):
    case, _ = notification
    svc, pid = case["service"], case["pid"]
    monkeypatch.setattr("vks_api.graph_evolution_schedule.CHAPTERS_PER_SCAN_JOB", 2)
    schedule(case, "shadow", "small-background-batch")
    dispatch_graph_events(svc)
    [started] = runs(case)
    svc.process_job(started["job_id"])
    [partial] = runs(case)
    assert partial["state"] == "partial" and partial["coverage"]["analyzed"] == 2
    with svc.db() as s:
        s.get(GraphEvolutionSchedule, pid).next_check_at = now()
    dispatch_graph_events(svc)
    [continued] = runs(case)
    assert continued["id"] == started["id"] and continued["job_id"] != started["job_id"]
    svc.process_job(continued["job_id"])
    assert runs(case)[0]["coverage"]["analyzed"] == 4


def test_studio_enables_shadow_scan_and_opens_the_result(notification, tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright
    from vks_api.jobs import run_pending

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    case, _ = notification
    svc = case["service"]
    with (
        native_studio(case["web"].app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.goto(url + f"/#project={case['pid']}&analysis={case['aid']}&view=business-graphs&graph_diagnostic=1")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        page.get_by_role("button", name="项目发现", exact=True).click()
        dialog = page.get_by_role("dialog", name="项目发现", exact=True)
        dialog.get_by_text("自动扫描设置", exact=True).click()
        dialog.get_by_label("自动扫描模式").select_option("shadow")
        with page.expect_response(lambda response: "/graph-evolution/schedule?" in response.url
                                  and response.request.method == "PUT") as update:
            dialog.get_by_role("button", name="保存自动扫描设置", exact=True).click()
        assert update.value.ok, update.value.text()
        monkeypatch.setenv("VKS_TASK_MODE", "local")
        run_pending(svc, run_pipeline=False)
        [run] = runs(case)
        svc.process_job(run["job_id"])
        dialog.get_by_label("分析记录").select_option(run["id"])
        expect(dialog.get_by_role("status").filter(has_text="分析完成")).to_be_visible()
        expect(dialog.get_by_text("这批自动发现仅供核对", exact=False)).to_be_visible()
        dialog.get_by_label("发现状态").select_option("verification_needed")
        dialog.get_by_role("button", name="制度要求", exact=False).click()
        expect(dialog.get_by_text(test_graph_business_issues.PROOFS["requirement"][1], exact=True)).to_be_visible()
        expect(dialog.get_by_role("button", name="创建场景草案", exact=True)).to_have_count(0)


REVIEWER_PASSWORD = "isolated-reviewer-password"


def reviewer(case, name="graph-reviewer"):
    service, owner, pid = (case[key] for key in ("service", "owner", "pid"))
    user = identity.create_user(service, owner, {
        "username": name, "display_name": "图谱审阅人", "password": REVIEWER_PASSWORD,
    })
    with service.Session() as session:
        generation = session.get(Project, pid).row_version
    identity.set_member(service, owner, pid, {"user_id": user["id"], "role": "editor", "status": "active"}, generation)
    with service.Session() as session:
        generation = session.get(Project, pid).row_version
    identity.set_member_permissions(service, owner, pid, {
        "user_id": user["id"], "permissions": ["trace:read"],
    }, generation)
    return user["id"]


def set_sensitivity(case, proof, sensitivity):
    with case["service"].db() as session:
        chapter = session.get(Revision, proof["passage"]["section_revision_id"])
        session.get(Artifact, chapter.artifact_id).sensitivity = sensitivity


def extract_automatic(case):
    dispatch_graph_events(case["service"])
    started = runs(case)[0]
    case["service"].process_job(started["job_id"])
    return data(case["web"].get(case["base"] + "/runs/" + started["id"]))


def test_reviewers_share_only_authorized_automatic_findings_and_keep_private_work(notification):
    case, proof = notification
    root, owner_web = case["base"], case["web"]
    service, owner, pid = (case[key] for key in ("service", "owner", "pid"))
    user_id = reviewer(case)
    with service.db() as session:
        for artifact in session.scalars(select(Artifact).where(Artifact.project_id == pid, Artifact.sensitivity == "confidential")):
            artifact.sensitivity = "internal"
    set_sensitivity(case, proof["observation"], "confidential")
    review_web = TestClient(owner_web.app)
    reviewer_login = data(review_web.post("/api/v1/auth/login", json={
        "username": "graph-reviewer", "password": REVIEWER_PASSWORD,
    }))
    review_auth = {"X-CSRF-Token": reviewer_login["csrf_token"]}
    params = {"analysis_set_id": case["aid"]}
    private = case["post"]("/graph-evolution/runs", params, "private-owner-run").json()["data"]["id"]
    schedule(case, "shadow", "private-shadow")
    original = extract_automatic(case)
    path = root + "/runs/" + original["id"]
    found = path + "/discoveries"
    assert data(review_web.get(root + "/runs", params=params)) == []
    assert review_web.get(path).status_code == 404
    assert review_web.get(root + "/runs/" + private).status_code == 404

    schedule(case, "review", "share-with-editors")
    [shared] = data(review_web.get(root + "/runs", params=params))
    assert shared == data(review_web.get(path))
    assert shared["id"] == original["id"] and shared["shared"]
    assert "job_id" not in shared and shared["cursor"] is None
    assert shared["coverage"]["total"] < original["coverage"]["total"]
    assert shared["scope_fingerprint"] != original["scope_fingerprint"]
    assert review_web.post(path + "/cancel", json={}, headers=review_auth).status_code == 404
    assert review_web.post(path + "/resume", json={}, headers={**review_auth, "Idempotency-Key": "foreign-resume"}).status_code == 404

    public_quote = proof["requirement"]["passage"]["quote"]
    private_quote = proof["observation"]["passage"]["quote"]
    owner_items = data(owner_web.get(found))["items"]
    hidden = next(row for row in owner_items if row["passage"]["quote"] == private_quote)
    visible = data(review_web.get(found))["items"]
    public = next(row for row in visible if row["passage"]["quote"] == public_quote)
    assert private_quote not in {row["passage"]["quote"] for row in visible}
    hidden_source = found + f"/{hidden['section_id']}/{hidden['fact_digest']}/source"
    visible_source = found + f"/{public['section_id']}/{public['fact_digest']}/source"
    assert data(owner_web.get(hidden_source))["passage"]["quote"] == private_quote
    assert review_web.get(hidden_source).status_code == 404
    exact = data(review_web.get(visible_source))
    assert exact["commit_id"] and not exact["release_id"]
    assert exact["text"][exact["passage"]["start"] - exact["offset"]:exact["passage"]["end"] - exact["offset"]] == public_quote
    wrong_step = {"graph_key": "example", "graph_version": "0" * 64, "graph_title": "x",
                  "scenario_key": "normal", "scenario_label": "x", "step_key": "absent", "step_label": "x"}
    assert review_web.patch(found + "/decisions", json={
        "section_id": hidden["section_id"], "fact_digest": hidden["fact_digest"], "action": "map",
        "target": wrong_step, "reason": "核对前需要查阅对应资料。",
    }, headers=review_auth).status_code == 404

    target = next(row for row in data(review_web.get(found + "/targets/example")) if row["step_key"] == "secret_step")
    candidate = {"section_id": public["section_id"], "fact_digest": public["fact_digest"]}
    mapped = data(review_web.patch(found + "/decisions", json={
        **candidate, "action": "map", "target": target, "reason": "核对规则归属的真实步骤。",
    }, headers=review_auth))
    assert mapped["state"] == "mapped"
    assert next(row["state"] for row in data(owner_web.get(found))["items"] if row["id"] == public["id"]) != "mapped"
    made = test_graph_evolution.created(review_web.post(found + "/proposal", json={
        **candidate, "kind": "rule", "target_release_id": proof["requirement"]["release_id"],
    }, headers={**review_auth, "Idempotency-Key": "reviewer-proposal"}))
    proposal_path = root + f"/proposals/{made['id']}"
    assert owner_web.get(proposal_path).status_code == 404
    assert data(review_web.get(proposal_path))["can_apply"]

    def apply(key):
        return review_web.post(proposal_path + "/apply", json=test_graph_evolution.apply_request(made, 0),
                               headers={**review_auth, "Idempotency-Key": key})

    schedule(case, "shadow", "disable-shared-review")
    assert review_web.get(path).status_code == 404
    assert not data(review_web.get(proposal_path))["can_apply"]
    assert apply("deny-reviewer-shadow").status_code == 409
    schedule(case, "review", "reenable-shared-review")
    assert data(apply("reviewer-authorized-apply"))["changed"]
    set_sensitivity(case, proof["requirement"], "confidential")
    refreshed = data(review_web.get(path))
    assert refreshed["coverage"]["total"] == shared["coverage"]["total"] - 1
    assert refreshed["visibility_fingerprint"] != shared["visibility_fingerprint"]
    assert public_quote not in review_web.get(found).text
    assert review_web.get(visible_source).status_code == 404
    assert review_web.get(proposal_path).status_code == 404

    with service.db() as session:
        for artifact in session.scalars(select(Artifact).where(Artifact.project_id == pid)):
            artifact.sensitivity = "confidential"
    assert data(review_web.get(root + "/runs", params=params)) == []
    assert review_web.get(path).status_code == 404
    assert review_web.get(found).status_code == 404
    assert review_web.get(found + "/targets/example").status_code == 404

    with service.Session() as session:
        generation = session.get(Project, pid).row_version
    identity.set_member(service, owner, pid, {"user_id": user_id, "role": "viewer", "status": "active"}, generation)
    assert review_web.get(path).status_code == 403
    assert review_web.get(root + "/runs", params=params).status_code == 403


def test_studio_closes_shared_original_when_reviewer_loses_access(notification, tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    case, proofs = notification
    reviewer(case, "browser-reviewer")
    schedule(case, "review", "enable-browser-review")
    run = extract_automatic(case)
    proof = proofs["requirement"]
    quote = proof["passage"]["quote"]
    with (
        native_studio(case["web"].app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.goto(url + f"/#project={case['pid']}&analysis={case['aid']}&view=business-graphs&graph_diagnostic=1")
        page.get_by_label("登录名", exact=True).fill("browser-reviewer")
        page.get_by_label("密码", exact=True).fill(REVIEWER_PASSWORD)
        with page.expect_response(lambda response: response.url.endswith("/api/v1/auth/login")) as signed_in:
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
        assert signed_in.value.ok, signed_in.value.text()
        page.get_by_role("button", name="项目发现", exact=True).click()
        dialog = page.get_by_role("dialog", name="项目发现", exact=True)
        dialog.get_by_label("分析记录").select_option(run["id"])
        expect(dialog.get_by_role("status").filter(has_text="项目共享扫描")).to_be_visible()
        expect(dialog.get_by_role("button", name="取消分析", exact=True)).to_have_count(0)
        expect(dialog.get_by_role("button", name="继续分析", exact=True)).to_have_count(0)
        dialog.get_by_role("button", name="制度要求", exact=False).click()
        dialog.get_by_role("button", name="查看发现原文", exact=True).click()
        exact = page.get_by_role("dialog", name="核对发现原文", exact=True)
        expect(exact.locator("mark")).to_have_text(quote)

        set_sensitivity(case, proof, "confidential")
        expect(exact).to_have_count(0, timeout=12000)
        expect(dialog.get_by_text(quote, exact=False)).to_have_count(0)
        expect(dialog.get_by_role("status").filter(has_text="项目共享扫描")).to_be_visible()

        schedule(case, "shadow", "stop-sharing-in-browser")
        expect(dialog.get_by_role("status").filter(has_text="项目共享扫描")).to_have_count(0, timeout=12000)
        expect(dialog.get_by_role("button", name="查看发现原文", exact=True)).to_have_count(0)


def test_rollout_stops_schedule_and_graph_writes_independently_and_replays_after_recovery(notification, monkeypatch):
    case, proofs = notification
    service, owner, pid, web = (case[key] for key in ("service", "owner", "pid", "web"))
    root = case["base"]
    versions = VersionService(service)
    historical = versions.context(owner, pid, release_id=case["before"])["root_hash"]
    scene = case["graph"] + "/scenarios/normal"
    saved_params = {"release_id": case["before"]}
    old_graph = data(web.get(scene, params=saved_params))

    schedule(case, "shadow", "drill-shadow")
    dispatch_graph_events(service)
    [first] = runs(case)
    service.process_job(first["job_id"])
    findings = root + f"/runs/{first['id']}/discoveries"
    fact = next(row for row in data(web.get(findings))["items"]
                if row["passage"] == proofs["requirement"]["passage"])
    target = next(row for row in data(web.get(findings + "/targets/example"))
                  if (row["scenario_key"], row["step_key"]) == ("normal", "secret_step"))
    checked = {"section_id": fact["section_id"], "fact_digest": fact["fact_digest"]}
    csrf = {"X-CSRF-Token": case["_schedule_csrf"]}
    binding = {**checked, "action": "map", "target": target, "reason": "在隔离演练中核对规则归属。"}
    assert web.patch(findings + "/decisions", headers=csrf, json=binding).status_code == 409
    schedule(case, "review", "drill-review")
    assert data(web.patch(findings + "/decisions", headers=csrf, json=binding))["state"] == "mapped"

    def post(path, body, key):
        return web.post(root + path, json=body, headers={**csrf, "Idempotency-Key": key})

    accepted = test_graph_evolution.created(post(f"/runs/{first['id']}/discoveries/proposal", {
        **checked, "kind": "rule", "target_release_id": proofs["requirement"]["release_id"],
    }, "drill-first-candidate"))
    first_apply = f"/proposals/{accepted['id']}/apply"
    first_body = test_graph_evolution.apply_request(accepted, 0)
    monkeypatch.setenv("VKS_GRAPH_EVOLUTION_SCHEDULE", "0")
    first_receipt = data(post(first_apply, first_body, "drill-adopt-first"))
    assert first_receipt["changed"]
    dispatch_graph_events(service)
    assert [row["id"] for row in runs(case)] == [first["id"]]

    next_proposal = test_graph_evolution.created(post("/proposals", {
        **case["input"], "target_release_id": proofs["requirement"]["release_id"], "changes": [case["changes"][2]],
    }, "drill-post-stop-candidate"))
    next_apply = f"/proposals/{next_proposal['id']}/apply"
    next_body = test_graph_evolution.apply_request(next_proposal, 0)
    monkeypatch.setenv("VKS_GRAPH_EVOLUTION_APPLY", "0")
    assert post(next_apply, next_body, "drill-blocked-next").status_code == 409
    assert data(post(first_apply, first_body, "drill-adopt-first")) == first_receipt
    assert versions.context(owner, pid)["commit_id"] == first_receipt["commit_id"]
    assert versions.context(owner, pid, release_id=case["before"])["root_hash"] == historical
    assert data(web.get(scene, params=saved_params)) == old_graph
    assert any(row["id"] == fact["id"] for row in data(web.get(findings))["items"])

    monkeypatch.delenv("VKS_GRAPH_EVOLUTION_APPLY")
    recovered = data(post(next_apply, next_body, "drill-blocked-next"))
    assert recovered["changed"] and recovered["commit_id"] != first_receipt["commit_id"]
    assert data(post(next_apply, next_body, "drill-blocked-next")) == recovered
    monkeypatch.delenv("VKS_GRAPH_EVOLUTION_SCHEDULE")
    dispatch_graph_events(service)
    new_run, old = runs(case)
    assert new_run["id"] != old["id"] == first["id"]
    service.process_job(new_run["job_id"])
    assert data(web.get(root + f"/runs/{new_run['id']}"))["state"] == "ready"
    assert versions.context(owner, pid, release_id=case["before"])["root_hash"] == historical
    assert data(web.get(scene, params=saved_params)) == old_graph
