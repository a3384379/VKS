"""A batch reuses saved explanations and the HTML includes their exact citations."""

import base64
import gzip
import json
from datetime import datetime, timedelta

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
from vks_api import ai_gateway
from vks_api.explanation_batches import KIND, explanation_history
from vks_api.materials import MaterialService, StudioWorkspace
from vks_api.models import Artifact, uid
from vks_api.readonly_export import projection
from vks_api.service import future
from vks_api.vector_rag import VectorRag
from vks_api.versioning.service import VersionService

from tests.interactive import test_assistant
from tests.interactive.test_explanation_separation import saved_binding
from tests.interactive.test_knowledge import current, form, root
from tests.interactive.test_native_documents_browser import login, native_studio, studio_menu_action
from tests.prototype.test_v3_workflow import _headers
from tests.ui.test_frontend_browser import chromium_path

workspace = test_assistant.workspace
interactive = test_assistant.interactive
assistant = test_assistant.assistant


@pytest.fixture
def direct_lecture(assistant):
    """Exercise a single renewal or lecture step without the optional inspection/import phase."""
    (web, service, owner, pid, aid, _, package, section, raw), body, calls = assistant
    grant = service.create_token(owner, pid, {"name": "lecture editor", "scopes": ["knowledge:read", "knowledge:edit"]})
    return (web, service, owner, pid, aid, grant, package, section, raw), body, calls


def test_batch_starts_with_a_range_from_recent_matching_model_history(assistant):
    (web, service, owner, pid, aid, grant, package, section, _), _body, calls = assistant
    selection = current(web, pid, aid, grant)["selection_version"]
    response = web.post(
        root(pid) + "/bindings", json=form(aid, package, section), headers=_headers(grant, selection, "history-binding")
    )
    assert response.status_code == 200
    binding = saved_binding(web, pid, aid, grant)
    started = future(-200)
    ended = (datetime.fromisoformat(started) + timedelta(seconds=100)).isoformat().replace("+00:00", "Z")
    with service.db() as s:
        previous = service._new_job(
            s, owner, pid, KIND, {"analysis_set_id": aid, "_run_started_at": started, "items": {}}
        )
        previous.state, previous.attempt, previous.updated_at = "succeeded", 1, ended
        previous.result_json = {"items": {"previous-item": "saved"}}
        usage = ai_gateway.ModelUsage(
            project_id=pid,
            actor_id=owner.id,
            model_id="synthetic",
            ledger_id=uid(),
            created_at=started,
            state="succeeded",
            reservation_tokens=0,
            reservation_cost_micro=0,
        )
        ledger = ai_gateway.ModelLedger(id=usage.ledger_id, project_id=pid, day=started[:10])
        s.add(ledger)
        s.flush()
        s.add(usage)
    with service.db() as s:
        assert explanation_history(s, pid, aid, owner.id, "different-model", 1) is None
        assert explanation_history(s, pid, aid, owner.id, "synthetic", 3) is None
        assert explanation_history(s, pid, aid, owner.id, "synthetic", 0) is None

    selection = current(web, pid, aid, grant)["selection_version"]
    login_result = web.post("/api/v1/auth/session", json={"bootstrap_token": service.bootstrap_token})
    path = root(pid) + "/explanation-batches"
    response = web.post(
        path,
        json={"analysis_set_id": aid, "binding_ids": [binding["id"]]},
        headers={
            "X-CSRF-Token": login_result.json()["data"]["csrf_token"],
            "If-Match": str(selection),
            "Idempotency-Key": "with-history",
        },
    )
    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert data["processed"] == 0 and data["history"] == {"lower_seconds": 70, "upper_seconds": 150}
    assert web.get(path + "/latest", params={"analysis_set_id": aid}).json()["data"]["history"] == data["history"]
    assert not calls


def test_batch_lecture_persists_reuses_and_exports(assistant, monkeypatch):
    (web, service, owner, pid, aid, grant, package, section, _raw), body, _calls = assistant
    binding_form = form(aid, package, section)
    reply = web.post(
        root(pid) + "/bindings",
        json=binding_form,
        headers=_headers(grant, current(web, pid, aid, grant)["selection_version"], "explain-binding"),
    )
    assert reply.status_code == 200, reply.text
    binding = saved_binding(web, pid, aid, grant)
    lecture = "先打开设置，再核对已选范围。[1]"
    calls = []

    def model(config, payload):
        request = json.loads(payload["input"][1]["content"])
        calls.append(request)
        assert [row["revision_id"] for row in request["chapters"]] == [binding["sections"][0]["revision_id"]]
        output = test_assistant.response(request["chapters"][0]["revision_id"])
        answer = json.loads(output["output"][0]["content"][0]["text"])
        answer["explanation"] = lecture
        output["output"][0]["content"][0]["text"] = json.dumps(answer)
        return output

    monkeypatch.setattr(ai_gateway, "request_model", model)
    path = root(pid) + "/explanation-batches"
    selection_version = current(web, pid, aid, grant)["selection_version"]
    payload = {"analysis_set_id": aid, "binding_ids": [binding["id"], binding["id"]]}

    def start(key):
        response = web.post(path, json=payload, headers=_headers(grant, f'"{selection_version}"', key))
        assert response.status_code == 202, response.text
        return response.json()["data"]

    def latest():
        response = web.get(path + "/latest", params={"analysis_set_id": aid}, headers=_headers(grant, 0, "read"))
        assert response.status_code == 200, response.text
        return response.json()["data"]

    assert latest() is None
    batch = start("lecture")
    assert start("lecture")["job_id"] == batch["job_id"] and batch["total"] == 1
    service.process_job(batch["job_id"])
    status = latest()
    assert status["state"] == "succeeded", service.get_job(owner, batch["job_id"])
    assert (status["processed"], status["saved"], status["reused"], status["failed"]) == (1, 1, 0, 0)
    assert len(calls) == 1 and saved_binding(web, pid, aid, grant) == binding
    details = web.get(f"{path}/{batch['job_id']}", headers=_headers(grant, 0, "lecture-detail"))
    assert details.status_code == 200, details.text
    recorded = details.json()["data"]
    assert recorded["saved"] == 1 and recorded["reused"] == recorded["failed"] == 0
    assert recorded["items"] == [{
        "item_id": binding["id"], "label": binding["target"]["label"], "status": "saved"
    }]

    # A separate API call can read directly from durable storage.
    response = web.post(root(pid) + "/explain", json=body, headers=_headers(grant, 0, "read-lecture"))
    assert response.status_code == 200, response.text
    answer = response.json()["data"]
    assert answer["explanation"] == lecture and answer["cached"] and not answer["saved"]
    service.process_job(start("second-lecture")["job_id"])
    assert latest()["reused"] == 1 and len(calls) == 1

    manager = MaterialService(service)
    release = manager.checkpoint(owner, pid, aid, "带讲解的成品", uid())
    monkeypatch.setattr(VectorRag, "export_index", lambda *args, **kwargs: {})
    export = service.export(
        owner,
        pid,
        {
            "release_id": release["id"],
            "format": "readonly_html",
            "include_source": True,
        },
        uid(),
    )
    service.process_job(export["id"])
    assert service.get_job(owner, export["id"])["state"] == "succeeded"
    raw, _ = service.download_export(owner, pid, export["id"])
    data = json.loads(
        gzip.decompress(base64.b64decode(BeautifulSoup(raw, "html.parser").select_one("#vks-payload").text))
    )
    found = next(row for row in data["bindings"] if row["target"] == binding["target"])
    assert found["saved_explanation"]["explanation"] == lecture
    assert found["saved_explanation"]["section_ids"] == [binding["sections"][0]["revision_id"]]
    assert found["summary"] == binding["summary"] and len(calls) == 1

    # A narrower export and an export queued before generation cannot inherit it.
    with service.db() as s:
        caps = {"allowed_source": True, "allowed_confidential": True, "allowed_trace": True}
        older, _, _ = projection(service, s, owner, pid, release["id"], caps, explanation_cutoff="2000-01-01T00:00:00Z")
        assert all("saved_explanation" not in row for row in older["bindings"])
        lecture_artifact = s.scalar(
            select(Artifact).where(Artifact.relative_path.startswith("prototype-explanations/"))
        )
        lecture_artifact.metadata_json = {**lecture_artifact.metadata_json, "requires_source_read": True}
        restricted, _, _ = projection(service, s, owner, pid, release["id"], {})
        assert all("saved_explanation" not in row for row in restricted["bindings"])


