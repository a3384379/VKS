"""Exercise recorded model provenance, event dispatch and durable maintenance effects."""

import json
from copy import deepcopy
from uuid import uuid4

from sqlalchemy import select
from vks_api import ai_gateway
from vks_api.association_inference import response_for
from vks_api.jobs import execute_job
from vks_api.knowledge_maintenance import dispatch_events
from vks_api.knowledge_maintenance_models import KnowledgeMaintenanceRun
from vks_api.models import Analysis, Artifact, KnowledgeOriginEvent, Revision, Selection, uid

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


def test_enabled_origin_event_runs_model_updates_draft_and_deduplicates(pilot, monkeypatch):
    owner, service, aid, pid, web, auth, prefix, mutate = _fixture(pilot)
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
    rule = _data(
        mutate(
            "/maintenance-rules",
            {
                "name": "Collect and update",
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
    execute_job(service, run["job_id"])
    completed = _data(web.get(f"{prefix}/maintenance-runs/{run['run_id']}", headers=auth))
    assert completed["state"] == "completed", json.dumps(completed["steps"], ensure_ascii=False)
    assert completed["release_id"] and completed["change_set_id"]
    [assessment_id] = completed["assessment_ids"]
    assert invoked == [issue["key"]]
    receipt = _data(web.get(f"{prefix}/assessments/{assessment_id}", headers=auth))
    assert receipt["origin"] == "service_model" and receipt["answerability"] == "answerable"
    assert receipt["validity"] == "current" and receipt["quotes"][0]["quote"] == QUOTE
    with service.db() as s:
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


def test_rule_acknowledges_only_the_reference_with_exact_current_evidence(pilot, monkeypatch):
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
    dispatch_events(service)
    [run] = _data(web.get(prefix + "/maintenance-runs", headers=auth))["items"]
    execute_job(service, run["job_id"])
    completed = _data(web.get(f"{prefix}/maintenance-runs/{run['run_id']}", headers=auth))
    assert completed["state"] == "completed", json.dumps(completed["steps"], ensure_ascii=False)
    assert any(step["action"] == "acknowledge_handled_references" for step in completed["steps"])
    current = documents(workspace)["Runbook"]
    [confirmed] = reference_query(workspace, current, direction="outgoing")["items"]
    assert confirmed["reference_id"] == link["reference_id"] and confirmed["content_status"] == "unchanged"
    dispatch_events(service)
    assert len(_data(web.get(prefix + "/maintenance-runs", headers=auth))["items"]) == 1
