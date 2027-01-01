"""Upfront control association is durable, scoped and preserves authored links."""

import json

import pytest
from sqlalchemy import func, select
from vks_api import ai_gateway
from vks_api.ai_gateway import ModelPolicy, PolicyInput
from vks_api.bulk_association import BatchAssociationInput, BulkAssociationService
from vks_api.interactive import InteractiveBinding, InteractiveKnowledgeService
from vks_api.material_parser import inventory_report
from vks_api.models import Artifact, Job, Relation, Revision, uid
from vks_api.service import DomainError

from tests.interactive import test_materials
from tests.interactive.test_assistant import response

materials = test_materials.materials
SOURCE = """<title>收费项</title><button id="add">新增收费项</button>
<label for="name">名称</label><input id="name" value="DO_NOT_SEND_INPUT_VALUE">
<label for="kind">类别</label><select id="kind"><option>不要用选项文本冒充字段名</option></select>
<label for="memo">备注</label><textarea id="memo">DO_NOT_SEND_TEXTAREA_VALUE</textarea>
<table id="fees"><tr><td><button id="edit1">编辑收费项</button></td></tr>
<tr><td><button id="edit2">编辑收费项</button></td></tr></table>"""


def synthetic_response(body, calls=None, *, confidence=0.95):
    """Protocol-aware provider; calls records logical target inferences."""
    def one(data):
        if not data.get("citation_plan"):
            return response(data["chapters"][0]["revision_id"], confidence=confidence)
        [required] = data["citation_plan"]
        result = response(required["revision_id"], confidence=confidence)
        content = result["output"][0]["content"][0]
        content["text"] = json.dumps({**json.loads(content["text"]), "explanation": "@1 [1]"})
        return result

    data = json.loads(body["input"][1]["content"])
    if "targets" not in data:
        if calls is not None:
            calls.append(data)
        return one(data)
    answers = {}
    for target in data["targets"]:
        single = {
            **{k: v for k, v in target.items() if k not in {"task_id", "chapter_keys"}},
            "chapters": [data["chapter_pool"][key] for key in target["chapter_keys"]],
        }
        if calls is not None:
            calls.append(single)
        result = one(single)
        answers[target["task_id"]] = json.loads(result["output"][0]["content"][0]["text"])
    result["output"][0]["content"][0]["text"] = json.dumps({"answers": answers})
    return result


def setup(materials, monkeypatch, source=SOURCE):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    prototype = test_materials.stage(service, owner, manager, pid, aid, "prototype", source)
    document = test_materials.stage(
        service,
        owner,
        manager,
        pid,
        aid,
        "documents",
        "# 收费项\n\n新增收费项需要填写名称、选择类别、填写备注。编辑收费项检查原值。",
    )
    test_materials.activate(service, owner, manager, pid, aid, [prototype, document])
    with service.db() as s:
        s.add(
            ModelPolicy(
                id=uid(),
                project_id=pid,
                settings=PolicyInput(enabled=True, allow_external=True, model_id="synthetic").model_dump(),
            )
        )
    calls = []

    def model(_config, body):
        return synthetic_response(body, calls)

    monkeypatch.setattr(ai_gateway, "request_model", model)
    return service, owner, manager, pid, aid, prototype, document, calls, model


def enqueue(manager, owner, pid, aid, *, mode="missing", resume=None, key=None, expected=None, concurrency=1):
    status = manager.status(owner, pid, aid)
    return manager.enqueue(
        owner,
        pid,
        BatchAssociationInput(analysis_set_id=aid, mode=mode, resume_job_id=resume, concurrency=concurrency),
        str(status["selection_version"] if expected is None else expected),
        key or uid(),
    )


