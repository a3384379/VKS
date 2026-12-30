"""Exercise recorded model provenance, event dispatch and durable maintenance effects."""

import json
from copy import deepcopy
from uuid import uuid4

import pytest
from sqlalchemy import select
from vks_api import ai_gateway
from vks_api.association_inference import response_for
from vks_api.jobs import execute_job, reconcile
from vks_api.knowledge_maintenance import dispatch_events
from vks_api.knowledge_maintenance_models import KnowledgeMaintenanceRun
from vks_api.models import (
    Analysis,
    Artifact,
    Evidence,
    Job,
    KnowledgeOriginEvent,
    Relation,
    Release,
    Revision,
    Selection,
    uid,
)
from vks_api.object_store import ObjectCatalog

from tests.documents.test_reference_core import documents, install, reference_query
from tests.interactive import (
    test_business_graph_gap_ai,
    test_business_graph_supplements,
    test_business_graphs,
    test_materials,
)
from tests.interactive.test_business_graph_authoring import authoring, save, writer

materials = test_materials.materials
pilot = test_business_graphs.pilot
use_test_data_directory = test_business_graphs.use_test_data_directory
QUOTE = "Visible question is answered by the finalized receipt after successful collection."


def _data(response):
    assert response.is_success, response.text
    return response.json()["data"]


def _fixture(pilot):
    owner, service, aid, web = (pilot[key] for key in ("owner", "service", "aid", "web"))
    pid = pilot["raw"]["project_id"]
    token = service.create_token(
        owner,
        pid,
        {
            "name": "Adjustment tool",
            "scopes": ["knowledge:read", "knowledge:edit", "source:read", "trace:read"],
        },
    )["token"]
    auth = {"Authorization": f"Bearer {token}"}
    prefix = f"/api/v4/projects/{pid}/knowledge"

    def mutate(path, body, verb="POST"):
        return web.request(verb, prefix + path, headers={**auth, "Idempotency-Key": str(uuid4())}, json=body)

    return owner, service, aid, pid, web, auth, prefix, mutate


@pytest.mark.parametrize("catalogue,lose_worker_after_snapshot", [(False, False), (False, True), (True, True)])
def test_enabled_origin_event_runs_model_updates_draft_and_deduplicates(
    pilot, monkeypatch, catalogue, lose_worker_after_snapshot,
):
    _automatic_snapshot(pilot, monkeypatch, catalogue, lose_worker_after_snapshot)


@pytest.mark.parametrize("interruption", ["cancel", "changed"])
def test_pending_maintenance_snapshot_respects_interruption(pilot, monkeypatch, interruption):
    _automatic_snapshot(pilot, monkeypatch, True, False, interruption)


