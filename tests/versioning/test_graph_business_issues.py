"""Same-scope proof, permissions and independent business issue history."""

import re

import pytest
from vks_api.materials import MaterialService
from vks_api.models import Artifact, Revision
from vks_api.versioning.service import VersionService

from tests.interactive import test_materials
from tests.versioning import test_graph_evolution
from tests.versioning.test_fixed_library_export import data, login

materials = test_graph_evolution.materials
pilot = test_graph_evolution.pilot
evolution = test_graph_evolution.evolution

SCOPE = {
    "workflow": "回写失败通知", "environment": "验收环境", "configuration": "站内信通知开启",
    "applicable_version": "验收构建 2",
}
PROOFS = {
    "requirement": ("制度要求", "回写失败时必须向经办人发站内信。", None),
    "observation": ("运行观察", "R-7 首测触发回写失败后，没有生成站内信，经办人未收件。", "requirement_unmet"),
    "verification": ("整改复测", "R-7 同配置复测触发回写失败，已生成站内信，经办人确认收件。", "requirement_met"),
}


@pytest.fixture
def notification(evolution):
    case = evolution
    svc, owner, pid, aid = (case[key] for key in ("service", "owner", "pid", "aid"))
    manager = MaterialService(svc)
    documents = [test_materials.stage(
        svc, owner, manager, pid, aid, "documents", f"# {title}\n\n{quote}\n", filename=f"{role}.md",
    ) for role, (title, quote, _) in PROOFS.items()]
    test_materials.activate(svc, owner, manager, pid, aid, documents)
    case["notification_packages"] = {role: row["package_id"] for role, row in zip(PROOFS, documents, strict=True)}
    saved = VersionService(svc).save_workspace(
        owner, pid, {"name": "通知验收资料", "analysis_set_id": aid}, "notification-evidence",
    )
    web, root = case["web"], case["base"]
    selector = {"analysis_set_id": aid, "target_release_id": saved["release_id"]}
    sources = data(web.get(root + "/sources", params=selector))["items"]
    anchors = {}
    for role, (title, quote, outcome) in PROOFS.items():
        row = next(item for item in sources if item["section_label"] == title)
        doc, sec = row["document_revision_id"], row["section_revision_id"]
        evidence = data(web.get(root + f"/sources/{doc}/{sec}", params=selector))
        start = evidence["text"].index(quote)
        anchors[role] = {
            "kind": role, "outcome": outcome, "release_id": saved["release_id"], "scope": SCOPE,
            "passage": {"document_revision_id": doc, "section_revision_id": sec, "start": start,
                        "end": start + len(quote), "quote": quote},
        }
    return case, anchors