def test_manager_starts_a_batch_and_recovers_progress_after_reload(assistant, tmp_path, monkeypatch):
    (web, service, _owner, pid, aid, grant, package, section, _), _body, calls = assistant
    binding = web.post(
        root(pid) + "/bindings",
        json=form(aid, package, section),
        headers=_headers(grant, current(web, pid, aid, grant)["selection_version"], "browser-lecture"),
    )
    assert binding.status_code == 200, binding.text
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.add_init_script("localStorage.setItem('vks.studio.auto-associate','off')")
            login(page, url, pid, aid)
            studio_menu_action(page, "知识管理").click()
            start = page.get_by_role("button", name="批量 AI 讲解", exact=True)
            expect(start).to_be_disabled()
            page.get_by_role("checkbox", name="选择关联：Add rule", exact=True).check()
            start.click()
            panel = page.get_by_role("dialog", name="批量 AI 讲解", exact=True)
            expect(panel).to_contain_text("已选 1 项有效关联")
            with page.expect_response(
                lambda response: response.request.method == "POST" and response.url.endswith("/explanation-batches")
            ) as queued:
                panel.get_by_role("button", name="补齐所选讲解", exact=True).click()
            assert queued.value.status == 202
            service.process_job(queued.value.json()["data"]["job_id"])
            expect(panel).to_contain_text("新生成 1 · 已复用 0 · 失败 0")
            panel.get_by_role("button", name="关闭", exact=True).click()
            page.reload()
            page.get_by_role("button", name="讲解进度", exact=True).click()
            expect(panel).to_contain_text("批量讲解已完成")
            assert len(calls) == 1
        finally:
            browser.close()


def test_opt_in_single_explanation_is_reused_across_a_saved_version(assistant):
    (web, service, owner, pid, aid, grant, package, section, _), body, calls = assistant
    reply = web.post(
        root(pid) + "/bindings", json=form(aid, package, section),
        headers=_headers(grant, current(web, pid, aid, grant)["selection_version"], "sync-binding"),
    )
    assert reply.status_code == 200, reply.text
    first = saved_binding(web, pid, aid, grant)
    response = web.post(
        root(pid) + "/explain", json=body,
        headers={**_headers(grant, 0, "sync-one"), "X-VKS-Save-Bound-Explanation": "1"},
    )
    assert response.status_code == 200, response.text
    assert len(calls) == 1
    snapshot = MaterialService(service).checkpoint(owner, pid, aid, "讲解同步基线", "sync-explained-release")
    result = web.post(
        root(pid) + "/explain",
        json={**body, "analysis_set_id": None, "release_id": snapshot["id"]},
        headers=_headers(grant, 0, "reuse-saved"),
    )
    assert result.status_code == 200, result.text
    answer = result.json()["data"]
    assert answer["retrieval"] == "已保存 AI 讲解" and answer["cached"]
    assert len(calls) == 1 and saved_binding(web, pid, aid, grant) == first

    with service.db() as s:
        s.merge(StudioWorkspace(project_id=pid, analysis_set_id=aid))
    service.catalogue_writes = True
    named = VersionService(service).save_workspace(
        owner, pid, {"name": "新版讲解快照", "analysis_set_id": aid}, "named-explanation",
    )
    result = web.post(
        root(pid) + "/explain",
        json={**body, "analysis_set_id": None, "release_id": named["release_id"]},
        headers=_headers(grant, 0, "reuse-named"),
    )
    assert result.status_code == 200, result.text
    fixed = result.json()["data"]
    assert fixed["cached"] and fixed["explanation"] == answer["explanation"]
    assert fixed["sections"] == answer["sections"] and len(calls) == 1


def test_export_keeps_stale_module_separate_and_requires_every_original_source(assistant):
    from vks_api.explanation_batches import binding_reference, store_bound_explanation
    from vks_api.models import Relation

    (web, service, owner, pid, aid, grant, package, section, _), _, _ = assistant
    request = form(aid, package, section)
    request["target"].update(selector="body", label="Synthetic page")
    reply = web.post(root(pid) + "/bindings", json=request,
                     headers=_headers(grant, current(web, pid, aid, grant)["selection_version"], "module"))
    assert reply.status_code == 200, reply.text
    binding = saved_binding(web, pid, aid, grant)
    ref = binding_reference(binding)
    answer = {"section_ids": ref["section_ids"], "explanation": "历史操作说明。[1]"}
    with service.db() as s:
        assert store_bound_explanation(service, s, owner, pid, ref, answer)
        s.get(Relation, binding["id"]).validity_status = "stale"
    manager = MaterialService(service)
    caps = {"allowed_source": True, "allowed_confidential": True, "allowed_trace": True}
    release = manager.checkpoint(owner, pid, aid, "资料已更新", uid())
    with service.db() as s:
        data, _, _ = projection(service, s, owner, pid, release["id"], caps)
        assert not data["bindings"]
        assert data["reference_bindings"][0]["historical_explanation"] == answer
        older, _, _ = projection(service, s, owner, pid, release["id"], caps, explanation_cutoff="2000-01-01T00:00:00Z")
        assert "historical_explanation" not in older["reference_bindings"][0]
        citation = s.scalar(select(Relation).where(
            Relation.analysis_set_id == aid, Relation.from_revision_id == ref["point_revision_id"],
            Relation.relation_type == "supported_by_section",
        ))
        citation.excluded = True
    release = manager.checkpoint(owner, pid, aid, "已移除依据", uid())
    with service.db() as s:
        data, _, _ = projection(service, s, owner, pid, release["id"], caps)
        assert not data.get("reference_bindings")


@pytest.mark.parametrize("blocked", [False, True])
def test_watch_fills_explanation_without_replacing_manual_binding(direct_lecture, blocked):
    from vks_api.jobs import execute_job
    (web, service, _owner, pid, aid, grant, package, section, _), _body, calls = direct_lecture
    result = web.post(root(pid) + "/bindings", json=form(aid, package, section),
                      headers=_headers(grant, current(web, pid, aid, grant)["selection_version"], "watch-bind"))
    assert result.status_code == 200
    before = saved_binding(web, pid, aid, grant)
    url = f"/api/v4/projects/{pid}/knowledge/autopilot"
    response = web.post(url, json={"operation":"enable","analysis_set_id":aid,"expected_version":0},
                        headers=_headers(grant,0,"watch-enable"))
    assert response.is_success, response.text
    if blocked:
        from vks_api.knowledge_maintenance import dispatch_events
        from vks_api.knowledge_maintenance_models import KnowledgeMaintenanceRun

        with service.db() as s:
            policy = s.scalar(select(ai_gateway.ModelPolicy).filter_by(project_id=pid))
            policy.settings = {**policy.settings, "allow_external": False}
    first = response.json()["data"]["recent"][0]
    execute_job(service, first["job_id"])
    if blocked:
        with service.db() as s:
            checkpoint = s.get(KnowledgeMaintenanceRun, first["run_id"]).checkpoint_json
            assert checkpoint["waiting_for_model"] and not checkpoint.get("model_calls") and not calls
            policy = s.scalar(select(ai_gateway.ModelPolicy).filter_by(project_id=pid))
            policy.settings = {**policy.settings, "allow_external": True}
        service._next_watch_check = 0
        dispatch_events(service)
        with service.db() as s:
            resumed = s.scalars(select(KnowledgeMaintenanceRun).where(KnowledgeMaintenanceRun.id != first["run_id"])).one()
            job_id = resumed.job_id
        execute_job(service, job_id)
    run = web.get(url, params={"analysis_set_id":aid}, headers=_headers(grant,0,"read-watch")).json()["data"]["recent"][0]
    assert run["release_id"] and any(s["action"]=="save_explanation" for s in run["steps"]), run
    assert saved_binding(web,pid,aid,grant) == before and len(calls)==1


