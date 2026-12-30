"""Preview jobs leave bindings unchanged; explicit atomic commit selects drafts."""

from vks_api.ai_gateway import ModelUsage
from vks_api.jobs import execute_job
from vks_api.models import Analysis, Artifact, Job
from vks_api.service import DomainError

from tests.interactive import test_assistant, test_reassociation_preview
from tests.prototype.test_v3_workflow import _headers

workspace = test_assistant.workspace
interactive = test_assistant.interactive
assistant = test_assistant.assistant
root = test_assistant.root


def post(web, pid, grant, path, body):
    headers = _headers(grant, 0, path)
    headers.pop("If-Match", None)
    response = web.post(root(pid) + path, json=body, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def get(web, pid, grant, path, **params):
    response = web.get(root(pid) + path, params=params, headers=_headers(grant, 0, "read"))
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_association_timing_uses_completed_preview_history(assistant):
    (web, service, _owner, pid, _aid, grant, _, _, _), body, calls = assistant
    missing = get(web, pid, grant, "/reassociate/timing")
    assert missing == {"single_seconds": None, "batch_seconds_per_item": None}
    preview = test_reassociation_preview.preview(web, pid, grant, body)
    with service.db() as s:
        artifact = s.get(Artifact, preview["preview_id"])
        usage = s.get(ModelUsage, artifact.metadata_json["model_usage_id"])
        from datetime import datetime, timedelta

        usage.created_at = (datetime.fromisoformat(artifact.created_at) - timedelta(seconds=35)).isoformat()
    assert get(web, pid, grant, "/reassociate/timing") == {
        "single_seconds": 35, "batch_seconds_per_item": None,
    }
    assert len(calls) == 1


def test_batch_preview_regenerate_remove_and_atomic_save(assistant, monkeypatch):
    (web, service, _owner, pid, aid, grant, _, _, _), body, calls = assistant
    other = {**body, "target": {**body["target"], "selector": "#other", "label": "Other"}}
    before = test_reassociation_preview.points(service)
    receipt = post(
        web,
        pid,
        grant,
        "/reassociate/batch-preview",
        {
            "analysis_set_id": aid,
            "instruction": "本轮共同方向",
            "items": [body, other],
            "concurrency": 1,
        },
    )
    pending = get(web, pid, grant, "/reassociate/batch-preview/" + receipt["job_id"])
    assert receipt["total"] == 2 and all(row["status"] == "pending" for row in pending["items"])
    execute_job(service, receipt["job_id"])
    data = get(web, pid, grant, "/reassociate/batch-preview/" + receipt["job_id"], limit=1)
    assert data["state"] == "succeeded" and data["total"] == 2 and data["processed"] == 2
    assert data["next_offset"] == 1 and len(calls) == 2
    assert all(call["writing_instruction"] == "本轮共同方向" for call in calls)
    assert not test_reassociation_preview.bindings(web, pid, aid, grant)
    assert test_reassociation_preview.points(service) == before
    row = data["items"][0]
    assert "explanation" not in row and "sections" not in row and row["can_confirm"]
    detail = get(web, pid, grant, "/reassociate/previews/" + row["preview_id"])
    assert detail["explanation"] and detail["saved"] is False
    replacement = post(web, pid, grant, "/reassociate", {**row["request"], "instruction": "仅重生成第一项"})
    refreshed = get(web, pid, grant, "/reassociate/batch-preview/" + receipt["job_id"])
    assert refreshed["items"][0]["preview_id"] == replacement["preview_id"] != row["preview_id"]
    assert len(calls) == 3
    assert calls[-1]["writing_instruction"] == "仅重生成第一项"
    # Removing a row is local to this request: one ID is committed, the other
    # target remains unlinked and its immutable preview stays readable.
    commit = {"job_id": receipt["job_id"], "preview_ids": [replacement["preview_id"]]}
    saved = post(web, pid, grant, "/reassociate/batch-confirm", commit)
    assert saved["saved"] and saved["count"] == 1 and len(calls) == 3
    assert len(test_reassociation_preview.bindings(web, pid, aid, grant)) == 1
    assert post(web, pid, grant, "/reassociate/batch-confirm", commit) == saved
    assert get(web, pid, grant, "/reassociate/previews/" + refreshed["items"][1]["preview_id"])


def test_batch_confirm_rolls_back_all_on_second_write(assistant, monkeypatch):
    from vks_api.interactive_ai import InteractiveAssistant

    (web, service, _, pid, aid, grant, _, _, _), body, calls = assistant
    receipt = post(
        web,
        pid,
        grant,
        "/reassociate/batch-preview",
        {
            "analysis_set_id": aid,
            "items": [body, {**body, "target": {**body["target"], "selector": "#second"}}],
            "concurrency": 1,
        },
    )
    execute_job(service, receipt["job_id"])
    data = get(web, pid, grant, "/reassociate/batch-preview/" + receipt["job_id"])
    assert data["state"] == "succeeded", data
    Knowledge = type(InteractiveAssistant(service).links)
    original, writes = Knowledge.save, []

    def fail_second(self, *args, **kwargs):
        writes.append(True)
        if len(writes) == 2:
            raise DomainError("VKS_STATE_CONFLICT", "Synthetic conflict", 409)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Knowledge, "save", fail_second)
    response = web.post(
        root(pid) + "/reassociate/batch-confirm",
        json={"job_id": receipt["job_id"], "preview_ids": [r["preview_id"] for r in data["items"]]},
        headers=_headers(grant, 0, "atomic"),
    )
    assert response.status_code == 409, response.text
    assert not test_reassociation_preview.bindings(web, pid, aid, grant) and len(calls) == 2