def test_business_issue_lifecycle_requires_evidence_and_keeps_graph_revision(notification):
    case, proof = notification
    web, root = case["web"], case["base"] + "/issues"
    versions = VersionService(case["service"])
    before = versions.context(case["owner"], case["pid"])["commit_id"]
    csrf = login(web)

    def write(method, suffix, form, key):
        return web.request(method, root + suffix, json=form, headers={"X-CSRF-Token": csrf, "Idempotency-Key": key})

    form = {
        "title": "回写失败时未发送站内信", "scope": SCOPE, "impact": "经办人未及时收到失败通知",
        "assignee": "通知模块维护人", "verification_plan": "同配置再次触发 R-7，并核对收件记录",
        "evidence": [proof["requirement"]],
    }
    candidate = test_graph_evolution.created(write("POST", "", form, "open-notification"))
    assert candidate["state"] == "candidate" and candidate["version"] == 1
    assert test_graph_evolution.created(write("POST", "", form, "open-notification")) == candidate
    path = "/" + candidate["id"]
    confirm = {"expected_version": 1, "state": "confirmed", "reason": "已核对首测记录"}

    assert write("PATCH", path, confirm, "no-observation").status_code == 422
    cross_scope = {**proof["observation"], "scope": {**SCOPE, "configuration": "站内信通知关闭"}}
    assert write("PATCH", path, {**confirm, "evidence": [cross_scope]}, "different-config").status_code == 422
    false_observation = {**proof["requirement"], "kind": "observation", "outcome": "requirement_unmet"}
    assert write("PATCH", path, {**confirm, "evidence": [false_observation]}, "reuse-requirement").status_code == 422
    confirm["evidence"] = [proof["observation"]]
    confirmed = data(write("PATCH", path, confirm, "confirmed"))
    assert confirmed["version"] == 2 and len(confirmed["evidence"]) == 2
    assert write("PATCH", path, confirm, "stale-confirm").status_code == 412

    data(write("PATCH", path, {"expected_version": 2, "state": "remediating", "reason": "已修正通知触发条件"}, "repair"))
    close = {"expected_version": 3, "state": "closed", "reason": "同配置复测已收件"}
    assert write("PATCH", path, close, "no-verification").status_code == 422
    close["evidence"] = [proof["verification"]]
    closed = data(write("PATCH", path, close, "close"))
    assert closed["state"] == "closed" and closed["version"] == 4
    assert data(write("PATCH", path, confirm, "confirmed")) == confirmed
    first = data(web.get(root + path + "/history", params={"limit": 2}))
    assert [item["state"] for item in first["items"]] == ["closed", "remediating"]
    second = data(web.get(root + path + "/history", params={"before": first["next_before"]}))
    assert [item["state"] for item in second["items"]] == ["confirmed", "candidate"]
    assert data(web.get(root, params={"state": "closed"}))["items"] == [closed]
    assert versions.context(case["owner"], case["pid"])["commit_id"] == before

    limited = case["service"].create_token(case["owner"], case["pid"], {
        "name": "通知只读", "scopes": ["knowledge:read"],
    })
    headers = {"Authorization": "Bearer " + limited["token"]}
    assert data(web.get(root, headers=headers))["items"] == [closed]
    with case["service"].db() as session:
        chapter = session.get(Revision, proof["observation"]["passage"]["section_revision_id"])
        session.get(Artifact, chapter.artifact_id).sensitivity = "confidential"
    assert data(web.get(root, headers=headers))["items"] == []
    assert web.get(root + path + "/history", headers=headers).status_code == 404


def test_resumable_chapter_scan_and_identical_content_reuse(notification, monkeypatch):
    from vks_api import graph_evolution_runs

    case, sources = notification
    post, web = case["post"], case["web"]
    root = "/graph-evolution/runs"
    source = sources["requirement"]
    form = {"analysis_set_id": case["aid"], "target_release_id": source["release_id"], "mode": "project",
            "chapters_per_job": 2}
    calls = []
    original = graph_evolution_runs.rule_claims

    def extraction(text, heading):
        calls.append(text)
        return original(text, heading)

    monkeypatch.setattr(graph_evolution_runs, "rule_claims", extraction)

    def accepted(response):
        assert response.status_code == 202, response.text
        return response.json()["data"]

    run = accepted(post(root, form, "analyze-project"))
    assert accepted(post(root, form, "analyze-project")) == run
    assert run["coverage"]["total"] >= 3 and run["coverage"]["queued"] == run["coverage"]["total"]
    pending = case["base"] + "/runs/" + run["id"]
    with monkeypatch.context() as patch:
        from vks_api.versioning import export

        patch.setattr(export, "selected_entities", lambda *_: pytest.fail("expanded the entire saved project"))
        case["service"].process_job(run["job_id"])
    first = data(web.get(pending))
    assert first["state"] == "partial" and first["coverage"]["analyzed"] == 2
    assert first["cursor"]
    with monkeypatch.context() as patch:
        from vks_api.reading import ReadingService

        patch.setattr(ReadingService, "inspection_rows", lambda *_: None)
        assert data(web.get(pending)) == first
    resumed = accepted(post(root + "/" + run["id"] + "/resume", {}, "continue-analysis"))
    data(post(root + "/" + run["id"] + "/cancel", {}, "cancel-analysis"))
    assert data(web.get(pending))["state"] == "cancelled"
    assert resumed["id"] == run["id"]
    checkpoint = data(web.get(pending))["coverage"]["analyzed"]
    assert checkpoint == 2
    next_run = accepted(post(root + "/" + run["id"] + "/resume", {}, "restart-analysis"))
    assert next_run["job_id"] != resumed["job_id"]
    while next_run["state"] in ("queued", "partial"):
        case["service"].process_job(next_run["job_id"])
        next_run = data(web.get(pending))
        if next_run["state"] == "partial":
            next_run = accepted(post(root + "/" + run["id"] + "/resume", {}, f"continue-{len(calls)}"))
    assert next_run["state"] == "ready" and next_run["coverage"]["analyzed"] == run["coverage"]["total"]
    first_count = len(calls)
    warm = accepted(post(root, {**form, "chapters_per_job": 100}, "repeat-analysis"))
    assert warm["coverage"]["queued"] == 0 and warm["coverage"]["reused"] == run["coverage"]["total"]
    case["service"].process_job(warm["job_id"])
    status = data(web.get(case["base"] + "/runs/" + warm["id"]))
    assert status["state"] == "ready" and status["coverage"]["reused"] == run["coverage"]["total"]
    assert len(calls) == first_count