@pytest.mark.parametrize("cited", [True, False, "corrected"])
def test_watch_refreshes_only_model_owned_stale_anchor(direct_lecture, monkeypatch, cited):
    from vks_api.jobs import execute_job
    from vks_api.models import Relation

    (web, service, _owner, pid, aid, grant, _package, _section, _), body, _calls = direct_lecture
    body["context"]["page_title"] = "新增校验"
    link = web.post(root(pid) + "/assist", json=body, headers=_headers(grant, 0, "infer")).json()["data"]
    with service.db() as s:
        edge = s.get(Relation, link["binding_id"])
        edge.validity_status = "stale"
    patches = []
    if cited:
        original = ai_gateway.request_model

        def with_reference(config, payload):
            result = original(config, payload)
            content = result["output"][0]["content"][0]
            answer = json.loads(content["text"])
            if cited == "corrected" and "sections" in payload["text"]["format"]["schema"]["properties"]:
                patches.append(json.loads(payload["input"][1]["content"]))
                answer = {"sections": {"s1": "@1 [1]"}, "confidence": 0.91}
            elif cited is True:
                answer["explanation"] = "@1 [1]"
            content["text"] = json.dumps(answer)
            return result

        monkeypatch.setattr(ai_gateway, "request_model", with_reference)
    url = f"/api/v4/projects/{pid}/knowledge/autopilot"
    response = web.post(url, json={"operation":"enable","analysis_set_id":aid,"expected_version":0},
                        headers=_headers(grant,0,"watch-enable"))
    execute_job(service, response.json()["data"]["recent"][0]["job_id"])
    run = web.get(url, params={"analysis_set_id":aid}, headers=_headers(grant,0,"read-watch")).json()["data"]["recent"][0]
    if not cited:
        assert not run["release_id"] and any(x.get("code") == "MISSING_CITATIONS" for x in run["steps"])
        assert saved_binding(web,pid,aid,grant)["validity_status"] == "stale"
        return
    if cited == "corrected":
        assert len(patches) == 1 and len(patches[0]["chapters"]) == 1
        assert "唯一编码" in saved_binding(web, pid, aid, grant)["summary"]
    assert run["release_id"] and any(s["action"]=="refresh_binding" for s in run["steps"]), run
    assert saved_binding(web,pid,aid,grant)["validity_status"]=="valid"


def test_snapshot_lecture_requires_exact_sources_and_keeps_answer_numbering(assistant):
    from vks_api.explanation_batches import binding_reference, saved_explanations, store_bound_explanation

    (web, service, owner, pid, aid, grant, package, section, _), _, calls = assistant
    request = form(aid, package, section)
    sources = [row["entity_revision_id"] for row in service.workspace(owner, pid, aid)["entities"]
               if row["type"] == "section"][:2]
    assert len(sources) == 2
    request["section_revision_ids"] = sources
    reply = web.post(root(pid) + "/bindings", json=request,
                     headers=_headers(grant, current(web, pid, aid, grant)["selection_version"], uid()))
    assert reply.status_code == 200, reply.text
    ref = binding_reference(saved_binding(web, pid, aid, grant))
    reversed_ref = {**ref, "section_ids": ref["section_ids"][::-1]}
    answer = {"section_ids": reversed_ref["section_ids"], "explanation": "先核对范围。[1] 再确认。[2]"}
    caps = {"allowed_source": True, "allowed_confidential": True, "allowed_trace": True}
    with service.db() as s:
        assert store_bound_explanation(service, s, owner, pid, reversed_ref, answer)
    release = MaterialService(service).checkpoint(owner, pid, aid, "引用顺序", uid())
    with service.db() as s:
        assert not saved_explanations(service, s, pid, [ref], caps)
        for changed in (sources[:1], sources[:1] * 2, [sources[0], uid()]):
            assert not saved_explanations(service, s, pid, [{**ref, "section_ids": changed}], caps, unordered=True)
        data, _, _ = projection(service, s, owner, pid, release["id"], caps)
        assert data["bindings"][0]["saved_explanation"] == answer
    assert not calls


@pytest.mark.parametrize("operation", ["check", "enable"])
def test_one_command_groups_followups_and_keeps_mode(direct_lecture, operation):
    from time import sleep

    from vks_api.jobs import execute_job
    from vks_api.knowledge_maintenance import dispatch_events

    (web, service, _, pid, aid, grant, package, section, _), _, calls = direct_lecture
    url = f"/api/v4/projects/{pid}/knowledge/autopilot"
    bind = web.post(root(pid) + "/bindings", json=form(aid, package, section),
                    headers=_headers(grant, current(web, pid, aid, grant)["selection_version"], "bind-group"))
    assert bind.is_success
    params = {"analysis_set_id": aid, "compact": True, "grouped": True}

    def read(**more):
        result = web.get(url, params={**params, **more}, headers=_headers(grant, 0, "history"))
        assert result.is_success, result.text
        return result.json()["data"]

    started = web.post(url, json={"operation": operation, "analysis_set_id": aid, "expected_version": 0},
                       headers=_headers(grant, 0, "one-sweep")).json()["data"]["recent"][0]
    execute_job(service, started["job_id"])
    sleep(1.1)
    dispatch_events(service)
    status = read()
    assert status["enabled"] == (operation == "enable")
    task, = status["recent"]
    assert task["task"]["id"] == started["run_id"] and task["task"]["count"] == 2
    execute_job(service, task["job_id"])
    history = read(task_id=started["run_id"])["recent"]
    assert [x["event_kind"] for x in history] == ["ai_continue", "manual"]
    assert len(calls) == 1 and read()["recent"][0]["task"]["totals"]["save_explanation"] == 1