def test_unlinked_modules_fields_and_repeated_row_actions_are_preassociated(materials, monkeypatch):
    service, owner, _, pid, aid, _, _, calls, _ = setup(materials, monkeypatch)
    manager = BulkAssociationService(service)
    before = manager.status(owner, pid, aid)
    assert before["coverage"]["discovered"] == 7
    assert before["coverage"]["controls"] == 6 and before["coverage"]["modules"] == 1
    assert before["coverage"]["operation_groups"] == 6 and before["coverage"]["duplicate_controls"] == 1
    assert before["coverage"]["pending"] == 7
    job = enqueue(manager, owner, pid, aid)
    service.process_job(job["id"])
    done = service.get_job(owner, job["id"])
    assert done["state"] == "succeeded", done
    assert done["result"]["saved"] == 7 and done["result"]["pending"] == 0
    assert len(calls) == 6, calls
    assert all(c["context"]["page_title"] == "收费项" for c in calls)
    assert "DO_NOT_SEND" not in json.dumps(calls)
    after = manager.status(owner, pid, aid)
    assert after["coverage"]["linked"] == 7 and after["coverage"]["pending"] == 0
    links = InteractiveKnowledgeService(service).bindings(owner, pid, aid)
    aliases = [b for b in links if b["target"]["selector"] in ("#edit1", "#edit2")]
    assert len(aliases) == 2
    with service.db() as s:
        for binding in aliases:
            point = s.get(Revision, binding["point_revision_id"])
            art = s.get(Artifact, point.artifact_id)
            assert art.metadata_json["interactive_generation"]["origin"] == "model"
            assert {p["revision_id"] for p in art.metadata_json["input_revision_provenance"]} == {
                c["revision_id"] for c in calls[-1]["chapters"]
            }
    reused = enqueue(manager, owner, pid, aid)
    service.process_job(reused["id"])
    assert len(calls) == 6
    assert service.get_job(owner, reused["id"])["result"]["reused"] == 7


def test_parallel_checkpoints_use_batch_upsert_and_keep_resume_identity(materials, monkeypatch):
    from sqlalchemy import event
    from vks_api.jobs import Checkpoint

    service, owner, _, pid, aid, _, _, _, _ = setup(materials, monkeypatch)
    manager = BulkAssociationService(service)
    job = enqueue(manager, owner, pid, aid, concurrency=3)
    writes = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO job_checkpoint") and "ON CONFLICT" in statement:
            writes.append((executemany, len(parameters) if executemany else 1))

    event.listen(service.engine, "before_cursor_execute", record)
    service.process_job(job["id"])
    done = service.get_job(owner, job["id"])
    assert done["state"] == "succeeded" and done["result"]["processed"] == 7
    with service.db() as s:
        rows = list(s.scalars(select(Checkpoint).where(Checkpoint.job_id == job["id"])))
        assert len(rows) == 7 and len({r.input_hash for r in rows}) == 7
        assert all(r.result_json["status"] == "linked" for r in rows)
    assert writes and any(batched and count > 1 for batched, count in writes)


@pytest.mark.parametrize("state", ["running", "cancelled", "succeeded"])
def test_recent_page_jobs_do_not_evict_whole_batch_results(materials, monkeypatch, state):
    service, owner, _, pid, aid, _, _, calls, _ = setup(materials, monkeypatch)
    manager = BulkAssociationService(service)
    original = enqueue(manager, owner, pid, aid)
    service.process_job(original["id"])
    with service.db() as s:
        whole = s.get(Job, original["id"])
        whole.state, whole.created_at = state, "2020-01-01T00:00:00Z"
        for _ in range(10):
            child = service._new_job(s, owner, pid, "associate_all", {**whole.input_json, "scan_pipeline": True})
            child.state = "cancelled"
    before = len(calls)
    status = manager.status(owner, pid, aid)
    assert len(status["jobs"]) == 9
    assert len([j for j in status["jobs"] if j["scan_pipeline"]]) == 8
    whole = next(j for j in status["jobs"] if j["id"] == original["id"])
    assert whole["state"] == state and whole["current_scope"]
    assert whole["result"]["processed"] == 7 and whole["result"]["saved"] == 7
    assert manager.details(owner, pid, original["id"])["total"] == 7
    assert len(calls) == before