def _automatic_snapshot(pilot, monkeypatch, catalogue, lose_worker_after_snapshot, interruption=None):
    owner, service, aid, pid, web, auth, prefix, mutate = _fixture(pilot)
    service.catalogue_writes = catalogue
    manager = test_materials.MaterialService(service)
    workspace = service, owner, pid, aid, manager
    graph, issue = test_business_graph_supplements.current_gap(pilot, "Visible question")
    assert graph["graph_key"] == "example"
    install(workspace, {"runbook.md": "# Runbook\n\nPreserve this text."})
    document = documents(workspace)["Runbook"]
    test_business_graph_gap_ai.configure(service, pid)
    invoked = []

    def model(config, body):
        [entry] = json.loads(body["input"][1]["content"])["gaps"]
        assert entry["question"] == "Visible question"
        assert any(QUOTE in text for text in entry["excerpts"])
        invoked.append(entry["key"])
        return response_for(
            {
                "decisions": [
                    {
                        "key": entry["key"],
                        "answerability": "answerable",
                        "reason": "The receipt records the completed collection.",
                        "quotes": [QUOTE],
                    }
                ]
            },
            config["protocol"],
            (65, 40),
            (),
        )

    monkeypatch.setattr(ai_gateway, "request_model", model)
    rule_name = "长标题" * 53 + "终" if catalogue else "Collect and update"
    rule = _data(
        mutate(
            "/maintenance-rules",
            {
                "name": rule_name,
                "enabled": True,
                "trigger": "source_imported",
                "scope": {
                    "graph_key": "example",
                    "graph_release_id": graph["release_id"],
                    "gap_key": issue["key"],
                    "target_document_ids": [document["entity_id"]],
                },
                "actions": [
                    "collect_evidence",
                    "reevaluate",
                    "prepare_document_changes",
                    "apply_changes",
                    "save_snapshot",
                ],
                "mode": "automatic",
            },
            verb="PUT",
        )
    )
    install(workspace, {"knowledge.md": f"# Visible question\n\n{QUOTE}"})
    dispatch_events(service)
    [run] = _data(web.get(prefix + "/maintenance-runs", headers=auth))["items"]
    assert run["state"] == "queued" and run["event_kind"] == "source_imported"
    if catalogue:
        from sqlalchemy import func

        original_save = test_materials.MaterialService.save_workspace_version

        def measure_saved_version(self, actor, project, form, key, *, session=None):
            models = (Analysis, Selection, Relation, Evidence, ObjectCatalog)
            session.flush()
            before = [session.scalar(select(func.count()).select_from(model)) for model in models]
            receipt = original_save(self, actor, project, form, key, session=session)
            session.flush()
            assert [session.scalar(select(func.count()).select_from(model)) for model in models] == before
            return receipt

        monkeypatch.setattr(test_materials.MaterialService, "save_workspace_version", measure_saved_version)
        # Let the maintenance worker reach save before the document scans.
        # It must release the worker slot and retain the applied change set.
        jid = run["job_id"]
        expired = "2000-01-01T00:00:00Z"
        execute_job(service, jid)
        with service.db() as s:
            job = s.get(Job, jid)
            assert (job.state, job.stage) == ("retry_wait", "WAITING_FOR_GRAPH"), job.error_json
            checkpoint = s.get(KnowledgeMaintenanceRun, run["run_id"]).checkpoint_json
            assert checkpoint["new_revision_ids"] and not checkpoint.get("release_id")
            job.lease_until = expired
        reconcile(service)
        with service.db() as s:
            job = s.get(Job, jid)
            assert job.state == "retry_wait" and job.attempt == 1 and job.lease_until > expired
        if interruption == "cancel":
            service.cancel_job(owner, jid)
        elif interruption == "changed":
            install(workspace, {"later.md": "# Subsequent edit\n\nDifferent selection."})
        with service.db() as s:
            scans = list(s.scalars(select(Job.id).filter_by(project_id=pid, kind="graph_evolution_scan", state="queued")))
        assert scans
        for scan in scans:
            execute_job(service, scan)
        with service.db() as s:
            assert all(s.get(Job, scan).state == "succeeded" for scan in scans)
            # The next dispatch may resume immediately once every writer has settled.
            if not interruption:
                from vks_api.service import now
                assert s.get(Job, jid).lease_until > now()
        reconcile(service)
        if interruption:
            execute_job(service, jid)
            stopped = _data(web.get(f"{prefix}/maintenance-runs/{run['run_id']}", headers=auth))
            assert stopped["state"] == ("cancelled" if interruption == "cancel" else "conflict")
            assert not stopped["release_id"] and invoked == [issue["key"]]
            assert [step["action"] for step in stopped["steps"]].count("apply_changes") == 1
            return
    if lose_worker_after_snapshot:
        from vks_api.knowledge_maintenance_run import MaintenanceExecutor

        class WorkerLost(BaseException):
            pass

        def stop_before_completion(self, *, state, code=None):
            assert state == "completed"
            raise WorkerLost()

        with monkeypatch.context() as stopped:
            stopped.setattr(MaintenanceExecutor, "_complete", stop_before_completion)
            with pytest.raises(WorkerLost):
                execute_job(service, run["job_id"])
        with service.db() as s:
            assert s.get(KnowledgeMaintenanceRun, run["run_id"]).checkpoint_json["release_id"]
            s.get(Job, run["job_id"]).lease_until = "2000-01-01T00:00:00Z"
        reconcile(service)
    execute_job(service, run["job_id"])
    completed = _data(web.get(f"{prefix}/maintenance-runs/{run['run_id']}", headers=auth))
    assert completed["state"] == "completed", json.dumps(completed["steps"], ensure_ascii=False)
    assert completed["release_id"] and completed["change_set_id"]
    steps = [step["action"] for step in completed["steps"]]
    assert steps.count("apply_changes") == steps.count("save_snapshot") == 1
    [assessment_id] = completed["assessment_ids"]
    assert invoked == [issue["key"]]
    receipt = _data(web.get(f"{prefix}/assessments/{assessment_id}", headers=auth))
    assert receipt["origin"] == "service_model" and receipt["answerability"] == "answerable"
    assert receipt["validity"] == "current" and receipt["quotes"][0]["quote"] == QUOTE
    with service.db() as s:
        snapshot = s.get(Release, completed["release_id"])
        assert snapshot.storage_format == ("state_root" if catalogue else "legacy_manifest")
        assert snapshot.change_note == "自动维护 · " + rule_name
        row = s.get(KnowledgeMaintenanceRun, run["run_id"])
        event = s.get(KnowledgeOriginEvent, row.event_id)
        s.add(
            KnowledgeOriginEvent(
                id=uid(),
                project_id=pid,
                analysis_set_id=aid,
                actor_id=owner.id,
                kind=event.kind,
                input_sha256=event.input_sha256,
                inputs_json=event.inputs_json,
            )
        )
        assert s.get(Analysis, aid).state == "draft"
        revision = s.get(Revision, s.get(Selection, (aid, document["entity_id"])).entity_revision_id)
        assert revision.content.startswith("# Runbook\n\nPreserve this text.")
        assert revision.content.count(QUOTE) == 1
    dispatch_events(service)
    assert [record["run_id"] for record in _data(web.get(prefix + "/maintenance-runs", headers=auth))["items"]] == [
        run["run_id"]
    ]
    pause = _data(mutate(f"/maintenance-rules/{rule['rule_id']}/disable", {"row_version": rule["row_version"]}))
    assert not pause["enabled"] and pause["row_version"] == rule["row_version"] + 1