def test_results_filter_across_pages_and_exclude_only_from_this_view(assistant):
    (web, service, _, pid, aid, grant, _, _, _), body, calls = assistant
    items = [
        {
            **body,
            "target": {**body["target"], "route": f"/billing/{i}", "label": f"功能{i}"},
            "context": {**body["context"], "page_title": "智能计费"},
        }
        for i in range(30)
    ]
    job_id = post(web, pid, grant, "/reassociate/batch-preview", {"analysis_set_id": aid, "items": items})["job_id"]
    with service.db() as s:
        job = s.get(Job, job_id)
        ids = [item["item_id"] for item in job.input_json["items"]]
        job.state = "succeeded"
        job.result_json = {
            "items": {
                ids[26]: {"status": "failed", "error_code": "VKS_MODEL_FAILED"},
                ids[28]: {"status": "failed", "error_code": "VKS_MODEL_FAILED"},
                ids[29]: {"status": "insufficient"},
            }
        }
    path = "/reassociate/batch-preview/" + job_id
    failed = post(web, pid, grant, path + "/results", {"status": "failed", "limit": 1})
    assert (failed["total"], failed["matched_total"], failed["next_offset"]) == (30, 2, 1)
    assert failed["items"][0]["item_id"] == ids[26]
    assert failed["items"][0]["request"]["batch_id"] == job_id
    other = post(web, pid, grant, path + "/results", {"status": "failed", "q": "BILLING/28"})
    assert other["matched_total"] == 1
    assert other["items"][0]["item_id"] == ids[28]
    filtered = post(
        web,
        pid,
        grant,
        path + "/results",
        {
            "status": "insufficient",
            "excluded_item_ids": [ids[29]],
            "insufficient_item_ids": [ids[28]],
        },
    )
    assert filtered["matched_total"] == 1 and filtered["unresolved_total"] == 29
    assert filtered["items"][0]["item_id"] == ids[28]
    assert filtered["items"][0]["status"] == "insufficient" and not filtered["items"][0]["can_confirm"]
    legacy = get(web, pid, grant, path, offset=28)
    assert [item["status"] for item in legacy["items"]] == ["failed", "insufficient"]
    assert "matched_total" not in legacy and not calls

    # A local override on the final target must not hide another page's diagnostic.
    with service.db() as s:
        job = s.get(Job, job_id)
        job.result_json = {"items": {
            ids[0]: {"status": "insufficient", "reason_code": "no_citations"},
            ids[29]: {"status": "insufficient", "reason_code": "low_confidence"},
        }}
    query = {"status": "insufficient", "limit": 1, "insufficient_item_ids": [ids[29]]}
    first = post(web, pid, grant, path + "/results", query)
    assert first["items"][0]["item_id"] == ids[0]
    assert "未返回可核对" in first["items"][0]["error"]["message"]
    last = post(web, pid, grant, path + "/results", {**query, "offset": first["next_offset"]})
    assert last["items"][0]["item_id"] == ids[29] and "error" not in last["items"][0]
    query["insufficient_item_ids"] = [ids[0]]
    first = post(web, pid, grant, path + "/results", query)
    assert "error" not in first["items"][0]