@pytest.mark.parametrize("width", [1, 3])
def test_one_shot_restarts_between_batches_and_saves_once(assistant, monkeypatch, width):
    from threading import Barrier

    from vks_api import knowledge_prototype_review

    monkeypatch.setattr(knowledge_prototype_review, "host_request_ceiling", lambda: width)
    barrier = Barrier(width, timeout=8)
    model = ai_gateway.request_model

    def concurrent(config, body):
        if len(calls) < width:
            barrier.wait()
        return model(config, body)

    monkeypatch.setattr(ai_gateway, "request_model", concurrent)
    from time import sleep

    from vks_api.jobs import run_pending
    from vks_api.service import Service

    (web, service, _, pid, aid, grant, package, section, _), _, calls = assistant
    url = f"/api/v4/projects/{pid}/knowledge/autopilot"
    total = 3 if width == 1 else 4
    for i in range(total):
        body = form(aid, package, section)
        body["target"].update(selector=f"#button{i}", label=f"Control {i}")
        body["point"]["title"] = f"Control {i}"
        bind = web.post(root(pid) + "/bindings", json=body, headers=_headers(
            grant, current(web, pid, aid, grant)["selection_version"], f"bind-restart-{i}"))
        assert bind.is_success
    response = web.post(url, json={"operation": "check", "analysis_set_id": aid, "expected_version": 0},
                        headers=_headers(grant, 0, "restart"))
    assert response.is_success
    run_pending(service, run_pipeline=False)
    assert len(calls) == width
    worker = Service(service.data_dir, str(service.engine.url))
    try:
        for _ in range(3):
            sleep(1.1)
            run_pending(worker, run_pipeline=False)
    finally:
        worker.engine.dispose()
    result = web.get(url, params={"analysis_set_id": aid, "compact": True, "grouped": True},
                     headers=_headers(grant, 0, "read-restart")).json()["data"]
    assert not result["enabled"] and len(calls) == total
    task, = result["recent"]
    assert task["state"] == "completed" and task["task"]["count"] == (4 if width == 1 else 3)
    totals = task["task"]["totals"]
    assert totals["checked_bindings"] >= total
    assert totals["remaining_lectures"] == 0
    assert totals["lecture_tokens"] == 150 * total and not totals.get("unsaved_tokens")
    assert totals["save_explanation"] == totals["lectures"] == total and totals["save_snapshot"] == 1


def test_maintenance_throttle_then_stop_one_shot(direct_lecture, monkeypatch):
    from vks_api.jobs import execute_job
    from vks_api.knowledge_maintenance_models import KnowledgeMaintenanceRun
    from vks_api.models import KnowledgeOriginEvent
    from vks_api.service import DomainError

    (web, service, _, pid, aid, grant, package, section, _), _, _ = direct_lecture
    url = f"/api/v4/projects/{pid}/knowledge/autopilot"
    bind = web.post(root(pid) + "/bindings", json=form(aid, package, section),
                    headers=_headers(grant, current(web, pid, aid, grant)["selection_version"], "bind-throttle"))
    assert bind.is_success

    def throttle(*args, **kwargs):
        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "busy", 503, details={"upstream_status": 429}, retryable=True)

    monkeypatch.setattr(ai_gateway, "request_model", throttle)
    started = web.post(url, json={"operation": "check", "analysis_set_id": aid, "expected_version": 0},
                       headers=_headers(grant, 0, "throttle")).json()["data"]
    first = started["recent"][0]
    execute_job(service, first["job_id"])
    with service.db() as s:
        state = s.get(KnowledgeMaintenanceRun, first["run_id"]).checkpoint_json
        assert state["retry_attempt"] == 1 and state["prototype_tried"] == []
        assert s.get(KnowledgeOriginEvent, state["continuation"]).created_at > future(8)
    stopped = web.post(url + "?grouped=true", json={
        "operation": "pause", "analysis_set_id": aid, "expected_version": started["version"],
    }, headers=_headers(grant, 0, "stop-check")).json()["data"]
    assert not stopped["enabled"] and stopped["recent"][0]["state"] == "cancelled"


def test_pointer_reorder_keeps_lecture_and_its_own_citation_numbers(assistant):
    from vks_api.explanation_batches import binding_reference, readable_capabilities, saved_explanations
    from vks_api.models import Revision
    from vks_api.navigation_repair import carry_pointer_answer

    (web, service, owner, pid, aid, grant, package, section, _), _, calls = assistant
    request = form(aid, package, section)
    request["section_revision_ids"] = [
        row["entity_revision_id"] for row in service.workspace(owner, pid, aid)["entities"] if row["type"] == "section"
    ][:2]
    reply = web.post(root(pid) + "/bindings", json=request,
                     headers=_headers(grant, current(web, pid, aid, grant)["selection_version"], uid()))
    assert reply.is_success
    ref = binding_reference(saved_binding(web, pid, aid, grant))
    previous = {**ref, "section_ids": ref["section_ids"][::-1]}
    assert len(previous["section_ids"]) == 2
    answer = {"section_ids": previous["section_ids"], "explanation": "先核对位置。[1] 再确认范围。[2]"}
    with service.db() as s:
        point = s.get(Revision, ref["point_revision_id"])
        caps = readable_capabilities(service, s, owner, pid)
        with pytest.raises(ValueError):
            carry_pointer_answer(service, s, owner, pid, {**previous, "section_ids": [uid()]}, point, answer)
        assert carry_pointer_answer(service, s, owner, pid, previous, point, answer)
        s.flush()
        assert saved_explanations(service, s, pid, [ref], caps)[ref["id"]][1] == answer
    assert not calls


@pytest.mark.parametrize("batch_first", [True, False])
def test_batch_and_watch_share_one_bound_generation(direct_lecture, monkeypatch, batch_first):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from vks_api import maintenance_targets
    from vks_api.jobs import execute_job
    from vks_api.knowledge_maintenance_models import KnowledgeMaintenanceRun

    (web, service, _, pid, aid, grant, package, section, _), _, calls = direct_lecture
    reply = web.post(root(pid) + "/bindings", json=form(aid, package, section),
                     headers=_headers(grant, current(web, pid, aid, grant)["selection_version"], uid()))
    assert reply.is_success
    binding = saved_binding(web, pid, aid, grant)
    version = current(web, pid, aid, grant)["selection_version"]
    batch = web.post(root(pid) + "/explanation-batches", json={"analysis_set_id": aid, "binding_ids": [binding["id"]]},
                     headers=_headers(grant, f'"{version}"', uid())).json()["data"]
    run = web.post(f"/api/v4/projects/{pid}/knowledge/autopilot",
                   json={"operation": "enable", "analysis_set_id": aid, "expected_version": 0},
                   headers=_headers(grant, 0, uid())).json()["data"]["recent"][0]
    model = ai_gateway.request_model
    lock = maintenance_targets.control_lock
    started, competing = Event(), Event()

    def wait_for_watch(*args, **kwargs):
        started.set()
        assert competing.wait(10)
        return model(*args, **kwargs)

    def entered(*args):
        if started.is_set():
            if not batch_first:
                from vks_api.explanation_batches import ASSOCIATION_PRESSURE
                assert not ASSOCIATION_PRESSURE.active
            competing.set()
        return lock(*args)

    monkeypatch.setattr(ai_gateway, "request_model", wait_for_watch)
    monkeypatch.setattr(maintenance_targets, "control_lock", entered)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = (batch, run) if batch_first else (run, batch)
        future = pool.submit(execute_job, service, first["job_id"])
        assert started.wait(10)
        execute_job(service, second["job_id"])
        future.result()
    assert len(calls) == 1
    assert saved_binding(web, pid, aid, grant) == binding
    with service.db() as s:
        checkpoint = s.get(KnowledgeMaintenanceRun, run["run_id"]).checkpoint_json
        assert checkpoint.get("model_calls", 0) == int(not batch_first), checkpoint
        assert bool(checkpoint.get("release_id")) != batch_first
        from vks_api.models import Job

        status = s.get(Job, batch["job_id"])
        assert status.state == "succeeded", status.error_json
        assert status.result_json["items"][binding["id"]] == ("saved" if batch_first else "reused")