def test_external_assessment_validates_exact_pack_and_reauthorizes_history(pilot):
    owner, service, aid, pid, web, _auth, prefix, mutate = _fixture(pilot)
    workspace = service, owner, pid, aid, test_materials.MaterialService(service)
    graph, issue = test_business_graph_supplements.current_gap(pilot, "Visible question")
    install(workspace, {"knowledge.md": f"# Visible question\n\n{QUOTE}"})
    pack = _data(mutate("/evidence-packs", {"analysis_set_id": aid, "question": issue["question"]}))
    evidence = next(item for item in pack["items"] if QUOTE in item["quote"])
    body = {
        "graph_key": graph["graph_key"],
        "gap_key": issue["key"],
        "graph_release_id": graph["release_id"],
        "pack_id": pack["pack_id"],
        "answerability": "answerable",
        "reason": "Document answers the question.",
        "quotes": [{"pack_id": pack["pack_id"], "item_id": evidence["item_id"], "quote": QUOTE}],
        "evaluator_version": "external-test",
    }
    assert mutate("/assessments", {**body, "origin": "service_model"}).status_code == 422
    wrong = {**body, "quotes": [{**body["quotes"][0], "quote": "Invented text"}]}
    assert mutate("/assessments", wrong).json()["error"]["code"] == "VKS_INVALID_EVIDENCE"
    limited = {
        "Authorization": "Bearer "
        + service.create_token(
            owner,
            pid,
            {"name": "Reduced access", "scopes": ["knowledge:read", "knowledge:edit"]},
        )["token"],
    }
    rule = _data(
        web.put(
            f"{prefix}/maintenance-rules",
            headers={**limited, "Idempotency-Key": uid()},
            json={
                "name": "Only currently readable judgments",
                "trigger": "assessment_current",
                "enabled": True,
                "scope": {},
                "actions": ["collect_evidence"],
            },
        )
    )
    saved = _data(mutate("/assessments", body))
    assert saved["origin"] == "external_agent"
    assert saved["validity"] == "current" and saved["model_config_fingerprint"] is None
    readonly = {
        "Authorization": "Bearer "
        + service.create_token(
            owner,
            pid,
            {"name": "Saved-version reader", "scopes": ["knowledge:read", "source:read", "trace:read"]},
        )["token"]
    }
    denied_draft = web.get(f"{prefix}/assessments/{saved['assessment_id']}", headers=readonly)
    assert denied_draft.status_code == 404 and QUOTE not in denied_draft.text
    full_writer = writer(pilot)
    original = authoring(pilot, full_writer, graph["release_id"])
    revision = deepcopy(original["graph"])
    revision["scenarios"][0]["label"] = "Only the scene label changed"
    renamed = _data(save(pilot, full_writer, original, revision))
    receipt_path = f"{prefix}/assessments/{saved['assessment_id']}"
    assert _data(web.get(receipt_path, headers=_auth))["validity"] == "current"
    changed = deepcopy(renamed["graph"])
    [evidence_key] = next(row for row in changed["gaps"] if row["question"] == issue["question"])["evidence_keys"]
    next(row for row in changed["evidence"] if row["key"] == evidence_key)["claim"] = "Supporting claim changed"
    _data(save(pilot, full_writer, renamed, changed))
    assert _data(web.get(receipt_path, headers=_auth))["validity"] == "stale"
    evidence_id = evidence["source"]["document_revision_id"]
    with service.db() as s:
        revision = s.get(Revision, evidence_id)
        s.get(Artifact, revision.artifact_id).sensitivity = "confidential"
    dispatch_events(service)
    assert _data(web.get(f"{prefix}/maintenance-runs", headers=limited))["items"] == []
    with service.db() as s:
        event = s.scalar(select(KnowledgeOriginEvent).where(KnowledgeOriginEvent.kind == "assessment_current"))
        event_id = event.id
        version = s.get(Analysis, aid).selection_version
    unauthorized = web.post(
        f"{prefix}/maintenance-runs",
        headers={**limited, "Idempotency-Key": uid()},
        json={
            "event_id": event_id,
            "rule_id": rule["rule_id"],
            "expected_rule_version": rule["row_version"],
            "analysis_set_id": aid,
            "expected_selection_version": version,
        },
    )
    assert unauthorized.status_code == 404
    denied = web.get(f"{prefix}/assessments/{saved['assessment_id']}", headers=limited)
    assert denied.status_code == 404 and QUOTE not in denied.text