def test_targets_metadata_and_cancelled_job_never_generate(assistant):
    (web, service, _, pid, aid, grant, _, _, _), body, calls = assistant
    targets = get(
        web, pid, grant, "/reassociate/targets", analysis_set_id=aid, module_only="false", mode="missing", limit=1
    )
    assert targets["total"] >= 1 and len(targets["items"]) == 1
    assert set(targets["items"][0]) == {"item_id", "label", "module_label", "state", "request"}
    receipt = post(web, pid, grant, "/reassociate/batch-preview", {"analysis_set_id": aid, "items": [body]})
    with service.db() as s:
        job = s.get(Job, receipt["job_id"])
        job.cancel_requested = True
    execute_job(service, receipt["job_id"])
    data = get(web, pid, grant, "/reassociate/batch-preview/" + receipt["job_id"])
    assert data["state"] == "cancelled" and calls == []
    assert not test_reassociation_preview.bindings(web, pid, aid, grant)


def test_migration_blocks_same_draft_preview_until_stopped(assistant):
    (web, service, owner, pid, aid, grant, _, _, _), body, calls = assistant
    with service.db() as s:
        migration = service._new_job(s, owner, pid, "material_migrate", {"analysis_set_id": aid, "targets": [body]})
        migration.state = "cancelling"
        jid = migration.id
    assert get(web, pid, grant, "/reassociate/status", analysis_set_id=aid) == {"migrating": True}
    with service.db() as s:
        current = s.get(Analysis, aid).selection_version
    assert get(web, pid, grant, "/reassociate/status", analysis_set_id=aid, include_selection=True) == {
        "migrating": True, "selection_version": current,
    }
    headers = _headers(grant, 0, "migration")
    headers.pop("If-Match", None)
    for endpoint, form in [
        ("/reassociate", body),
        ("/explain", {**body, "mode": "explain"}),
        ("/reassociate/batch-preview", {"analysis_set_id": aid, "items": [body]}),
    ]:
        response = web.post(root(pid) + endpoint, json=form, headers=headers)
        assert response.status_code == 409 and "正在迁移资料引用" in response.text
    assert not calls
    with service.db() as s:
        s.get(Job, jid).state = "cancelled"
        service._new_job(
            s, owner, pid, "material_migrate", {"analysis_set_id": "another-draft", "targets": [body]}
        )
        service._new_job(s, owner, pid, "material_migrate", {"analysis_set_id": aid, "targets": []})
    assert get(web, pid, grant, "/reassociate/status", analysis_set_id=aid) == {"migrating": False}
    assert post(web, pid, grant, "/reassociate/batch-preview", {"analysis_set_id": aid, "items": [body]})["total"] == 1