def test_compatible_new_statement_expands_model_binding_and_lecture(assistant, monkeypatch):
    from vks_api.association_inference import response_for
    from vks_api.jobs import execute_job
    from vks_api.knowledge_maintenance import dispatch_events
    from vks_api.knowledge_maintenance_models import KnowledgeMaintenanceRun
    from vks_api.models import Job, KnowledgeOriginEvent, now

    from tests.documents.test_reference_core import install

    (web, service, owner, pid, aid, grant, _, _, _), body, _ = assistant
    ws = service, owner, pid, aid, MaterialService(service)
    base, extra = "押金必须在离场后七日内退款。", "押金退款必须原路退回至支付账户。"
    from tests.interactive.test_materials import activate, stage

    package = stage(service, owner, ws[-1], pid, aid, "prototype", '<title>退款</title><button id="add">押金退款规则</button>')
    activate(service, owner, ws[-1], pid, aid, [package])
    body.update(package_id=package["artifact_id"], target={**body["target"], "route": "/", "frame_path": [], "label": "押金退款规则"})
    install(ws, {"policy.md": "# 支付说明\n\n## 押金退款规则\n\n" + base})
    calls = []

    def model(config, payload):
        request = json.loads(payload["input"][1]["content"])
        if "gaps" in request:
            calls.append("compare")
            return response_for({"decisions": [{"key": "q1", "answerability": "answerable", "reason": "互补",
                                 "quotes": [base, extra]}]}, config["protocol"], (32, 32), ())
        ids = [row["revision_id"] for row in request["chapters"] if "押金退款规则" in str(row)]
        assert ids
        calls.append(len(ids))
        answer = test_assistant.response(ids[0])
        content = answer["output"][0]["content"][0]
        result = json.loads(content["text"])
        result.update(section_revision_ids=ids, explanation="退款期限见 [1]。" + ("原路退款见 [2]。" if len(ids) == 2 else ""))
        if "writing_instruction" in request and len(request.get("citation_plan", [])) == 2:
            planned = [row["revision_id"] for row in request["citation_plan"]]
            assert set(planned) == set(ids)
            result.update(section_revision_ids=planned, explanation={"s1": "@1 [1]", "s2": "@1 [2]"})
        content["text"] = json.dumps(result)
        return answer

    monkeypatch.setattr(ai_gateway, "request_model", model)
    reply = web.post(root(pid) + "/assist", json=body, headers=_headers(grant, 0, uid()))
    assert reply.is_success and reply.json()["data"]["saved"], reply.text
    run = web.post(f"/api/v4/projects/{pid}/knowledge/autopilot",
                   json={"operation": "enable", "analysis_set_id": aid, "expected_version": 0},
                   headers=_headers(grant, 0, uid())).json()["data"]["recent"][0]
    execute_job(service, run["job_id"])
    assert calls == [1, 1], calls
    install(ws, {"supplement.md": "# 财务说明\n\n## 押金退款规则\n\n" + extra})
    for _ in range(6):
        with service.db() as s:
            for event in s.scalars(select(KnowledgeOriginEvent).filter_by(kind="ai_continue", processed=False)):
                event.created_at = now()
        dispatch_events(service)
        with service.db() as s:
            jobs = list(s.scalars(select(Job.id).filter_by(kind="knowledge_maintenance_run", state="queued")))
        if not jobs:
            break
        for jid in jobs:
            execute_job(service, jid)
    with service.db() as s:
        history = [(row.checkpoint_json.get("steps"), s.get(Job, row.job_id).error_json)
                   for row in s.scalars(select(KnowledgeMaintenanceRun))]
    assert calls == [1, 1, "compare", 2, 2], (calls, history)
    assert len(saved_binding(web, pid, aid, grant)["sections"]) == 2
    assert any(step["action"] == "save_explanation" for steps, _ in history[1:] for step in steps)


def test_review_missing_evidence_is_scoped_and_repeatable(assistant, monkeypatch):
    from tests.interactive.test_materials import activate, stage

    (web, service, owner, pid, aid, grant, package, section, raw), body, calls = assistant
    manager = MaterialService(service)
    manager.open(owner, pid, aid)
    old = next(row for row in manager.library(owner, pid, aid)["packages"] if row["kind"] == "prototype")
    replacement = stage(service, owner, manager, pid, aid, "prototype", raw + b"<p>Version two</p>", old["id"])
    activate(service, owner, manager, pid, aid, [replacement])
    package = body["package_id"] = replacement["artifact_id"]
    initial = current(web, pid, aid, grant)["selection_version"]
    assert web.post(root(pid) + "/bindings", json=form(aid, package, section),
                    headers=_headers(grant, initial, "bind")).status_code == 200
    binding = saved_binding(web, pid, aid, grant)
    version = current(web, pid, aid, grant)["selection_version"]
    url = root(pid) + "/explanation-batches/renew-evidence"
    request = {"analysis_set_id": aid, "binding_ids": [binding["id"]]}

    def review(key, v=version, token=grant):
        return web.post(url, json=request, headers=_headers(token, v, key))

    for capability in ("source:import", "knowledge:edit"):
        limited = service.create_token(owner, pid, {"name": "limited", "scopes": ["knowledge:read", capability]})
        assert review("limited", token=limited).status_code == 403
    assert review("stale", version - 1).status_code == 409
    assert saved_binding(web, pid, aid, grant) == binding
    # A failed attachment must roll back internal evidence in the same transaction.
    before = manager.library(owner, pid, aid)["packages"]
    with monkeypatch.context() as patch:
        patch.setattr("vks_api.explanation_review.attach_supplements", lambda *args: 0)
        assert review("interrupted").status_code == 412
    assert current(web, pid, aid, grant)["selection_version"] == version
    assert saved_binding(web, pid, aid, grant) == binding
    reply = review("renew")
    assert reply.status_code == 200, reply.text
    data = reply.json()["data"]
    assert data["added"] == 1 and not data["documents"]
    assert manager.library(owner, pid, aid)["packages"] == before
    assert review("renew").json()["data"] == data
    assert review("again", data["selection_version"]).json()["data"]["added"] == 0
    renewed = saved_binding(web, pid, aid, grant)
    assert len(renewed["sections"]) == 2 and binding["sections"][0] in renewed["sections"]
    for field in ("id", "target", "origin", "point_revision_id", "summary", "title", "validity_status"):
        assert renewed[field] == binding[field]
    assert not calls

    def model(config, payload):
        request = json.loads(payload["input"][1]["content"])
        plan = request["citation_plan"]
        ids = [plan["control"], *plan["business"]]
        assert ids == [row["revision_id"] for row in request["chapters"]]
        calls.append(ids)
        result = test_assistant.response(ids[0])
        message = result["output"][0]["content"][0]
        message["text"] = json.dumps({
            **json.loads(message["text"]), "section_revision_ids": ids if len(calls) > 1 else ids[::-1],
            "explanation": "定位 Add 按钮。[1]\n\n核对手册条件。[2]",
        })
        return result

    monkeypatch.setattr(ai_gateway, "request_model", model)
    for index in range(3):
        reply = web.post(root(pid) + "/explain", json=body, headers={
            **_headers(grant, 0, f"explain-{index}"), "X-VKS-Save-Bound-Explanation": "verify",
        })
        assert reply.status_code == 200, reply.text
        assert (reply.json()["data"]["retrieval"] == "已保存 AI 讲解") == (index > 0)
    assert len(calls) == 2
    assert [row["revision_id"] for row in reply.json()["data"]["sections"]] == calls[-1]
    assert saved_binding(web, pid, aid, grant) == renewed

    # Removing the independent citation leaves a valid static-only target.
    # The two-source answer cannot be reused and the batch must still finish.
    from vks_api.models import Analysis, Relation

    proof_id, business_id = calls[-1]
    with service.db() as s:
        edge = s.scalars(select(Relation).filter_by(
            analysis_set_id=aid, from_revision_id=renewed["point_revision_id"],
            to_revision_id=business_id, relation_type="supported_by_section",
        )).one()
        edge.excluded = True
        s.get(Analysis, aid).selection_version += 1

    def static_only(config, payload):
        prompt = json.loads(payload["input"][1]["content"])
        assert prompt["citation_plan"] == {"control": proof_id, "business": []}
        assert "[2]" not in prompt["context"]["section_title"]
        assert [row["revision_id"] for row in prompt["chapters"]] == [proof_id]
        result = test_assistant.response(proof_id)
        message = result["output"][0]["content"][0]
        message["text"] = json.dumps({**json.loads(message["text"]), "explanation": "核对 Add 按钮。[1]"})
        return result

    monkeypatch.setattr(ai_gateway, "request_model", static_only)
    batch = web.post(root(pid) + "/explanation-batches", json=request,
                     headers=_headers(grant, current(web, pid, aid, grant)["selection_version"], "static-only"))
    assert batch.status_code == 202, batch.text
    jid = batch.json()["data"]["job_id"]
    service.process_job(jid)
    assert service.get_job(owner, jid)["state"] == "succeeded"
    reply = web.post(root(pid) + "/explain", json=body, headers=_headers(grant, 0, "read-static"))
    answer = reply.json()["data"]
    assert answer["retrieval"] == "已保存 AI 讲解"
    assert [c["revision_id"] for c in answer["sections"]] == [proof_id]