def test_assessment_event_only_starts_rules_for_its_subject(pilot, monkeypatch):
    from vks_api import knowledge_maintenance

    owner, service, aid, pid, web, auth, prefix, mutate = _fixture(pilot)
    workspace = service, owner, pid, aid, test_materials.MaterialService(service)
    graph, issue = test_business_graph_supplements.current_gap(pilot, "Visible question")
    other = next(gap for gap in graph["gaps"] if gap["key"] != issue["key"])
    install(workspace, {"knowledge.md": f"# Visible question\n\n{QUOTE}"})
    pack = _data(mutate("/evidence-packs", {"analysis_set_id": aid, "question": issue["question"]}))
    matching = None
    for gap in (issue, other):
        rule = _data(mutate("/maintenance-rules", {
            "name": gap["question"], "trigger": "assessment_current", "enabled": True,
            "scope": {"graph_release_id": graph["release_id"], "graph_key": graph["graph_key"], "gap_key": gap["key"]},
            "actions": ["collect_evidence"],
        }, verb="PUT"))
        if gap == issue:
            matching = rule["rule_id"]
    evidence = next(item for item in pack["items"] if QUOTE in item["quote"])
    _data(mutate("/assessments", {
        "graph_release_id": graph["release_id"], "graph_key": graph["graph_key"], "gap_key": issue["key"],
        "pack_id": pack["pack_id"], "answerability": "answerable", "reason": "Recorded in the sample.",
        "quotes": [{"pack_id": pack["pack_id"], "item_id": evidence["item_id"], "quote": QUOTE}],
        "evaluator_version": "external-test",
    }))
    dispatch_events(service)
    runs = _data(web.get(f"{prefix}/maintenance-runs", headers=auth))["items"]
    assert [row["rule_id"] for row in runs] == [matching]

    # Recreate the queued job of an older dispatcher and let the current worker resume it.
    with service.db() as s:
        event = s.scalar(select(KnowledgeOriginEvent).where(KnowledgeOriginEvent.kind == "assessment_current"))
        event.processed = False
    with monkeypatch.context() as legacy:
        legacy.setattr(knowledge_maintenance, "event_matches_subject", lambda *_: True)
        dispatch_events(service)
    [queued] = [row for row in _data(web.get(f"{prefix}/maintenance-runs", headers=auth))["items"]
                if row["rule_id"] != matching]
    execute_job(service, queued["job_id"])
    finished = _data(web.get(f"{prefix}/maintenance-runs/{queued['run_id']}", headers=auth))
    assert finished["state"] == "skipped" and not finished["change_set_id"]
    assert finished["steps"][-1]["code"] == "EVENT_OUTSIDE_RULE_SCOPE"


@pytest.mark.parametrize("automatic", [False, True])
def test_rule_acknowledges_only_the_reference_with_exact_current_evidence(pilot, monkeypatch, automatic):
    owner, service, aid, pid, web, auth, prefix, mutate = _fixture(pilot)
    workspace = service, owner, pid, aid, test_materials.MaterialService(service)
    graph, issue = test_business_graph_supplements.current_gap(pilot, "Visible question")
    package = install(
        workspace,
        {
            "runbook.md": "# Runbook\n\nFollow the [guide](rules.md#visible-question).",
            "rules.md": "# Rules\n\n## Visible question\n\nThe previous guidance did not contain the answer.",
        },
    )
    docs = documents(workspace)
    source = docs["Runbook"]
    [link] = reference_query(workspace, source, direction="outgoing")["items"]
    assert link["content_status"] == "unchanged"
    test_business_graph_gap_ai.configure(service, pid)

    def model(config, body):
        [entry] = json.loads(body["input"][1]["content"])["gaps"]
        return response_for(
            {
                "decisions": [
                    {
                        "key": entry["key"],
                        "answerability": "answerable",
                        "reason": "The new rule specifies the basis.",
                        "quotes": [QUOTE],
                    }
                ]
            },
            config["protocol"],
            (32, 32),
            (),
        )

    monkeypatch.setattr(ai_gateway, "request_model", model)
    if automatic:
        result = _data(mutate("/autopilot", {"operation": "enable", "analysis_set_id": aid, "expected_version": 0}))
        assert result["enabled"] and len(result["recent"]) == 1
        execute_job(service, result["recent"][0]["job_id"])
        assert _data(web.get(prefix + "/maintenance-rules", headers=auth)) == []
    else:
        _data(
            mutate(
                "/maintenance-rules",
                {
                    "name": "Maintain changed links",
                    "enabled": True,
                    "trigger": "referenced_content_changed",
                    "scope": {
                        "graph_release_id": graph["release_id"],
                        "graph_key": graph["graph_key"],
                        "gap_key": issue["key"],
                    },
                    "actions": [
                        "collect_evidence",
                        "reevaluate",
                        "prepare_document_changes",
                        "apply_changes",
                        "acknowledge_handled_references",
                    ],
                    "mode": "automatic",
                },
                verb="PUT",
            )
        )
    install(
        workspace,
        {
            "runbook.md": "# Runbook\n\nFollow the [guide](rules.md#visible-question).",
            "rules.md": f"# Rules\n\n## Visible question\n\n{QUOTE}",
        },
        package_id=package["package_id"],
    )
    assert reference_query(workspace, source, direction="outgoing")["items"][0]["content_status"] == "changed"
    if automatic:
        # The legacy pilot graph is attached to a saved version, outside the
        # draft. A new graph assessment makes the exact subject discoverable.
        dispatch_events(service)
        execute_job(service, _data(web.get(prefix + "/maintenance-runs", headers=auth))["items"][0]["job_id"])
        pack = _data(mutate("/evidence-packs", {"analysis_set_id": aid, "question": issue["question"]}))
        item = next(i for i in pack["items"] if QUOTE in i["quote"])
        _data(mutate("/assessments", {
            "graph_release_id": graph["release_id"], "graph_key": graph["graph_key"], "gap_key": issue["key"],
            "pack_id": pack["pack_id"], "answerability": "answerable", "reason": "External basis",
            "quotes": [{"pack_id": pack["pack_id"], "item_id": item["item_id"], "quote": QUOTE}],
            "evaluator_version": "test",
        }))
    dispatch_events(service)
    run, *_ = _data(web.get(prefix + "/maintenance-runs", headers=auth))["items"]
    execute_job(service, run["job_id"])
    completed = _data(web.get(f"{prefix}/maintenance-runs/{run['run_id']}", headers=auth))
    assert completed["state"] == "completed", json.dumps(completed["steps"], ensure_ascii=False)
    assert any(step["action"] == "acknowledge_handled_references" for step in completed["steps"])
    current = documents(workspace)["Runbook"]
    [confirmed] = reference_query(workspace, current, direction="outgoing")["items"]
    assert confirmed["reference_id"] == link["reference_id"] and confirmed["content_status"] == "unchanged"
    dispatch_events(service)
    assert len(_data(web.get(prefix + "/maintenance-runs", headers=auth))["items"]) == (3 if automatic else 1)
    if automatic:
        assert completed["release_id"] and completed["change_set_id"]
        assert _data(mutate("/autopilot", {"operation": "pause", "analysis_set_id": aid,
                                         "expected_version": result["version"]}))["enabled"] is False