def test_unassigned_discovery_can_be_reviewed_and_promoted_to_exact_proposal(notification):
    case, source = notification
    web, post, base = case["web"], case["post"], case["base"]
    payload = {"analysis_set_id": case["aid"], "target_release_id": source["requirement"]["release_id"], "mode": "project"}
    response = post("/graph-evolution/runs", payload, "notifications-project-analysis")
    assert response.status_code == 202, response.text
    run = response.json()["data"]
    case["service"].process_job(run["job_id"])
    path = base + "/runs/" + run["id"] + "/discoveries"
    page = data(web.get(path, params={"state": "verification_needed", "limit": 1}))
    [requirement] = page["items"]
    assert requirement["passage"]["quote"] == PROOFS["requirement"][1]
    assert not requirement["targets"]
    assert not data(web.get(base + "/issues"))["items"]

    csrf = login(web)
    identity = {key: requirement[key] for key in ("section_id", "fact_digest")}

    def decide(action, **kwargs):
        return data(web.patch(path + "/decisions", json={
            **identity, "action": action, "reason": "人工核对同一退款场景的通知条件", **kwargs,
        }, headers={"X-CSRF-Token": csrf}))

    assert decide("ignore")["state"] == "ignored"
    assert not data(web.get(path, params={"state": "verification_needed"}))["items"]
    assert decide("reset")["state"] == "verification_needed"
    choices = data(web.get(path + "/targets/example"))
    target = next(item for item in choices if item["step_key"] == "secret_step" and item["scenario_key"] == "normal")
    assigned = decide("map", target=target)
    assert assigned["state"] == "mapped"
    preview = test_graph_evolution.created(web.post(path + "/proposal", json={
        **identity, "kind": "rule", "target_release_id": payload["target_release_id"],
    }, headers={"X-CSRF-Token": csrf, "Idempotency-Key": "promote-notification"}))
    assert preview["graph_key"] == target["graph_key"]
    assert preview["groups"][0]["change"]["source"]["quote"] == requirement["passage"]["quote"]
    assert preview["groups"][0]["fact"]["digest"] == requirement["fact_digest"]
    applied = data(web.post(base + "/proposals/" + preview["id"] + "/apply", json={
        **test_graph_evolution.apply_request(preview, 0),
    }, headers={"X-CSRF-Token": csrf, "Idempotency-Key": "publish-notification"}))
    params = {"analysis_set_id": case["aid"], "graph_key": target["graph_key"]}
    historical = data(web.get(base + "/revisions/" + applied["revision_id"] + "/facts", params=params))
    [index] = historical["fact_targets"]
    assert index["fact"]["digest"] == requirement["fact_digest"]
    assert (index["element_key"], index["field_path"]) == ("secret_step", "action")

    from sqlalchemy import select
    from vks_api.graph_evolution_models import GraphEvolutionFactTarget

    with case["service"].Session() as session:
        [reverse] = session.scalars(select(GraphEvolutionFactTarget).where(
            GraphEvolutionFactTarget.project_id == case["pid"],
        )).all()
        assert reverse.graph_revision_id == applied["revision_id"]
        assert reverse.fact_id == requirement["fact_id"]

    svc, owner, pid, aid = (case[key] for key in ("service", "owner", "pid", "aid"))
    manager = MaterialService(svc)
    test_materials.activate(svc, owner, manager, pid, aid, remove=[case["notification_packages"]["requirement"]])
    changed = VersionService(svc).save_workspace(
        owner, pid, {"name": "移出制度要求", "analysis_set_id": aid}, "removed-requirement",
    )
    response = web.post(base + "/runs", json={
        "analysis_set_id": aid, "target_release_id": changed["release_id"], "mode": "changes",
    }, headers={"X-CSRF-Token": csrf, "Idempotency-Key": "project-scan-after-removal"})
    assert response.status_code == 202, response.text
    run = response.json()["data"]
    svc.process_job(run["job_id"])
    findings = data(web.get(f"{base}/runs/{run['id']}/discoveries", params={"state": "evidence_changed"}))["items"]
    loss = next(item for item in findings if item["fact_digest"] == requirement["fact_digest"])
    assert {(item["graph_key"], item["step_key"]) for item in loss["targets"]} == {("example", "secret_step")}
    assert any(item["scenario_key"] == "normal" for item in loss["targets"])