def test_watch_renews_independent_targets_and_defers_foreground(assistant, monkeypatch):
    from threading import Barrier

    from vks_api.bulk_association import target_id
    from vks_api.jobs import execute_job
    from vks_api.knowledge_maintenance_models import KnowledgeMaintenanceRun
    from vks_api.models import Relation
    from vks_api.preview_coordination import foreground

    (web, service, _, pid, aid, grant, package, _, _), body, calls = assistant
    body["context"]["page_title"] = "新增校验"
    targets = [{**body["target"], "selector": f"#test{i}", "label": f"Control {i}"} for i in range(3)]
    ids = []
    for target in targets:
        result = web.post(root(pid) + "/assist", json={**body, "target": target}, headers=_headers(grant, 0, uid()))
        ids.append(result.json()["data"]["binding_id"])
    with service.db() as s:
        for rid in ids:
            s.get(Relation, rid).validity_status = "stale"

    original = ai_gateway.request_model
    barrier = Barrier(2, timeout=8)

    def cited(config, payload):
        barrier.wait()
        reply = original(config, payload)
        content = reply["output"][0]["content"][0]
        answer = json.loads(content["text"])
        answer["explanation"] = "@1 [1]"
        content["text"] = json.dumps(answer)
        return reply

    monkeypatch.setattr(ai_gateway, "request_model", cited)
    url = f"/api/v4/projects/{pid}/knowledge/autopilot"
    task = web.post(url, json={"operation": "check", "analysis_set_id": aid, "expected_version": 0},
                    headers=_headers(grant, 0, uid())).json()["data"]["recent"][0]
    with foreground(service, pid, aid, [target_id(package, targets[0])]):
        execute_job(service, task["job_id"])
    with service.db() as s:
        cp = s.get(KnowledgeMaintenanceRun, task["run_id"]).checkpoint_json
        assert cp["model_calls"] == 2 and len(calls) == 5, cp
        assert [s.get(Relation, rid).validity_status for rid in ids] == ["stale", "valid", "valid"], cp
        assert cp["continuation"] and not cp["prototype_tried"]
        assert [row["action"] for row in cp["steps"]].count("refresh_binding") == 2


def test_busy_autopilot_resumes_without_spending_a_model_claim(direct_lecture):
    from vks_api.bulk_association import target_id
    from vks_api.jobs import execute_job, run_pending
    from vks_api.knowledge_maintenance_models import KnowledgeMaintenanceRun
    from vks_api.models import KnowledgeOriginEvent
    from vks_api.preview_coordination import foreground

    (web, service, _, pid, aid, grant, package, section, _), _, calls = direct_lecture
    body = form(aid, package, section)
    assert web.post(root(pid) + "/bindings", json=body, headers=_headers(
        grant, current(web, pid, aid, grant)["selection_version"], uid())).is_success
    url = f"/api/v4/projects/{pid}/knowledge/autopilot"
    task = web.post(url, json={"operation": "check", "analysis_set_id": aid, "expected_version": 0},
                    headers=_headers(grant, 0, uid())).json()["data"]["recent"][0]
    with foreground(service, pid, aid, [target_id(package, body["target"])]):
        execute_job(service, task["job_id"])
        with service.db() as s:
            state = s.get(KnowledgeMaintenanceRun, task["run_id"]).checkpoint_json
            assert state["preview_busy"] and not state.get("model_calls") and not calls
            continuation = s.get(KnowledgeOriginEvent, state["continuation"])
            assert continuation.created_at > future(5)
            continuation.created_at = future(0)
    run_pending(service, run_pipeline=False)
    assert len(calls) == 1


def test_maintenance_pipeline_confirms_and_saves_independent_lecture(assistant, monkeypatch):
    from threading import Barrier

    from vks_api.jobs import execute_job
    from vks_api.knowledge_maintenance_models import KnowledgeMaintenanceRun
    from vks_api.models import Relation

    (web, service, _, pid, aid, grant, _, _, _), body, calls = assistant
    body["context"]["page_title"] = "新增校验"
    ids = []
    for index in range(2):
        target = {**body["target"], "selector": f"#action{index}", "label": f"Control {index}"}
        result = web.post(root(pid) + "/assist", json={**body, "target": target}, headers=_headers(grant, 0, uid()))
        ids.append(result.json()["data"]["binding_id"])
    with service.db() as s:
        s.get(Relation, ids[0]).validity_status = "stale"
    barrier = Barrier(2, timeout=8)
    model = ai_gateway.request_model

    def reply(config, payload):
        barrier.wait()
        result = model(config, payload)
        content = result["output"][0]["content"][0]
        answer = json.loads(content["text"])
        answer["explanation"] = "@1 [1]" if "writing_instruction" in json.loads(payload["input"][1]["content"]) else "核对条件。[1]"
        content["text"] = json.dumps(answer)
        return result

    monkeypatch.setattr(ai_gateway, "request_model", reply)
    url = f"/api/v4/projects/{pid}/knowledge/autopilot"
    task = web.post(url, json={"operation": "check", "analysis_set_id": aid, "expected_version": 0},
                    headers=_headers(grant, 0, uid())).json()["data"]["recent"][0]
    execute_job(service, task["job_id"])
    with service.db() as s:
        cp = s.get(KnowledgeMaintenanceRun, task["run_id"]).checkpoint_json
        assert cp["model_calls"] == 2 and len(calls) == 4, cp
        assert cp["totals"]["binding_tokens"] == cp["totals"]["lecture_tokens"] == 150
        assert {row["action"] for row in cp["steps"]} == {"refresh_binding", "save_explanation"}, cp
        assert cp["totals"]["open_bindings"] == 0 and cp["totals"]["open_lectures"] == 1
        assert cp["continuation"] and not cp["prototype_tried"]