def test_saved_assessment_is_visible_after_newer_draft_and_other_gap_history(pilot):
    """Both the maintenance list and graph must find the latest *readable* judgment."""
    _, service, aid, pid, web, _, prefix, mutate = _fixture(pilot)
    graph, issue = test_business_graph_supplements.current_gap(pilot, "Visible question")
    other = next(gap for gap in graph["gaps"] if gap["key"] != issue["key"])
    saved_scope = {"release_id": graph["release_id"]}
    stored = _data(mutate("/evidence-packs", {**saved_scope, "question": "Public sample"}))["pack_id"]
    working = _data(mutate("/evidence-packs", {"analysis_set_id": aid, "question": "Public sample"}))["pack_id"]

    def assess(gap, pack):
        return _data(mutate("/assessments", {
            "graph_release_id": graph["release_id"], "graph_key": graph["graph_key"], "gap_key": gap["key"],
            "pack_id": pack, "answerability": "insufficient", "reason": "Additional evidence needed.",
            "evaluator_version": "history-test",
        }))["assessment_id"]

    saved_id = assess(issue, stored)
    for _ in range(17):
        assess(issue, working)
    other_id = assess(other, stored)
    # Seed a long history for another real gap. Each snapshot has a valid object and digest.
    from vks_api.service import canonical

    with service.db() as s:
        template = s.get(Artifact, other_id)
        stored_record = json.loads((service.data_dir / "objects" / template.object_key).read_bytes())
        for _ in range(401):
            rid = uid()
            stored_record["receipt"]["assessment_id"] = rid
            raw = canonical(stored_record).encode()
            digest = service._put_object(raw)
            s.add(Artifact(
                id=rid, project_id=pid, snapshot_id=template.snapshot_id, relative_path=f"assessments/{rid}.json",
                kind=template.kind, media_type=template.media_type, sensitivity=template.sensitivity,
                metadata_json=template.metadata_json, object_key=digest, sha256=digest, size_bytes=len(raw),
            ))
    rows = _data(web.get(prefix + "/maintenance-issues", params=saved_scope, headers=pilot["full"]))
    listed = next(row for row in rows if row["gap_key"] == issue["key"])["assessment"]
    _, projected = test_business_graph_supplements.current_gap(pilot, "Visible question")
    overview = projected.get("assessment_state")
    assert [record and record["assessment_id"] for record in (listed, overview)] == [saved_id, saved_id]