def test_stale_preview_lists_the_conflict_before_model_use(assistant):
    (web, service, _, pid, aid, grant, _, _, _), body, calls = assistant
    receipt = post(web, pid, grant, "/reassociate/batch-preview", {"analysis_set_id": aid, "items": [body]})
    with service.db() as s:
        s.get(Analysis, aid).selection_version += 1
    execute_job(service, receipt["job_id"])
    data = get(web, pid, grant, "/reassociate/batch-preview/" + receipt["job_id"])
    assert data["state"] == "failed" and "重新选择目标" in data["failure_message"] and not calls


def test_recovered_batch_reuses_committed_previews_without_models(assistant):
    (web, service, _, pid, aid, grant, _, _, _), body, calls = assistant
    receipt = post(web, pid, grant, "/reassociate/batch-preview", {"analysis_set_id": aid, "items": [body]})
    execute_job(service, receipt["job_id"])
    first = get(web, pid, grant, "/reassociate/batch-preview/" + receipt["job_id"])
    assert len(calls) == 1 and first["state"] == "succeeded"
    with service.db() as s:
        job = s.get(Job, receipt["job_id"])
        job.state, job.result_json = "failed", {}
    restored = post(web, pid, grant, "/reassociate/batch-preview/" + receipt["job_id"] + "/results", {
        "status": "needs_attention", "excluded_item_ids": [first["items"][0]["item_id"]],
    })
    assert (restored["processed"], restored["total"], restored["unresolved_total"]) == (1, 1, 0)
    assert "已保留" in restored["failure_message"]
    with service.db() as s:
        job = s.get(Job, receipt["job_id"])
        job.state, job.stage = "queued", "RECOVERED"
    execute_job(service, receipt["job_id"])
    second = get(web, pid, grant, "/reassociate/batch-preview/" + receipt["job_id"])
    assert second["items"][0]["preview_id"] == first["items"][0]["preview_id"] and len(calls) == 1