def test_reusing_all_valid_links_does_not_require_embedding_or_model_access(materials, monkeypatch):
    from vks_api.vector_rag import RagSettings, VectorRag, VectorStore

    service, owner, _, pid, aid, _, _, calls, _ = setup(materials, monkeypatch)
    shared = BulkAssociationService(service)
    first = enqueue(shared, owner, pid, aid)
    service.process_job(first["id"])
    count = len(calls)
    with service.db() as s:
        policy = s.scalar(select(ModelPolicy).where(ModelPolicy.project_id == pid))
        policy.settings = {**policy.settings, "enabled": False}
    monkeypatch.setattr(VectorStore, "settings", lambda *args: RagSettings(enabled=True))

    def forbidden(*args, **kwargs):
        raise AssertionError("Reused knowledge must not start a network index build")

    monkeypatch.setattr(VectorRag, "build_documents", forbidden)
    reused = enqueue(shared, owner, pid, aid)
    service.process_job(reused["id"])
    done = service.get_job(owner, reused["id"])
    assert done["state"] == "succeeded" and done["result"]["reused"] == 7
    assert len(calls) == count


def test_manual_and_excluded_targets_are_preserved_even_in_all_mode(materials, monkeypatch):
    service, owner, _, pid, aid, prototype, _, calls, _ = setup(materials, monkeypatch)
    saved = test_materials.bind(service, owner, pid, aid, prototype)
    manager = BulkAssociationService(service)
    first = enqueue(manager, owner, pid, aid, mode="all")
    service.process_job(first["id"])
    assert service.get_job(owner, first["id"])["result"]["manual"] == 1
    binding = next(
        b for b in InteractiveKnowledgeService(service).bindings(owner, pid, aid) if b["id"] == saved["binding_id"]
    )
    assert binding["summary"] == "必须保留的人工说明"
    with service.db() as s:
        s.get(Relation, saved["binding_id"]).validity_status = "stale"
    changed = enqueue(manager, owner, pid, aid, mode="changed")
    service.process_job(changed["id"])
    assert service.get_job(owner, changed["id"])["result"]["saved"] == 0
    after = next(
        b for b in InteractiveKnowledgeService(service).bindings(owner, pid, aid) if b["id"] == saved["binding_id"]
    )
    assert after["point_revision_id"] == binding["point_revision_id"] and after["sections"] == binding["sections"]
    with service.db() as s:
        s.get(Relation, saved["binding_id"]).excluded = True
    second = enqueue(manager, owner, pid, aid, mode="all")
    service.process_job(second["id"])
    assert service.get_job(owner, second["id"])["result"]["excluded"] == 1
    assert not any(c["control"]["selector"] == "#add" for c in calls)


def test_active_deduplication_idempotency_and_stale_scope(materials, monkeypatch):
    service, owner, material, pid, aid, _, document, calls, _ = setup(materials, monkeypatch)
    manager = BulkAssociationService(service)
    key = uid()
    expected = manager.status(owner, pid, aid)["selection_version"]
    first = enqueue(manager, owner, pid, aid, key=key, expected=expected)
    second = enqueue(manager, owner, pid, aid, expected=0)
    assert first["id"] == second["id"]
    with service.db() as s:
        assert s.scalar(select(func.count()).select_from(Job).where(Job.kind == "associate_all")) == 1
    changed = test_materials.stage(
        service, owner, material, pid, aid, "documents", "# 收费项\n\n新规则。", package_id=document["package_id"]
    )
    test_materials.activate(service, owner, material, pid, aid, [changed])
    service.process_job(first["id"])
    failed = service.get_job(owner, first["id"])
    assert failed["state"] == "failed" and failed["error"]["code"] == "VKS_VERSION_CONFLICT", failed
    assert not calls
    assert manager.status(owner, pid, aid)["jobs"][0]["current_scope"] is False
    with pytest.raises(DomainError, match="资料版本已变化"):
        enqueue(manager, owner, pid, aid, resume=first["id"])