def test_rule_and_visible_issue_pages_reach_past_the_original_limits(pilot):
    from vks_api.knowledge_maintenance_models import KnowledgeMaintenanceRule

    _, service, _, pid, web, auth, prefix, mutate = _fixture(pilot)
    rule = _data(mutate("/maintenance-rules", {
        "name": "Original rule", "scope": {}, "trigger": "manual", "actions": ["collect_evidence"],
    }, verb="PUT"))
    with service.db() as s:
        original = s.get(KnowledgeMaintenanceRule, rule["rule_id"])
        for i in range(100):
            s.add(KnowledgeMaintenanceRule(
                project_id=pid, owner_id=original.owner_id, trigger=original.trigger, enabled=False,
                definition_json=dict(original.definition_json, name=f"Subsequent rule {i}"),
                scope_ceiling=original.scope_ceiling,
            ))
    rules = _data(web.get(prefix + "/maintenance-rules", headers=auth))
    last = _data(web.get(prefix + "/maintenance-rules", params={"offset": 100, "limit": 1}, headers=auth))
    assert len(rules) == 100 and last == [rule]

    raw = deepcopy(pilot["raw"])
    template = next(gap for gap in raw["gaps"] if gap["question"] == "Visible question")
    raw["gaps"].extend(dict(template, question=f"Additional visible question {i}") for i in range(37))
    test_business_graphs.private_json(pilot["path"], raw)
    # Both pages must be cut after the graph's normal visibility filtering.
    reader = pilot["limited"]
    url = prefix + "/maintenance-issues"
    first = _data(web.get(url, params=pilot["scope"], headers=reader))
    later = _data(web.get(url, params={**pilot["scope"], "offset": 30}, headers=reader))
    questions = [row["question"] for row in first + later]
    assert len(first) == 30 and len(set(questions)) == len(questions)
    assert all(f"Additional visible question {i}" in questions for i in range(37))


def test_document_only_autopilot(pilot, monkeypatch):
    owner, service, aid, pid, web, auth, prefix, mutate = _fixture(pilot)
    workspace = service, owner, pid, aid, test_materials.MaterialService(service)
    install(workspace, {"guide.md": "# Guide\n\n## Visible question?\n\n待补充\n\n## Another question?\n\nHuman answer.",
                        "proof.md": "# Visible question\n\n" + QUOTE})
    test_business_graph_gap_ai.configure(service, pid)
    calls = []

    def model(config, body):
        [entry] = json.loads(body["input"][1]["content"])["gaps"]
        calls.append(entry["question"])
        return response_for({"decisions": [{"key": entry["key"], "answerability": "answerable",
                             "reason": "Exact quote found.", "quotes": [QUOTE]}]}, config["protocol"], (32, 32), ())

    monkeypatch.setattr(ai_gateway, "request_model", model)
    for version in (0, 1):
        result = _data(mutate("/autopilot", {"operation": "check", "analysis_set_id": aid, "expected_version": version}))
        execute_job(service, result["recent"][0]["job_id"])
        run = _data(web.get(prefix + "/autopilot", params={"analysis_set_id": aid}, headers=auth))["recent"][0]
        assert run["state"] == "completed", run["steps"]
        assert bool(run["release_id"]) == (version == 0)
    assert calls == ["Visible question?"]
    with service.db() as s:
        current = s.get(Revision, documents(workspace)["Guide"]["entity_revision_id"])
        assert current.content.count(QUOTE) == 1 and "Human answer." in current.content
        version = s.get(Analysis, aid).selection_version

    change_id = result["recent"][-1]["change_set_id"]
    plan = _data(web.get(prefix + "/change-sets/" + change_id, headers=auth))
    reverse = _data(mutate(f"/change-sets/{change_id}/revert", {
        "expected_selection_version": version, "plan_fingerprint": plan["plan_fingerprint"]
    }))
    restored = _data(mutate(f"/change-sets/{reverse['change_set_id']}/apply", {
        "expected_selection_version": reverse["base_selection_version"],
        "plan_fingerprint": reverse["plan_fingerprint"], "mode": reverse["mode"],
    }))
    assert restored["state"] == "applied"
    repeated = _data(mutate("/autopilot", {"operation": "check", "analysis_set_id": aid, "expected_version": 1}))
    execute_job(service, repeated["recent"][0]["job_id"])
    assert calls == ["Visible question?"]
    with service.db() as s:
        current = s.get(Revision, documents(workspace)["Guide"]["entity_revision_id"])
        assert "待补充" in current.content and QUOTE not in current.content


@pytest.mark.parametrize("pause", [False, True])
def test_watch_continuation_respects_pause_and_never_repeats(pilot, monkeypatch, pause):
    from vks_api.service import now
    owner, service, aid, pid, web, auth, prefix, mutate = _fixture(pilot)
    workspace = service, owner, pid, aid, test_materials.MaterialService(service)
    install(workspace, {"guide.md": "# Guide\n\n## Visible question?\n\n待补充",
                        "second.md": "# Second\n\n## Visible question?\n\nTODO",
                        "proof.md": "# Visible question\n\n" + QUOTE})
    test_business_graph_gap_ai.configure(service, pid)

    def model(config, body):
        return response_for({"decisions": [{"key": "q1", "answerability": "answerable",
                             "reason": "Exact quote found.", "quotes": [QUOTE]}]}, config["protocol"], (32, 32), ())

    monkeypatch.setattr(ai_gateway, "request_model", model)
    result = _data(mutate("/autopilot", {"operation": "enable", "analysis_set_id": aid, "expected_version": 0}))
    execute_job(service, result["recent"][0]["job_id"])
    dispatch_events(service)
    with service.db() as s:
        event = s.scalar(select(KnowledgeOriginEvent).where(KnowledgeOriginEvent.kind == "ai_continue"))
        assert event and not event.processed
        event.created_at = now()
    if pause:
        _data(mutate("/autopilot", {"operation": "pause", "analysis_set_id": aid, "expected_version": 1}))
    dispatch_events(service)
    history = _data(web.get(prefix + "/autopilot", params={"analysis_set_id": aid}, headers=auth))["recent"]
    assert len(history) == (1 if pause else 2)
    if not pause:
        execute_job(service, history[0]["job_id"])
        dispatch_events(service)
        history = _data(web.get(prefix + "/autopilot", params={"analysis_set_id": aid}, headers=auth))["recent"]
        assert len(history) == 2 and all(run["release_id"] for run in history)