def test_completed_renewal_is_not_replayed_after_citation_failure(direct_lecture, monkeypatch):
    from vks_api.interactive_ai import InteractiveAssistant
    from vks_api.jobs import execute_job
    from vks_api.models import Relation
    from vks_api.service import DomainError

    (web, service, _, pid, aid, grant, _, _, _), body, calls = direct_lecture
    body["context"]["page_title"] = "新增校验"
    link = web.post(root(pid) + "/assist", json=body, headers=_headers(grant, 0, uid())).json()["data"]
    with service.db() as s:
        s.get(Relation, link["binding_id"]).validity_status = "stale"
    queries = []
    hybrid = VectorRag.hybrid
    original = InteractiveAssistant.reassociate
    model = ai_gateway.request_model

    def search(engine, *args, **kwargs):
        queries.append(1)
        return hybrid(engine, *args, **kwargs)

    def cited(config, payload):
        result = model(config, payload)
        content = result["output"][0]["content"][0]
        answer = json.loads(content["text"])
        answer["explanation"] = "@1 [1]"
        content["text"] = json.dumps(answer)
        return result

    def correction(engine, actor, project, form, **kwargs):
        result = original(engine, actor, project, form, **kwargs)
        if len(calls) == 2:
            raise DomainError("VKS_INVALID_EVIDENCE", "missing", 422,
                              details={"reason_code": "missing_citations", "positions": [1]})
        return result

    monkeypatch.setattr(VectorRag, "hybrid", search)
    monkeypatch.setattr(ai_gateway, "request_model", cited)
    monkeypatch.setattr(InteractiveAssistant, "reassociate", correction)
    url = f"/api/v4/projects/{pid}/knowledge/autopilot"
    task = web.post(url, json={"operation": "check", "analysis_set_id": aid, "expected_version": 0},
                    headers=_headers(grant, 0, uid())).json()["data"]["recent"][0]
    execute_job(service, task["job_id"])
    assert len(calls) == 2 and len(queries) == 1
    assert saved_binding(web, pid, aid, grant)["validity_status"] == "stale"
    from vks_api.ai_gateway import ModelUsage
    from vks_api.knowledge_maintenance import KnowledgeMaintenanceRun

    with service.db() as s:
        run = s.scalar(select(KnowledgeMaintenanceRun).where(KnowledgeMaintenanceRun.job_id == task["job_id"]))
        [reservations] = run.checkpoint_json["renewal_calls"].values()
        [receipt] = reservations
        assert receipt["stage"] == "renewal" and s.get(ModelUsage, receipt["usage_id"])


@pytest.mark.parametrize("text", [
    "依据不明[99]。",
    "没有任何可追踪的引用。",
    "## 参考资料\n- 第一章 [1]",
    "未说明结果。\n\n~~~\n只在代码中[1]\n~~~",
    "只列链接 [1](https://example.org)",
    "先检查范围。[1] 另见[2]。",
])
def test_watch_does_not_publish_invalid_lecture(direct_lecture, monkeypatch, text):
    from vks_api.explanation_batches import binding_reference, readable_capabilities, saved_explanations
    from vks_api.jobs import execute_job

    (web, service, owner, pid, aid, grant, package, section, _), _, _ = direct_lecture
    request = form(aid, package, section)
    response = web.post(root(pid) + "/bindings", json=request,
                        headers=_headers(grant, current(web, pid, aid, grant)["selection_version"], uid()))
    assert response.is_success
    before = saved_binding(web, pid, aid, grant)
    attempts = []

    def invalid(config, payload):
        source = json.loads(payload["input"][1]["content"])["chapters"][0]
        attempts.append(source["revision_id"])
        return test_assistant.response(source["revision_id"], explanation=text)

    monkeypatch.setattr(ai_gateway, "request_model", invalid)
    url = f"/api/v4/projects/{pid}/knowledge/autopilot"
    started = web.post(url, json={"operation": "check", "analysis_set_id": aid, "expected_version": 0},
                       headers=_headers(grant, 0, uid())).json()["data"]["recent"][0]
    execute_job(service, started["job_id"])
    recent = web.get(url, params={"analysis_set_id": aid}, headers=_headers(grant, 0, uid())).json()["data"]["recent"][0]
    assert attempts == [before["sections"][0]["revision_id"]]
    assert not any(step["action"] == "save_explanation" for step in recent["steps"])
    assert saved_binding(web, pid, aid, grant) == before
    with service.db() as s:
        assert not saved_explanations(service, s, pid, [binding_reference(before)], readable_capabilities(service, s, owner, pid))
        assert not s.scalar(select(Artifact).where(Artifact.relative_path.startswith("prototype-explanations/")))


@pytest.mark.parametrize("text", ["办理条件[1]", "办理条件[1]\n\n## 一、参考资料\n- 业务章[2]",
                                  "办理条件[1]，代码 `[2]`", "办理条件[1]\n\n[2] 业务章",
                                  "办理条件[1]\n\n**参考资料**\n- 第一章 [2]",
                                  "办理条件[1]\n\n### 引用\n- 第一章 [2]",
                                  "办理条件[1]\n\n> [2] 业务章", "办理条件[1]\n\n`代码` [2]",
                                  "办理条件[1]\n\n依据 [2]", "办理条件[1]\n\n示例 [`code`2]"])
def test_lecture_requires_every_selected_chapter_in_prose(text):
    from vks_api.explanation_batches import lecture_citations

    assert not lecture_citations(text, ["first", "second"])
    assert lecture_citations("办理条件[1]，办理步骤[2]。", ["first", "second"])


def test_watch_release_keeps_valid_control_but_not_uncited_module(direct_lecture, monkeypatch):
    from time import sleep

    from vks_api.explanation_batches import binding_reference, readable_capabilities, saved_explanations
    from vks_api.interactive import InteractiveKnowledgeService
    from vks_api.jobs import execute_job
    from vks_api.knowledge_maintenance import dispatch_events

    (web, service, owner, pid, aid, grant, package, section, _), body, _ = direct_lecture
    manual = web.post(root(pid) + "/bindings", json=form(aid, package, section),
                      headers=_headers(grant, current(web, pid, aid, grant)["selection_version"], uid()))
    assert manual.is_success
    body["target"].update(selector="body", label="Synthetic module")
    module = web.post(root(pid) + "/assist", json=body, headers=_headers(grant, 0, uid()))
    assert module.json()["data"]["saved"]
    attempts = []

    def mixed(config, payload):
        request = json.loads(payload["input"][1]["content"])
        selector = request["control"]["selector"]
        attempts.append(selector)
        text = "## 参考资料\n- 第一章 [1]" if selector == "body" else "请核对操作范围。[1]"
        return test_assistant.response(request["chapters"][0]["revision_id"], explanation=text)

    monkeypatch.setattr(ai_gateway, "request_model", mixed)
    url = f"/api/v4/projects/{pid}/knowledge/autopilot"
    started = web.post(url, json={"operation": "check", "analysis_set_id": aid, "expected_version": 0},
                       headers=_headers(grant, 0, uid())).json()["data"]["recent"][0]
    execute_job(service, started["job_id"])
    def latest_run():
        return web.get(url, params={"analysis_set_id": aid}, headers=_headers(grant, 0, uid())).json()["data"]["recent"][0]

    latest = latest_run()
    if not latest["release_id"]:
        sleep(1.1)
        dispatch_events(service)
        followup = latest_run()
        assert followup["job_id"] != started["job_id"]
        execute_job(service, followup["job_id"])
        latest = latest_run()
    assert latest["release_id"] and len(attempts) == 2 and "body" in attempts
    with service.db() as s:
        bindings = InteractiveKnowledgeService(service).bindings(owner, pid, release_id=latest["release_id"], session=s)
        refs = [binding_reference(row) for row in bindings]
        assert len(refs) == 2
        saved = saved_explanations(service, s, pid, refs, readable_capabilities(service, s, owner, pid))
        assert set(saved) == {ref["id"] for ref in refs if ref["target"]["selector"] != "body"}