def test_model_extraction_validates_proof_and_reuses_budgeted_result(notification, monkeypatch):
    import json

    from sqlalchemy import select
    from vks_api import ai_gateway
    from vks_api.association_inference import response_for
    from vks_api.graph_evolution_extraction import FACT_FIELDS

    case, sources = notification
    svc, web, post = case["service"], case["web"], case["post"]
    evidence = sources["requirement"]
    quote = evidence["passage"]["quote"]
    requests = []

    def fake_request(config, body):
        requests.append(body)
        assert quote in json.loads(body["input"][1]["content"])["source_1"]
        return response_for({"claims": [{
            **dict.fromkeys(FACT_FIELDS), "level": "requirement", "quote": quote, "predicate": "发站内信",
        }]}, "responses", (122, 57), [])

    monkeypatch.setattr(ai_gateway, "request_model", fake_request)
    with svc.db() as s:
        s.add(ai_gateway.ModelPolicy(
            project_id=case["pid"], settings={"enabled": True, "allow_external": True, "model_id": "fixture"},
        ))
    form = {
        "analysis_set_id": case["aid"], "target_release_id": evidence["release_id"], "mode": "changes",
        "engine": "model", "document_revision_ids": [evidence["passage"]["document_revision_id"]],
    }

    def run(key):
        response = post("/graph-evolution/runs", form, key)
        assert response.status_code == 202, response.text
        run = response.json()["data"]
        svc.process_job(run["job_id"])
        url = case["base"] + "/runs/" + run["id"]
        return data(web.get(url)), data(web.get(url + "/discoveries"))["items"]

    first, findings = run("extract-model")
    assert first["coverage"]["analyzed"] == 1
    assert findings[0]["assertion"]["predicate"] == "发站内信"
    second, _ = run("reuse-model")
    assert len(requests) == 1 and second["coverage"]["reused"] == 1
    with svc.db() as s:
        [ledger] = s.scalars(select(ai_gateway.ModelUsage)).all()
        assert ledger.state == "succeeded" and ledger.input_tokens == 122
        chapter = s.get(Revision, evidence["passage"]["section_revision_id"])
        s.get(Artifact, chapter.artifact_id).sensitivity = "confidential"
    blocked, findings = run("model-egress-restricted")
    assert blocked["coverage"]["limited"] == 1 and not findings
    assert len(requests) == 1