def test_watch_scope_and_manual_edits_are_respected(pilot):
    from vks_api.knowledge_autopilot import control, insert_evidence

    owner, service, aid, pid, web, auth, prefix, mutate = _fixture(pilot)
    initial = {"operation": "enable", "analysis_set_id": aid, "expected_version": 0}
    started = _data(mutate("/autopilot", initial))
    assert started["enabled"]
    assert not control(service, owner, pid, aid)["recent"]
    assert mutate("/autopilot", initial).status_code == 412
    repeated = _data(mutate("/autopilot", {**initial, "operation": "check", "expected_version": 1}))
    assert len(repeated["recent"]) == 1
    _data(mutate("/autopilot", {**initial, "operation": "pause", "expected_version": 1}))
    execute_job(service, started["recent"][0]["job_id"])
    current = _data(web.get(prefix + "/autopilot", params={"analysis_set_id": aid}, headers=auth))
    assert not current["enabled"] and not current["recent"][0]["new_revision_ids"]

    ref = {"document_id": "a", "document_revision_id": "r1"}
    def append(text, quote):
        decision = {"quotes": [{"quote": quote}], "evidence_refs": [ref]}
        return insert_evidence(text, text, decision, quote, str, ref, "link")

    note = append("## Rules", QUOTE)
    assert QUOTE in note
    changed = append(note, "A more recent source.")
    assert QUOTE not in changed and "A more recent source." in changed
    manual = note.replace(QUOTE, "My own clarification.")
    assert append(manual, "A more recent source.") == manual


def test_watch_refreshes_managed_answer_when_source_changes(pilot, monkeypatch):
    owner, service, aid, pid, _web, _auth, _prefix, mutate = _fixture(pilot)
    workspace = service, owner, pid, aid, test_materials.MaterialService(service)
    install(workspace, {"guide.md": "# Guide\n\n## Visible question?\n\n待补充"})
    test_business_graph_gap_ai.configure(service, pid)
    package = None
    answers = [QUOTE, "Visible question now uses the revised collection record."]

    def model(config, body):
        [entry] = json.loads(body["input"][1]["content"])["gaps"]
        quote = next(a for a in answers if any(a in text for text in entry["excerpts"]))
        return response_for({"decisions": [{"key": "q1", "answerability": "answerable",
                             "reason": "Current source.", "quotes": [quote]}]}, config["protocol"], (32, 32), ())

    monkeypatch.setattr(ai_gateway, "request_model", model)
    for version, answer in enumerate(answers):
        package = install(workspace, {"proof.md": "# Visible question\n\n" + answer},
                          package_id=package["package_id"] if package else None)
        result = _data(mutate("/autopilot", {"operation":"check", "analysis_set_id":aid, "expected_version":version}))
        execute_job(service, result["recent"][0]["job_id"])
        with service.db() as s:
            text = s.get(Revision, documents(workspace)["Guide"]["entity_revision_id"]).content
            assert answer in text and text.count("资料原文") == 1


def test_watch_toggle_resumes_finished_batch_only_on_same_selection(pilot):
    from vks_api.knowledge_autopilot import window

    _, service, aid, _, _, _, _, mutate = _fixture(pilot)

    def command(operation, version):
        return _data(mutate("/autopilot", {"operation": operation, "analysis_set_id": aid, "expected_version": version}))

    first = command("check", 0)["recent"][0]
    execute_job(service, first["job_id"])
    second = command("enable", 1)["recent"][0]
    with service.db() as s:
        before = s.get(KnowledgeMaintenanceRun, first["run_id"])
        after = s.get(KnowledgeMaintenanceRun, second["run_id"])
        assert before.rule_version != after.rule_version
        before.checkpoint_json = {"state": "waiting_input", "next_offset": 8}
        assert window(s, after) == 8
        job = s.get(Job, after.job_id)
        job.input_json = {**job.input_json, "expected_selection_version": job.input_json["expected_selection_version"] + 1}
        assert window(s, after) == 0