def test_cancel_resume_preserves_completed_targets_without_automatic_resend(materials, monkeypatch):
    source = '<title>收费项</title><button id="add">新增收费项</button><button>编辑收费项</button>'
    service, owner, _, pid, aid, _, _, calls, model = setup(materials, monkeypatch, source)
    manager = BulkAssociationService(service)
    job = enqueue(manager, owner, pid, aid)

    def cancel_second(config, body):
        answer = model(config, body)
        if len(calls) == 2:
            service.cancel_job(owner, job["id"])
        return answer

    monkeypatch.setattr(ai_gateway, "request_model", cancel_second)
    service.process_job(job["id"])
    stopped = service.get_job(owner, job["id"])
    assert stopped["state"] == "cancelled", stopped
    assert stopped["result"]["processed"] == 1
    with service.db() as s:
        planned = json.loads(json.dumps(s.get(Job, job["id"]).input_json))
    monkeypatch.setattr(ai_gateway, "request_model", model)
    resumed = enqueue(manager, owner, pid, aid, resume=job["id"], concurrency=3)
    assert resumed["id"] == job["id"]
    with service.db() as s:
        updated = s.get(Job, job["id"]).input_json
        assert updated["concurrency"] == 3 and planned["concurrency"] == 1
        assert updated["items"] == planned["items"] and updated["groups"] == planned["groups"]
    service.process_job(job["id"])
    done = service.get_job(owner, job["id"])
    assert done["state"] == "succeeded" and done["result"]["saved"] == 3, done
    assert sum(c["control"]["selector"] == "body" for c in calls) == 1


def test_insufficient_evidence_is_partial_and_explicitly_retryable(materials, monkeypatch):
    service, owner, _, pid, aid, _, _, calls, model = setup(materials, monkeypatch)
    manager = BulkAssociationService(service)

    def uncertain(config, body):
        return synthetic_response(body, calls, confidence=0.2)

    monkeypatch.setattr(ai_gateway, "request_model", uncertain)
    job = enqueue(manager, owner, pid, aid)
    service.process_job(job["id"])
    result = service.get_job(owner, job["id"])
    assert result["state"] == "succeeded" and result["completeness"] == "partial"
    assert result["result"]["processed"] == 7 and result["result"]["pending"] == 7
    assert len(calls) == 6  # insufficient repeated rows do not make repeated inference calls
    monkeypatch.setattr(ai_gateway, "request_model", model)
    enqueue(manager, owner, pid, aid, resume=job["id"])
    service.process_job(job["id"])
    assert service.get_job(owner, job["id"])["result"]["pending"] == 0


def test_source_revocation_before_commit_and_diagnostics_do_not_leak(materials, monkeypatch):
    service, owner, _, pid, aid, prototype, _, _, _ = setup(materials, monkeypatch)
    token = service.create_token(owner, pid, {"name": "Batch editor", "scopes": ["knowledge:read", "knowledge:edit"]})
    actor = service.authenticate(token["token"], "token")
    manager = BulkAssociationService(service)
    job = enqueue(manager, actor, pid, aid)

    def revoke(_config, body):
        with service.db() as s:
            s.get(Artifact, prototype["artifact_id"]).sensitivity = "confidential"
        return synthetic_response(body)

    monkeypatch.setattr(ai_gateway, "request_model", revoke)
    service.process_job(job["id"])
    read = service.get_job(actor, job["id"])
    assert "result" not in read and read["diagnostics_restricted"] is True
    details = manager.details(actor, pid, job["id"], q="收费", status="linked")
    assert details["total"] == 0 and not details["items"] and details["diagnostics_restricted"]
    assert manager.status(actor, pid, aid)["coverage"]["discovered"] == 0
    assert not InteractiveKnowledgeService(service).bindings(owner, pid, aid)


def test_scan_reports_dynamic_unknown_and_truncated_unlabeled_controls():
    report = inventory_report(
        '<title>Test</title><button></button><input type="hidden"><script>throw new Error("never execute")</script>'
        + "<button>Open</button>" * 1510
    )
    assert report["dynamic"] is True
    assert report["discovered"] == 1512 and len(report["targets"]) == 1501
    assert report["truncated"] == 11
    unusual = inventory_report('<button id="1a:b">Open</button><div id="box"><button>Next</button></div>')
    assert unusual["targets"][1]["selector"] == "#\\31 a\\:b"
    assert unusual["targets"][2]["selector"] == "#box > button:nth-of-type(1)"