def test_preview_receipt_commits_with_candidate_before_worker_failure(assistant, monkeypatch):
    from vks_api.interactive_ai import InteractiveAssistant
    from vks_api.reassociation_batches import ThreadPoolExecutor

    (web, service, _, pid, aid, grant, _, _, _), body, calls = assistant
    workers = []

    def bounded_pool(*, max_workers, **options):
        workers.append(max_workers)
        return ThreadPoolExecutor(max_workers=max_workers, **options)

    original = InteractiveAssistant.reassociate

    def interrupted(self, *args, **kwargs):
        original(self, *args, **kwargs)
        raise TimeoutError("Synthetic worker interruption after saving a preview")

    monkeypatch.setattr("vks_api.reassociation_batches.ThreadPoolExecutor", bounded_pool)
    monkeypatch.setattr(InteractiveAssistant, "reassociate", interrupted)
    job_id = post(web, pid, grant, "/reassociate/batch-preview", {
        "analysis_set_id": aid, "items": [body], "concurrency": 3,
    })["job_id"]
    execute_job(service, job_id)
    failed = get(web, pid, grant, "/reassociate/batch-preview/" + job_id)
    assert failed["state"] == "failed" and failed["processed"] == 1
    [row] = failed["items"]
    with service.db() as s:
        job = s.get(Job, job_id)
        assert job.result_json["items"][row["item_id"]]["preview_id"] == row["preview_id"]
        assert job.result_json["processed"] == 1
    assert len(calls) == 1 and len(workers) == 1
    assert 1 <= workers[0] <= max(1, service.engine.pool.size() // 2)


def test_preview_list_counts_and_job_results_recheck_input_permissions(assistant):
    (web, service, _, pid, aid, grant, _, section, _), body, calls = assistant
    receipt = post(web, pid, grant, "/reassociate/batch-preview", {"analysis_set_id": aid, "items": [body]})
    execute_job(service, receipt["job_id"])
    data = get(web, pid, grant, "/reassociate/batch-preview/" + receipt["job_id"])
    assert data["total"] == 1 and data["counts"]["generated"] == 1
    from vks_api.models import Revision

    with service.db() as s:
        artifact = s.get(Artifact, s.get(Revision, section["revision_id"]).artifact_id)
        artifact.sensitivity = "confidential"
    hidden = get(web, pid, grant, "/reassociate/batch-preview/" + receipt["job_id"])
    assert hidden["total"] == 0 and hidden["processed"] == 0 and hidden["items"] == []
    assert sum(hidden["counts"].values()) == 0
    from vks_api.reading import ReadingService

    actor = service.authenticate(grant["token"], "token")
    with service.db() as s:
        dto = ReadingService(service).job_dto(s, actor, s.get(Job, receipt["job_id"]))
        assert "result" not in dto and dto["result_refs"] == []
    cancelled = service.cancel_job(actor, receipt["job_id"])
    assert "result" not in cancelled and cancelled["result_refs"] == []
    with service.db() as s:
        s.get(Job, receipt["job_id"]).state = "failed"
    retried = service.retry_job(actor, receipt["job_id"])
    assert "result" not in retried and retried["result_refs"] == []
    with service.db() as s:
        s.get(Job, receipt["job_id"]).state = "failed"
    response = web.post(
        root(pid) + "/reassociate/batch-confirm",
        json={"job_id": receipt["job_id"], "preview_ids": [data["items"][0]["preview_id"]]},
        headers=_headers(grant, 0, "hidden"),
    )
    assert response.status_code == 404 and len(calls) == 1


def test_cancel_during_model_response_discards_candidate_and_keeps_old_binding(assistant, monkeypatch):
    from vks_api import ai_gateway

    (web, service, _, pid, aid, grant, _, _, _), body, calls = assistant
    receipt = post(web, pid, grant, "/reassociate/batch-preview", {"analysis_set_id": aid, "items": [body]})
    original = ai_gateway.request_model

    def cancel_before_return(config, payload):
        answer = original(config, payload)
        with service.db() as s:
            s.get(Job, receipt["job_id"]).cancel_requested = True
        return answer

    monkeypatch.setattr(ai_gateway, "request_model", cancel_before_return)
    execute_job(service, receipt["job_id"])
    result = get(web, pid, grant, "/reassociate/batch-preview/" + receipt["job_id"])
    assert result["state"] == "cancelled" and len(calls) == 1
    assert result["items"][0]["preview_id"] is None
    assert not test_reassociation_preview.bindings(web, pid, aid, grant)


def test_inventory_module_only_preview_uses_exact_targets(assistant):
    (web, _service, _, pid, aid, grant, _, _, _), _, calls = assistant
    targets = get(web, pid, grant, "/reassociate/targets", analysis_set_id=aid)
    assert targets["items"] and all(row["request"]["target"]["selector"] == "body" for row in targets["items"])
    receipt = post(web, pid, grant, "/reassociate/batch-preview", {"analysis_set_id": aid, "module_only": True})
    pending = get(web, pid, grant, "/reassociate/batch-preview/" + receipt["job_id"])
    assert {row["item_id"] for row in pending["items"]} == {row["item_id"] for row in targets["items"]}
    assert calls == []


def test_module_target_search_keeps_exact_identity_and_pagination(assistant):
    (web, _service, _, pid, aid, grant, _, _, _), _, calls = assistant
    targets = get(web, pid, grant, "/reassociate/targets", analysis_set_id=aid)
    first = targets["items"][0]
    matched = get(web, pid, grant, "/reassociate/targets", analysis_set_id=aid, q=first["label"], limit=1)
    assert matched["total"] >= 1 and len(matched["items"]) == 1
    assert matched["items"][0]["request"]["target"]["selector"] == "body"
    assert any(
        row["item_id"] == matched["items"][0]["item_id"] and row["request"] == matched["items"][0]["request"]
        for row in targets["items"]
    )
    assert get(web, pid, grant, "/reassociate/targets", analysis_set_id=aid, q="no-such-module-value")["total"] == 0
    assert calls == []


def test_preview_shares_capacity_with_existing_association_jobs(assistant):
    from vks_api.association_limits import GLOBAL_REQUEST_LIMIT, active_request_slots
    from vks_api.service import future

    (web, service, owner, pid, aid, grant, _, _, _), body, calls = assistant
    receipt = post(web, pid, grant, "/reassociate/batch-preview", {"analysis_set_id": aid, "items": [body]})
    with service.db() as s:
        occupied = service._new_job(s, owner, pid, "associate_all", {"concurrency": 3})
        occupied.state, occupied.lease_until = "running", future(60)
        occupied_id = occupied.id
    execute_job(service, receipt["job_id"])
    with service.db() as s:
        pending = s.get(Job, receipt["job_id"])
        assert pending.state == "queued" and pending.attempt == 0 and calls == []
        assert active_request_slots(s) == GLOBAL_REQUEST_LIMIT
        s.get(Job, occupied_id).state = "succeeded"
    execute_job(service, receipt["job_id"])
    assert len(calls) == 1


def test_insufficient_outcomes_only_use_trusted_diagnostics():
    from vks_api.reassociation_batches import preview_outcome

    untrusted = {"unknowns": ["预览遗漏了原关联的关键细节。任意模型正文"], "confidence": 0}
    no_refs = preview_outcome(untrusted)
    assert no_refs == {"status": "insufficient", "preview_id": None, "reason_code": "no_citations"}
    weak = {**untrusted, "sections": [{"revision_id": "abc"}], "confidence": .68}
    assert preview_outcome(weak)["reason_code"] == "low_confidence"
    warning = preview_outcome({**weak, "_retention_warning": "公式缺失"})
    assert warning == {"status": "insufficient", "preview_id": None, "detail_loss": "公式缺失"}


def test_parallel_edits_keep_only_exact_unmodified_targets(assistant, monkeypatch):
    from vks_api import ai_gateway
    from vks_api.preview_coordination import prioritized

    from tests.interactive import test_knowledge

    (web, service, _, pid, aid, grant, package, section, _), body, calls = assistant
    other = {**body, "target": {**body["target"], "selector": "#other", "label": "Other"}}
    jid = post(web, pid, grant, "/reassociate/batch-preview", {
        "analysis_set_id": aid, "items": [body, other], "concurrency": 1,
    })["job_id"]
    path = "/reassociate/batch-preview/" + jid
    model = ai_gateway.request_model

    def write(selector):
        data = test_knowledge.form(aid, package, section)
        data["target"]["selector"] = selector
        version = test_knowledge.current(web, pid, aid, grant)["selection_version"]
        response = web.post(root(pid) + "/bindings", json=data, headers=_headers(grant, version, selector[1:]))
        assert response.status_code == 200, response.text

    def change_target(config, request):
        assert len(prioritized(service, pid, aid)) == 2
        assert get(web, pid, grant, path)["active_phases"][0]["phase"] == "generating"
        if not calls:
            write("#add")
        return model(config, request)

    monkeypatch.setattr(ai_gateway, "request_model", change_target)
    execute_job(service, jid)
    result = get(web, pid, grant, path)
    assert not prioritized(service, pid, aid) and not result["active_phases"]
    assert result["state"] == "succeeded"
    first, second = result["items"]
    assert first["error"]["code"] == "VKS_VERSION_CONFLICT" and not first["preview_id"]
    assert second["preview_id"] and len(calls) == 2
    write("#independent")
    saved = post(web, pid, grant, "/reassociate/batch-confirm", {"job_id": jid, "preview_ids": [second["preview_id"]]})
    assert saved["saved"] and len(calls) == 2
    assert len(test_reassociation_preview.bindings(web, pid, aid, grant)) == 3