def test_graph_note_is_idempotent_and_respects_removal_and_manual_edits():
    from vks_api.knowledge_graph_notes import revise

    source = "### Charges\n\nManual text.\n\n"
    first, digest = revise(source, "key", "Facts", ["verified"], None)
    assert first.startswith(source) and first.endswith("\n\n")
    assert revise(first, "key", "Facts", ["verified"], digest) is None
    assert revise(first.replace("verified", "mine"), "key", "Facts", ["new"], digest) is None
    assert revise(source, "key", "Facts", ["new"], digest) is None
    updated, _ = revise(first, "key", "Facts", ["new"], digest)
    assert "verified" not in updated and "new" in updated and "Manual text." in updated


def test_impact_nodes_require_affirmative_evidence_and_keep_distinct_operations():
    from types import SimpleNamespace

    from vks_api.business_graph_contracts import DisplayEffect
    from vks_api.graph_effect_quality import visible_effects

    def effect(i, step, operation="create"):
        return DisplayEffect(key=f"effect-{i:064x}", step_key=step, object_key="payment", operation=operation,
                             timing="实时", condition="审核通过", before="空", after="已登记",
                             evidence_keys=[f"evolution-{i}"])

    rows = [effect(1, "check"), effect(2, "post"), effect(3, "refund", "update")]
    graph = SimpleNamespace(impacts=[], gaps=[], effects=rows, shown=lambda scene, step: step)
    projection = SimpleNamespace(
        graph=graph, steps={row.step_key: SimpleNamespace(label=row.step_key) for row in rows},
        objects={"payment": SimpleNamespace(label="缴费记录")}, supported=lambda row: True,
        _display_effect=lambda scene, row: row,
        evidence={f"evolution-{i}": SimpleNamespace(claim=claim) for i, claim in enumerate(
            ["生成缴费记录失败", "支付成功后生成缴费记录", "退款更新缴费记录"], 1)},
    )
    results = list(visible_effects(projection, None, set(projection.steps)))
    assert [row.key for row in results] == [rows[1].key, rows[2].key]
    assert len({row.display_label for row in results}) == 2
    # Different generated keys can describe exactly the same write.
    rows.append(rows[1].model_copy(update={"key": f"effect-{4:064x}"}))
    assert len(list(visible_effects(projection, None, set(projection.steps)))) == 2
    graph.impacts.append(SimpleNamespace(source_effect_keys=[rows[0].key]))
    assert len(list(visible_effects(projection, None, set(projection.steps)))) == 3
    graph.impacts.clear()
    rows[0].display_label = "手动核对项"
    assert len(list(visible_effects(projection, None, set(projection.steps)))) == 3


def test_effect_fragments_are_not_successful_business_objects():
    from vks_api.graph_effect_quality import invalid_effect

    assert invalid_effect("或补打记录", "create", ["打印或补打记录"])
    assert invalid_effect("缴费记录", "create", ["生成缴费记录失败"])
    assert not invalid_effect("缴费记录", "create", ["生成缴费记录失败；支付成功后生成缴费记录"])
    assert not invalid_effect("并发记录", "create", ["新增并发记录"])


def test_graph_quotes_require_a_business_topic_not_just_a_common_suffix():
    from vks_api.knowledge_graph_notes import on_topic

    assert on_topic("#### 催缴设置", "物业催缴前端业务说明", "提交由服务端重新查最新欠费和接收人。")
    assert on_topic("收费项目管理", "保存契约", "删除或停用收费项目时需检查房间设置。")
    assert not on_topic("预存记录", "物业催缴前端业务说明", "提交由服务端重新查最新欠费和接收人。")
    assert not on_topic("催缴设置", "收费设置", "本次设置操作已完成。")


def test_compact_autopilot_history_is_bounded_and_stable(pilot, monkeypatch):
    owner, service, aid, pid, web, auth, prefix, mutate = _fixture(pilot)
    from vks_api import knowledge_graph_notes
    from vks_api.knowledge_autopilot import Run

    result = _data(mutate("/autopilot", {"analysis_set_id": aid, "operation": "check", "expected_version": 0}))
    with service.db() as s:
        run = s.get(Run, result["recent"][0]["run_id"])
        for _ in range(22):
            job = service._new_job(s, owner, pid, "knowledge_maintenance", {"run_id": uid()})
            s.add(Run(id=uid(), project_id=pid, analysis_set_id=aid, owner_id=run.owner_id,
                      rule_id=run.rule_id, rule_version=run.rule_version, job_id=job.id, input_sha256=uuid4().hex * 2,
                      event_id=run.event_id, root_event_id=run.root_event_id, round=1, created_at=run.created_at))

    def forbidden(*args):
        pytest.fail("detail projection on compact path")

    monkeypatch.setattr(knowledge_graph_notes, "note_changes", forbidden)
    params = {"analysis_set_id": aid, "compact": True}
    seen = set()
    for size in (8, 8, 7):
        page = _data(web.get(prefix + "/autopilot", params=params, headers=auth))
        ids = {item["run_id"] for item in page["recent"]}
        assert len(ids) == size and not seen.intersection(ids)
        seen |= ids
        params["before"] = page["next_before"]
    assert params["before"] is None
    params["before"] = uid()
    assert web.get(prefix + "/autopilot", params=params, headers=auth).status_code == 404