def test_bounded_parallel_generation_commits_distinct_targets(materials, monkeypatch):
    from threading import Barrier, Lock

    from vks_api.association_limits import GLOBAL_REQUEST_LIMIT
    from vks_api.interactive_ai import SYSTEM

    # One more independent prompt than the configured request capacity.
    # Every response remains blocked until the full allowed capacity is active.
    source = "<title>收费项</title>" + "".join(f'<button id="b{i}">收费项操作{i}</button>' for i in range(GLOBAL_REQUEST_LIMIT))
    service, owner, _, pid, aid, _, _, calls, model = setup(materials, monkeypatch, source)
    barrier, lock = Barrier(GLOBAL_REQUEST_LIMIT), Lock()
    network = {"calls": 0, "active": 0, "maximum": 0}

    def concurrent(config, body):
        prompt = body["input"]
        assert prompt[0]["content"] == SYSTEM
        assert "targets" not in json.loads(prompt[1]["content"])
        with lock:
            network["calls"] += 1
            number = network["calls"]
            network["active"] += 1
            network["maximum"] = max(network["maximum"], network["active"])
        try:
            if number <= GLOBAL_REQUEST_LIMIT:
                barrier.wait(timeout=20)
            return model(config, body)
        finally:
            with lock:
                network["active"] -= 1

    monkeypatch.setattr(ai_gateway, "request_model", concurrent)
    manager = BulkAssociationService(service)
    job = enqueue(manager, owner, pid, aid, concurrency=3)
    service.process_job(job["id"])
    done = service.get_job(owner, job["id"])
    assert done["state"] == "succeeded" and done["result"]["saved"] == GLOBAL_REQUEST_LIMIT + 1, done
    assert network["maximum"] == GLOBAL_REQUEST_LIMIT and network["active"] == 0
    assert len(calls) == GLOBAL_REQUEST_LIMIT + 1
    assert network["calls"] == len(calls) == GLOBAL_REQUEST_LIMIT + 1
    first = manager.details(owner, pid, job["id"], limit=10)
    second = manager.details(owner, pid, job["id"], offset=10, limit=GLOBAL_REQUEST_LIMIT - 9)
    assert len(first["items"]) == 10 and first["has_more"]
    assert first["total"] == second["total"] == GLOBAL_REQUEST_LIMIT + 1
    assert len(second["items"]) == GLOBAL_REQUEST_LIMIT - 9 and not second["has_more"]
    assert len({row["id"] for row in first["items"] + second["items"]}) == GLOBAL_REQUEST_LIMIT + 1


def test_changed_mode_does_not_claim_unlinked_controls_as_reused(materials, monkeypatch):
    service, owner, _, pid, aid, _, _, calls, _ = setup(materials, monkeypatch)
    manager = BulkAssociationService(service)
    job = enqueue(manager, owner, pid, aid, mode="changed")
    service.process_job(job["id"])
    done = service.get_job(owner, job["id"])
    assert done["result"]["skipped"] == 7 and done["result"]["reused"] == 0
    assert not calls and manager.status(owner, pid, aid)["coverage"]["pending"] == 7


def test_batch_http_scopes_and_details_recheck_permissions(materials, monkeypatch):
    service, _owner, _, pid, aid, _, _, _, _ = setup(materials, monkeypatch)
    web = materials[0]
    auth = web.post("/api/v1/auth/login", json={"username": "owner", "password": "owner"}).json()["data"]
    path = f"/api/v3/projects/{pid}/associations/batch"
    status = web.get(path, params={"analysis_set_id": aid})
    assert status.status_code == 200 and status.json()["data"]["coverage"]["discovered"] == 7, status.text
    headers = {
        "X-CSRF-Token": auth["csrf_token"],
        "If-Match": str(status.json()["data"]["selection_version"]),
        "Idempotency-Key": "batch-http",
    }
    queued = web.post(path, json={"analysis_set_id": aid}, headers=headers)
    assert queued.status_code == 200, queued.text
    service.process_job(queued.json()["data"]["id"])
    replay = web.post(path, json={"analysis_set_id": aid}, headers=headers)
    assert replay.status_code == 200 and replay.json()["data"]["id"] == queued.json()["data"]["id"]
    other_pid, other_aid = materials[-1][1]
    assert web.get(path, params={"analysis_set_id": other_aid}).status_code == 404
    assert (
        web.get(
            f"/api/v3/projects/{other_pid}/associations/batch/items", params={"job_id": queued.json()["data"]["id"]}
        ).status_code
        == 404
    )