@pytest.mark.parametrize("uncited", [
    "免审批自动完成退款。",
    "[1] 免审批自动完成退款。",
    "依据：免审批自动完成退款。",
])
def test_lecture_rejects_unsupported_intervening_or_trailing_paragraphs(uncited):
    from vks_api.interactive_ai import ExplanationInput, control_proof_complete

    form = ExplanationInput.model_construct()
    intro = "进入操作页面。[1]\n\n"
    assert not control_proof_complete(form, intro + uncited, ["entry"])
    assert not control_proof_complete(form, "## 操作\n1. 进入操作页面。\n2. 核对页面内容。[1]", ["entry"])
    assert control_proof_complete(form, "## 操作\n1. 进入操作页面。[1]\n2. 核对页面内容。[1]", ["entry"])
    form._control_proof = "entry"
    form._business_proofs = frozenset({"business"})
    outro = "请核对退款条件。[2]"
    assert control_proof_complete(form, intro + outro, ["entry", "business"])
    assert not control_proof_complete(form, intro + uncited + "\n\n" + outro, ["entry", "business"])
    assert not control_proof_complete(form, intro + outro + "\n\n" + uncited, ["entry", "business"])


@pytest.mark.parametrize("prefix", ["\n> ", "\n- ", "\n\n## 参考资料\n", "\n\n**参考资料**\n- "])
def test_lecture_rejects_uncited_blocks_after_a_cited_paragraph(prefix):
    from vks_api.explanation_batches import lecture_citations

    assert not lecture_citations("核对入口。[1]" + prefix + "无需核查即可退款。", ["entry"])
    assert lecture_citations("核对入口。[1]\n\n## 参考资料\n- 第一章 [1]", ["entry"])


@pytest.mark.parametrize("note", [
    "**资料缺口：** 当前入口是否允许修改、修改后的显示范围均未得到明确说明。",
    "**未证实事项：**资料未说明按钮的触发条件，也未提供成功的可见标志；不要仅凭提示文字推断业务已完成。",
])
def test_move_single_trailing_unknown_verbatim(assistant, monkeypatch, note):
    (web, _, _, pid, aid, grant, package, section, _), body, _ = assistant
    request = form(aid, package, section)
    response = web.post(root(pid) + "/bindings", json=request,
                        headers=_headers(grant, current(web, pid, aid, grant)["selection_version"], uid()))
    assert response.is_success
    original = ["页面范围未说明", "条件未说明", "结果未说明"]
    text = "核对入口。[1]"

    def lecture(config, payload):
        assert "只写入 unknowns" in payload["input"][0]["content"]
        source = json.loads(payload["input"][1]["content"])["chapters"][0]
        result = test_assistant.response(source["revision_id"], explanation=text + "\n\n" + note)
        content = result["output"][0]["content"][0]
        content["text"] = json.dumps({**json.loads(content["text"]), "unknowns": original})
        return result

    monkeypatch.setattr(ai_gateway, "request_model", lecture)
    headers = {**_headers(grant, 0, uid()), "X-VKS-Save-Bound-Explanation": "verify"}
    saved = web.post(root(pid) + "/explain", json=body, headers=headers).json()["data"]
    assert saved["cached"] and saved["retrieval"] == "已保存 AI 讲解"
    assert saved["explanation"] == text and saved["unknowns"] == [*original, note]


@pytest.mark.parametrize("count,note", [
    (8, "**资料缺口：** 资料未说明按钮效果。"),
    (0, "**未证实事项：**资料未说明" + "操作" * 250),
    (0, "**资料缺口：** 免审批自动退款。"),
    (0, "**资料缺口：** 资料未说明按钮效果。免审批自动退款。"),
    (0, "**资料缺口：** 资料未说明按钮效果。\n\n免审批自动退款。"),
    (0, "**资料缺口：** 资料未说明按钮效果。[9]"),
    (0, "请核实。\n**资料缺口：** 资料未说明按钮效果。"),
])
def test_never_drop_overflow_or_unsupported_lecture_paragraphs(count, note):
    from vks_api.explanation_batches import lecture_citations, move_lecture_gap
    from vks_api.interactive_ai import SCHEMA

    text = "核对入口。[1]\n\n" + note
    answer = {"explanation": text, "unknowns": ["保留原有缺口"] * count}
    move_lecture_gap(answer, SCHEMA["properties"]["unknowns"])
    assert answer == {"explanation": text, "unknowns": ["保留原有缺口"] * count}
    assert not lecture_citations(text, ["source"])


@pytest.mark.parametrize("before_send", [True, False])
def test_maintenance_returns_only_verified_unsent_renewal_slot(direct_lecture, monkeypatch, before_send):
    from vks_api.interactive_ai import InteractiveAssistant
    from vks_api.jobs import execute_job
    from vks_api.knowledge_maintenance_models import KnowledgeMaintenanceRun
    from vks_api.models import Relation
    from vks_api.service import DomainError

    (web, service, _, pid, aid, grant, _, _, _), body, calls = direct_lecture
    body["context"]["page_title"] = "新增校验"
    link = web.post(root(pid) + "/assist", json=body, headers=_headers(grant, 0, uid())).json()["data"]
    with service.db() as s:
        s.get(Relation, link["binding_id"]).validity_status = "stale"

    def conflict(*args, **kwargs):
        raise DomainError("VKS_VERSION_CONFLICT", "目标已更新", 412, details={"reason_code": "target_changed"})

    if before_send:
        monkeypatch.setattr(InteractiveAssistant, "_unchanged", conflict)
    else:
        monkeypatch.setattr(ai_gateway, "request_model", conflict)
    url = f"/api/v4/projects/{pid}/knowledge/autopilot"
    task = web.post(url, json={"operation": "check", "analysis_set_id": aid, "expected_version": 0},
                    headers=_headers(grant, 0, uid())).json()["data"]["recent"][0]
    execute_job(service, task["job_id"])
    with service.db() as s:
        state = s.get(KnowledgeMaintenanceRun, task["run_id"]).checkpoint_json
        [[reservation]] = state["renewal_calls"].values()
        usage = s.get(ai_gateway.ModelUsage, reservation["usage_id"])
        assert usage.state == ("not_sent" if before_send else "failed")
        assert state["model_calls"] == (0 if before_send else 1)
        assert s.get(Relation, link["binding_id"]).validity_status == "stale"
    assert len(calls) == 1


def test_optional_draft_hint_cannot_seed_ordinary_explanation_cache(assistant, monkeypatch):
    from vks_api import association_drafts
    from vks_api.models import Revision

    (web, _, _, pid, aid, grant, package, section, _), body, calls = assistant
    reply = web.post(
        root(pid) + "/bindings", json=form(aid, package, section),
        headers=_headers(grant, current(web, pid, aid, grant)["selection_version"], "hint-binding"),
    )
    assert reply.status_code == 200, reply.text

    def hint(service, s, actor, pid, config, current, chapter):
        source = s.get(Revision, chapter["revision_id"])
        return source.artifact_id, {**chapter, "bound_passage": 1}

    monkeypatch.setattr(association_drafts, "reading_hint", hint)
    first = web.post(root(pid) + "/explain", json=body, headers=_headers(grant, 0, "hinted"))
    assert first.status_code == 200, first.text
    assert calls[0]["chapters"][0]["bound_passage"] == 1
    monkeypatch.setattr(association_drafts, "reading_hint", lambda *args: None)
    second = web.post(root(pid) + "/explain", json=body, headers=_headers(grant, 0, "unhinted"))
    assert second.status_code == 200, second.text
    assert len(calls) == 2 and "bound_passage" not in calls[-1]["chapters"][0]