def test_project_discovery_and_issue_entry_in_browser(notification, tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    case, proof = notification
    with native_studio(case["web"].app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(url + f"/#project={case['pid']}&analysis={case['aid']}&view=links&reference_tab=graph-gaps&graph_diagnostic=1")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            page.get_by_role("button", name="项目发现", exact=True).click()
            dialog = page.get_by_role("dialog", name="项目发现", exact=True)
            dialog.get_by_label("分析范围").select_option("project")
            dialog.get_by_role("button", name="核对分析范围", exact=True).click()
            preview = dialog.get_by_role("region", name="可分析资料")
            expect(preview.get_by_text(proof["requirement"]["passage"]["document_revision_id"], exact=True)).to_be_visible()
            assert not data(case["web"].get(case["base"] + "/runs", params={"analysis_set_id": case["aid"]}))
            with page.expect_response(lambda response: response.url.endswith("/graph-evolution/runs")
                                      and response.request.method == "POST") as queued:
                dialog.get_by_role("button", name="开始分析", exact=True).click()
            response = queued.value
            assert response.status == 202, response.text()
            assert len(response.request.all_headers()["if-match"]) == 66
            case["service"].process_job(response.json()["data"]["job_id"])
            expect(dialog.get_by_role("status").filter(has_text="分析完成")).to_be_visible()
            expect(dialog.get_by_text("最近完成", exact=False)).to_be_visible()
            expect(dialog.locator(".graph-evolution-detail")).to_be_visible()
            dialog.get_by_label("发现状态").select_option("verification_needed")
            result = dialog.get_by_role("button", name="制度要求", exact=False)
            expect(result).to_be_visible()
            result.click()
            expect(dialog.get_by_text(PROOFS["requirement"][1], exact=True)).to_be_visible()
            assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
            dialog.get_by_role("button", name="创建场景草案", exact=True).click()
            with page.expect_response(lambda response: "/graph-evolution/menus?" in response.url) as menu_list:
                dialog.get_by_label("采用依据的保存版").select_option(proof["requirement"]["release_id"])
            available = menu_list.value
            assert available.ok, available.text()
            [empty_menu] = [item for item in available.json()["data"]["items"] if not item["has_graph"]]
            menu = dialog.get_by_label("原型菜单")
            menu.select_option(empty_menu["graph_key"])
            dialog.get_by_label("场景名称").fill("退款通知主流程")
            dialog.get_by_label("适用范围").fill("前台退款")
            dialog.get_by_label("步骤 1", exact=True).fill("触发失败通知")
            dialog.get_by_role("button", name="核对新场景差异").click()
            review = page.get_by_role("dialog", name="核对图谱差异")
            expect(review.get_by_text(PROOFS["requirement"][1], exact=True)).to_be_visible()
            review.get_by_role("button", name="关闭", exact=True).click()
            menu.select_option("")
            with page.expect_response(lambda response: "/graph-evolution/proposals?" in response.url) as reopened:
                menu.select_option(empty_menu["graph_key"])
            assert len(reopened.value.json()["data"]) == 1
            dialog.get_by_role("button", name="退款通知主流程 · 通知验收资料 · 待核对", exact=True).click()
            expect(review.get_by_text(PROOFS["requirement"][1], exact=True)).to_be_visible()
            review.get_by_role("button", name="应用所选（1 组）", exact=True).click()
            expect(review.get_by_text("图谱已更新", exact=True)).to_be_visible()
            review.get_by_role("button", name="查看图谱", exact=True).click()
            expect(page.get_by_role("button", name="触发失败通知", exact=False).first).to_be_visible()
            assert "scenario=scenario-" in page.url
            page.get_by_role("button", name="返回业务完整性", exact=True).click()
            expect(page.get_by_role("region", name="图谱管理")).to_be_visible()
            page.get_by_role("button", name=re.compile(r"^项目任务(?:，|$)")).click()
            tasks = page.get_by_role("dialog", name="项目任务", exact=True)
            tasks.get_by_role("button", name="全部任务", exact=True).click()
            tasks.get_by_role("button", name="打开分析记录", exact=True).click()
            expect(dialog.get_by_role("status").filter(has_text="分析完成")).to_be_visible()
            assert "graph_run=" in page.url
            dialog.get_by_role("button", name="关闭", exact=True).click()
            page.get_by_role("button", name="业务问题", exact=True).click()
            issues = page.get_by_role("dialog", name="项目业务问题")
            expect(issues.get_by_text("当前范围没有可读取的业务问题。", exact=True)).to_be_visible()
            issues.get_by_role("button", name="登记业务问题", exact=True).click()
            create = page.get_by_role("dialog", name="登记待核实业务问题")
            create.get_by_role("button", name="选取适用要求", exact=True).click()
            picker = page.get_by_role("dialog", name="选择证据原文")
            expect(picker.get_by_label("资料版本")).to_be_visible()
        finally:
            browser.close()


def test_parallel_model_runs_share_the_same_inflight_chapter(notification, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from sqlalchemy import select
    from vks_api import ai_gateway
    from vks_api.association_inference import response_for

    case, sources = notification
    svc, web, post = case["service"], case["web"], case["post"]
    source = sources["requirement"]
    entered, release = Event(), Event()

    def fake_request(_config, _body):
        assert not entered.is_set(), "the same chapter was sent to the model twice"
        entered.set()
        assert release.wait(10)
        return response_for({"claims": []}, "responses", (12, 2), [])

    monkeypatch.setattr(ai_gateway, "request_model", fake_request)
    with svc.db() as s:
        s.add(ai_gateway.ModelPolicy(
            project_id=case["pid"], settings={"enabled": True, "allow_external": True, "model_id": "fixture"},
        ))
    endpoint = "/graph-evolution/runs"
    form = {"analysis_set_id": case["aid"], "target_release_id": source["release_id"], "engine": "model",
            "document_revision_ids": [source["passage"]["document_revision_id"]]}
    first, second = [post(endpoint, form, key).json()["data"] for key in ("first-flight", "second-flight")]
    second_url = case["base"] + "/runs/" + second["id"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(svc.process_job, first["job_id"])
        try:
            assert entered.wait(10)
            svc.process_job(second["job_id"])
            assert data(web.get(second_url))["coverage"]["queued"] == 1
        finally:
            release.set()
        task.result()
    resumed = post(endpoint + "/" + second["id"] + "/resume", {}, "resume-shared-result")
    assert resumed.status_code == 202, resumed.text
    svc.process_job(resumed.json()["data"]["job_id"])
    assert data(web.get(second_url))["coverage"]["reused"] == 1
    with svc.db() as s:
        [record] = s.scalars(select(ai_gateway.ModelUsage)).all()
        assert record.state == "succeeded"


def test_extraction_does_not_turn_a_negative_statement_into_positive_fact():
    from vks_api.association_inference import response_for
    from vks_api.graph_evolution_extraction import FACT_FIELDS, extract_response
    from vks_api.service import DomainError

    quote = "系统不会发站内信。"
    claim = {**dict.fromkeys(FACT_FIELDS), "predicate": "发站内信", "quote": quote, "level": "description"}
    with pytest.raises(DomainError) as error:
        extract_response({"protocol": "responses"}, response_for({"claims": [claim]}, "responses", (10, 10), []), quote)
    assert error.value.code == "VKS_INVALID_EVIDENCE"


def test_model_extraction_keeps_only_individually_verified_claims():
    from vks_api.association_inference import response_for
    from vks_api.graph_evolution_extraction import FACT_FIELDS, extract_response

    quote = "系统提交前必须检查账单。"
    valid = {**dict.fromkeys(FACT_FIELDS), "predicate": "检查账单", "quote": quote, "level": "requirement"}
    invalid = {**valid, "predicate": "签署合同"}
    response = response_for({"claims": [invalid, {"quote": quote}, valid, valid]}, "responses", (24, 42), [])
    claims, counts, complete = extract_response({"protocol": "responses"}, response, quote)
    assert counts == (24, 42) and not complete
    assert [(claim.quote, claim.predicate, claim.start) for claim in claims] == [(quote, "检查账单", 0)]


def test_uncertain_model_submission_is_not_sent_again(notification, monkeypatch):
    from sqlalchemy import select
    from vks_api import ai_gateway
    from vks_api.service import DomainError

    case, sources = notification
    svc, post, web = case["service"], case["post"], case["web"]
    item = sources["requirement"]
    calls = []

    def uncertain(_config, body):
        calls.append(body)
        raise DomainError("VKS_MODEL_UNAVAILABLE", "模型请求送达情况未知", 503, retryable=True)

    monkeypatch.setattr(ai_gateway, "request_model", uncertain)
    with svc.db() as session:
        session.add(ai_gateway.ModelPolicy(
            project_id=case["pid"], settings={"enabled": True, "allow_external": True, "model_id": "fixture"},
        ))
    form = {"analysis_set_id": case["aid"], "target_release_id": item["release_id"], "engine": "model",
            "document_revision_ids": [item["passage"]["document_revision_id"]]}
    for name in ("first-uncertain", "repeat-uncertain"):
        response = post("/graph-evolution/runs", form, name)
        assert response.status_code == 202, response.text
        run = response.json()["data"]
        svc.process_job(run["job_id"])
        summary = data(web.get(case["base"] + "/runs/" + run["id"]))
        assert summary["coverage"]["outcome_unknown"] == 1
    assert len(calls) == 1
    with svc.db() as session:
        [usage] = session.scalars(select(ai_gateway.ModelUsage)).all()
        assert usage.state == "failed" and usage.input_tokens + usage.output_tokens == usage.reservation_tokens


def test_removed_chapter_yields_historical_evidence_change_until_source_revocation(notification):
    case, proof = notification
    svc, owner, web = (case[key] for key in ("service", "owner", "web"))
    pid, aid = case["pid"], case["aid"]
    token = svc.create_token(owner, pid, {"name": "受限分析者", "scopes": ["knowledge:read", "knowledge:edit"]})
    headers = {"Authorization": "Bearer " + token["token"]}

    def scan(saved_release, key):
        response = web.post(case["base"] + "/runs", json={
            "analysis_set_id": aid, "target_release_id": saved_release, "mode": "changes",
        }, headers={**headers, "Idempotency-Key": key})
        assert response.status_code == 202, response.text
        run = response.json()["data"]
        svc.process_job(run["job_id"])
        return case["base"] + "/runs/" + run["id"]

    original = proof["observation"]["release_id"]
    scan(original, "first-scope")
    manager = MaterialService(svc)
    test_materials.activate(svc, owner, manager, pid, aid, remove=[case["notification_packages"]["observation"]])
    new = VersionService(svc).save_workspace(owner, pid, {"name": "移出首测记录", "analysis_set_id": aid}, "removed-observation")
    path = scan(new["release_id"], "second-scope")
    assert data(web.get(path, headers=headers))["coverage"]["removed"] >= 1
    changed = data(web.get(path + "/discoveries", params={"state": "evidence_changed"}, headers=headers))["items"]
    assert any(item["passage"]["quote"] == PROOFS["observation"][1] and item["release_id"] == original for item in changed)

    before = data(web.get(path, headers=headers))["coverage"]["removed"]
    assert before >= 1
    with svc.db() as s:
        section = s.get(Revision, proof["observation"]["passage"]["section_revision_id"])
        s.get(Artifact, section.artifact_id).sensitivity = "confidential"
    after = data(web.get(path, headers=headers))["coverage"]["removed"]
    assert after < before
    hidden = data(web.get(path + "/discoveries", params={"state": "evidence_changed"}, headers=headers))["items"]
    assert all(item["passage"]["quote"] != PROOFS["observation"][1] for item in hidden)


def test_pending_scan_keeps_document_and_managed_graph_basis_after_both_change(notification):
    case, proof = notification
    web, base, post = case["web"], case["base"], case["post"]
    form = {"analysis_set_id": case["aid"], "mode": "project"}

    def start(key):
        response = post("/graph-evolution/runs", form, key)
        assert response.status_code == 202, response.text
        row = response.json()["data"]
        return row, base + f"/runs/{row['id']}/discoveries"

    run, path = start("freeze-scan")
    prior = data(web.get(path + "/targets/example"))
    old_target = next(item for item in prior if (item["scenario_key"], item["step_key"]) == ("normal", "secret_step"))

    proposal = test_graph_evolution.created(post("/graph-evolution/proposals", {
        **case["input"], "changes": case["changes"][:1],
    }, "update-graph-during-analysis"))
    data(post(f"/graph-evolution/proposals/{proposal['id']}/apply", test_graph_evolution.apply_request(proposal, 0),
              "publish-graph-during-analysis"))
    service, owner, pid, aid = (case[key] for key in ("service", "owner", "pid", "aid"))
    test_materials.activate(service, owner, MaterialService(service), pid, aid,
                            remove=[case["notification_packages"]["requirement"]])
    service.process_job(run["job_id"])

    old = data(web.get(path, params={"state": "verification_needed"}))["items"]
    requirement = next(item for item in old if item["passage"] == proof["requirement"]["passage"])
    assert data(web.get(path + "/targets/example")) == prior
    source = data(web.get(path + f"/{requirement['section_id']}/{requirement['fact_digest']}/source"))
    assert source["commit_id"] and source["release_id"] is None
    assert source["passage"] == requirement["passage"]
    csrf = data(web.get("/api/v1/auth/session"))["csrf_token"]
    response = web.patch(path + "/decisions", json={
        "section_id": requirement["section_id"], "fact_digest": requirement["fact_digest"],
        "action": "map", "reason": "旧扫描结果不能直接采用到新图谱", "target": old_target,
    }, headers={"X-CSRF-Token": csrf})
    assert response.status_code == 412

    fresh, new_path = start("new-scan-after-material-and-graph-change")
    assert fresh["scope_fingerprint"] != run["scope_fingerprint"]
    actual = data(web.get(new_path + "/targets/example"))
    assert {row["graph_version"] for row in actual}.isdisjoint({row["graph_version"] for row in prior})
    service.process_job(fresh["job_id"])
    assert all(item["passage"] != requirement["passage"] for item in data(web.get(new_path))["items"])


def test_legacy_scan_keeps_ranked_candidates_after_the_graph_file_changes(pilot):
    from tests.interactive.test_business_graphs import private_json

    web, service, aid = (pilot[key] for key in ("web", "service", "aid"))
    raw = pilot["raw"]
    pid, release = raw["project_id"], raw["release_id"]
    root = pilot["path"].parent
    private_json(root / "projects" / f"{pid}.json", {
        "schema_version": 1, "project_id": pid,
        "menus": [{"graph_key": "example", "menu": raw["menu"], "source_release_id": release}],
    })
    initial = raw["steps"][0]
    initial["action"] = "The example."
    private_json(pilot["path"], raw)
    base = f"/api/v5/projects/{pid}/graph-evolution/runs"

    def scan(key):
        response = web.post(base, json={"analysis_set_id": aid, "target_release_id": release, "mode": "project"},
                            headers={"X-CSRF-Token": login(web), "Idempotency-Key": key})
        assert response.status_code == 202, response.text
        run = response.json()["data"]
        service.process_job(run["job_id"])
        return base + f"/{run['id']}/discoveries"

    def public_fact(path):
        return next(item for item in data(web.get(path))["items"] if item["passage"]["quote"] == "The example.")

    original = scan("legacy-before-new-content")
    old_fact = public_fact(original)
    assert old_fact["targets"] and old_fact["targets"][0]["step_key"] == initial["key"]
    initial["label"] = "Replacement step label"
    initial["action"] = "Changed operation"
    private_json(pilot["path"], raw)
    assert public_fact(original) == old_fact
    latest = scan("legacy-new-content")
    assert public_fact(latest)["targets"] == []
    assert any(item["step_label"] == initial["label"] for item in data(web.get(latest + "/targets/example")))


def test_discovery_pages_batch_visible_facts_and_review_decisions(evolution):
    from collections import Counter

    from sqlalchemy import event

    case = evolution
    service, owner, pid, aid, web = (case[key] for key in ("service", "owner", "pid", "aid", "web"))
    manager = MaterialService(service)
    markdown = "\n\n".join(f"## 分页条款 {i:02}\n\n办理第 {i:02} 项时必须复核本次业务原始记录。"
                           for i in range(40))
    material = test_materials.stage(service, owner, manager, pid, aid, "documents", markdown,
                                    filename="discovery-pages.md")
    test_materials.activate(service, owner, manager, pid, aid, [material])
    release = VersionService(service).save_workspace(
        owner, pid, {"name": "发现列表分页", "analysis_set_id": aid}, "discovery-pages",
    )
    scope = {"analysis_set_id": aid, "target_release_id": release["release_id"]}
    chapters = data(web.get(case["base"] + "/sources", params={**scope, "query": "分页条款"}))["items"]
    [document] = {row["document_revision_id"] for row in chapters}
    start = case["post"]("/graph-evolution/runs", {**scope, "mode": "project", "document_revision_ids": [document]},
                         "scan-discovery-pages")
    assert start.status_code == 202
    run = start.json()["data"]
    service.process_job(run["job_id"])
    endpoint = case["base"] + f"/runs/{run['id']}/discoveries"

    visits = Counter()

    def count_sql(_conn, _cursor, statement, _params, _context, _many):
        for table in ("graph_fact_revision", "graph_evolution_decision"):
            if f"from {table}" in statement.lower():
                visits[table] += 1

    event.listen(service.engine, "before_cursor_execute", count_sql)
    try:
        first = data(web.get(endpoint, params={"limit": 30}))
    finally:
        event.remove(service.engine, "before_cursor_execute", count_sql)

    assert len(first["items"]) == 30 and first["next_cursor"]
    assert visits == {"graph_fact_revision": 1, "graph_evolution_decision": 1}
    remaining = data(web.get(endpoint, params={"after": first["next_cursor"], "limit": 30}))
    combined = first["items"] + remaining["items"]
    assert len(combined) == len({row["id"] for row in combined}) == 40
    assert combined == data(web.get(endpoint, params={"limit": 100}))["items"]