def test_large_batch_checkpoints_bound_job_json_and_keep_earlier_failures_partial(materials, monkeypatch):
    source = "<title>收费项</title>" + "".join(f'<button id="b{i}">收费项操作{i}</button>' for i in range(210))
    service, owner, _, pid, aid, prototype, _, calls, _ = setup(materials, monkeypatch, source)
    links = InteractiveKnowledgeService(service)
    catalog = links.catalog(owner, pid, aid)
    doc = links.document(owner, pid, catalog["documents"][0]["revision_id"], aid)
    manual = links.save(
        owner,
        pid,
        InteractiveBinding(
            analysis_set_id=aid,
            package_id=prototype["artifact_id"],
            target={
                "route": "/",
                "frame_path": [],
                "selector": "body",
                "label": "收费项",
                "state": "",
                "open_steps": [],
            },
            point={"title": "人工模块说明", "summary": "保留人工说明"},
            section_revision_ids=[doc["sections"][0]["revision_id"]],
        ),
        str(catalog["selection_version"]),
        uid(),
    )
    with service.db() as s:
        s.get(Relation, manual["binding_id"]).validity_status = "stale"

    def uncertain(_config, body):
        return synthetic_response(body, calls, confidence=0.2)

    monkeypatch.setattr(ai_gateway, "request_model", uncertain)
    manager = BulkAssociationService(service)
    job = enqueue(manager, owner, pid, aid, mode="changed")
    service.process_job(job["id"])
    done = service.get_job(owner, job["id"])
    assert done["state"] == "succeeded" and done["completeness"] == "partial", done
    result = done["result"]
    assert result["processed"] == 211 and result["skipped"] == 210 and result["pending"] == 1
    assert result["details_truncated"] and len(result["completed"]) == 200
    assert result["issues"] and len(json.dumps(result)) < 100000
    all_rows = []
    for offset in (0, 100, 200):
        all_rows.extend(manager.details(owner, pid, job["id"], offset=offset)["items"])
    assert len(all_rows) == 211 and sum(r["status"] == "insufficient" for r in all_rows) == 1
    skipped = manager.details(owner, pid, job["id"], limit=10, status="skipped")
    assert skipped["total"] == 210 and len(skipped["items"]) == 10 and skipped["has_more"]
    last = manager.details(owner, pid, job["id"], q="操作209", status="skipped", limit=10)
    assert last["total"] == 1 and last["items"][0]["label"] == "收费项操作209"
    assert manager.details(owner, pid, job["id"], q="%_")["total"] == 0


@pytest.mark.parametrize("mode", ["changed", "all"])
def test_refresh_requires_independent_grounding_for_existing_rows(materials, monkeypatch, mode):
    service, owner, _, pid, aid, _, _, calls, model = setup(materials, monkeypatch)
    manager = BulkAssociationService(service)
    links = InteractiveKnowledgeService(service)
    initial = enqueue(manager, owner, pid, aid)
    service.process_job(initial["id"])
    assert len(calls) == 6
    before = {b["id"]: b for b in links.bindings(owner, pid, aid)}
    assert len(before) == 7
    if mode == "all":
        # These legacy responses do not number their citations. A valid
        # status alone does not prove that the original can be extended.
        assert all("[1]" not in b["summary"] for b in before.values())
        calls.clear()
        job = enqueue(manager, owner, pid, aid, mode=mode)
        service.process_job(job["id"])
        result = service.get_job(owner, job["id"])["result"]
        assert result["failed"] == 7 and result["saved"] == result["reused"] == 0
        assert all("保留原稿" in issue["message"] for issue in result["issues"])
        assert not calls and before == {b["id"]: b for b in links.bindings(owner, pid, aid)}
    # Both modes must still independently ground a repair of stale content.
    with service.db() as s:
        for rid in before:
            s.get(Relation, rid).validity_status = "stale"
    calls.clear()

    def ungrounded(config, payload):
        value = model(config, payload)
        content = value["output"][0]["content"][0]
        answer = json.loads(content["text"])
        answer["explanation"] = "无需填写任何内容。[1]"
        content["text"] = json.dumps(answer)
        return value

    monkeypatch.setattr(ai_gateway, "request_model", ungrounded)
    job = enqueue(manager, owner, pid, aid, mode=mode)
    service.process_job(job["id"])
    result = service.get_job(owner, job["id"])
    assert result["state"] == "succeeded" and result["result"]["saved"] == 0, result
    assert len(calls) == 7 and all(r["citation_plan"] for r in calls)
    for row in links.bindings(owner, pid, aid):
        assert row["point_revision_id"] == before[row["id"]]["point_revision_id"]

    monkeypatch.setattr(ai_gateway, "request_model", model)
    job = enqueue(manager, owner, pid, aid, mode=mode, concurrency=3)
    service.process_job(job["id"])
    result = service.get_job(owner, job["id"])
    assert result["state"] == "succeeded" and result["result"]["saved"] == 7, result
    for row in links.bindings(owner, pid, aid):
        assert row["validity_status"] == "valid" and "检查原值。 [1]" in row["summary"]


@pytest.mark.parametrize("when", ["after_generation", "before_alias_write"])
def test_alias_reuse_pins_the_same_revision_as_the_canonical_body(materials, monkeypatch, when):
    from vks_api.interactive_ai import InteractiveAssistant

    service, owner, _, pid, aid, _, _, _, _ = setup(materials, monkeypatch)
    manager = BulkAssociationService(service)
    run, save = InteractiveAssistant.run, InteractiveKnowledgeService.save
    canonical = None

    def refresh():
        renewed = run(InteractiveAssistant(service), owner, pid, canonical)
        assert renewed["saved"] and "检查原值。 [1]" in renewed["explanation"]

    def generate(self, actor, project, form, **kwargs):
        nonlocal canonical
        answer = run(self, actor, project, form, **kwargs)
        if form.target.selector == "#edit1":
            canonical = form.model_copy(update={"refresh": True})
            if when == "after_generation":
                refresh()
        return answer

    def write(self, actor, project, form, *args, **kwargs):
        if form.target.selector == "#edit2" and when == "before_alias_write":
            refresh()
        return save(self, actor, project, form, *args, **kwargs)

    monkeypatch.setattr(InteractiveAssistant, "run", generate)
    monkeypatch.setattr(InteractiveKnowledgeService, "save", write)
    job = enqueue(manager, owner, pid, aid)
    service.process_job(job["id"])
    done = service.get_job(owner, job["id"])
    assert done["state"] == "succeeded" and done["result"]["processed"] == 7, done
    rows = {r["target"]["selector"]: r for r in InteractiveKnowledgeService(service).bindings(owner, pid, aid)}
    assert "检查原值。 [1]" in rows["#edit1"]["summary"]
    if when == "after_generation":
        assert rows["#edit2"]["summary"] == rows["#edit1"]["summary"]
    else:
        assert done["result"]["skipped"] == 1 and "#edit2" not in rows


def test_local_refresh_conflict_does_not_stop_other_targets(materials, monkeypatch):
    from vks_api.interactive_ai import InteractiveAssistant

    service, owner, _, pid, aid, _, _, _, _ = setup(materials, monkeypatch)
    manager = BulkAssociationService(service)
    first = enqueue(manager, owner, pid, aid)
    service.process_job(first["id"])
    # A real repair still invokes the model and can race a concurrent edit.
    # An unchanged valid target has no additional evidence in this fixture.
    with service.db() as s:
        for item in InteractiveKnowledgeService(service).bindings(owner, pid, aid, session=s):
            s.get(Relation, item["id"]).validity_status = "stale"
    original = InteractiveAssistant.run
    changed = False

    def race(self, actor, project, form, **kwargs):
        nonlocal changed
        if not changed:
            changed = True
            before = ai_gateway.request_model

            def concurrent(cfg, request):
                monkeypatch.setattr(ai_gateway, "request_model", before)
                assert original(InteractiveAssistant(service), owner, pid, form)["saved"]
                return before(cfg, request)

            monkeypatch.setattr(ai_gateway, "request_model", concurrent)
        return original(self, actor, project, form, **kwargs)

    monkeypatch.setattr(InteractiveAssistant, "run", race)
    job = enqueue(manager, owner, pid, aid, mode="all")
    service.process_job(job["id"])
    done = service.get_job(owner, job["id"])
    assert done["state"] == "succeeded" and done["result"]["processed"] == 7, done
    assert done["result"]["saved"] == 6 and done["result"]["skipped"] == 1
