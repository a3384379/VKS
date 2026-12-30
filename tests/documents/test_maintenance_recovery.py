import threading
import time

import pytest
from sqlalchemy import func, select
from vks_api import knowledge_document_review as review
from vks_api.jobs import run_pending
from vks_api.knowledge_maintenance_models import KnowledgeMaintenanceRun
from vks_api.models import Job, KnowledgeOriginEvent
from vks_api.service import DomainError

from tests.documents import test_knowledge_maintenance as k

materials = k.materials
pilot = k.pilot
use_test_data_directory = k.use_test_data_directory


def setup(pilot, monkeypatch, mode):
    monkeypatch.setenv("VKS_TASK_MODE", "local")
    owner, s, aid, pid, _, _, _, mut = k._fixture(pilot)
    ws = s, owner, pid, aid, k.test_materials.MaterialService(s)
    k.install(
        ws,
        {
            "guide.md": "# Guide\n\n## Visible question?\n\n待补充",
            "proof.md": "# Visible question\n\n" + k.QUOTE,
            "old.md": "# Historical policy\n\nAfter successful collection no receipt is finalized.",
        },
    )
    k.test_business_graph_gap_ai.configure(s, pid)
    result = k._data(mut("/autopilot", {"operation": mode, "analysis_set_id": aid, "expected_version": 0}))
    return ws, result["recent"][0]["job_id"], mut


@pytest.mark.parametrize("failure", ["not_sent", "timeout", "rate_limit", "unsent_rate_limit", "pause"])
def test_model_recovery(pilot, monkeypatch, failure):
    from vks_api.ai_gateway import ModelNotSent
    from vks_api.models import now

    ws, j, mut = setup(pilot, monkeypatch, "enable")
    s, _, _, aid, _ = ws
    attempts = []

    def fail_once(*args, **kwargs):
        attempts.append(True)
        if len(attempts) > 1:
            return {"q1": {"answerability": "insufficient", "_resolved": []}}
        if failure == "timeout":
            raise DomainError(
                "VKS_DEPENDENCY_UNAVAILABLE", "unknown", 503, details={"failure_class": "timeout"}, retryable=True
            )
        if failure in ("rate_limit", "unsent_rate_limit"):
            error = ModelNotSent if failure == "unsent_rate_limit" else DomainError
            raise error(
                "VKS_DEPENDENCY_UNAVAILABLE",
                "limited",
                503,
                details={"upstream_status": 429, "retry_after": 180},
                retryable=True,
            )
        raise ModelNotSent("VKS_DEPENDENCY_UNAVAILABLE", "connect", 503, retryable=True)

    monkeypatch.setattr(review, "evaluate_gap_materials", fail_once)
    k.execute_job(s, j)
    with s.db() as db:
        job = db.get(Job, j)
        if failure in ("timeout", "rate_limit"):
            assert len(attempts) == 1
            assert job.state == "failed" and not job.lease_until
            return
        assert job.state == "retry_wait" and job.lease_until > now()
        if failure == "unsent_rate_limit":
            from vks_api.service import future

            assert job.lease_until > future(170)
        job.lease_until = now()
    if failure == "pause":
        k._data(mut("/autopilot", {"operation": "pause", "analysis_set_id": aid, "expected_version": 1}))
    run_pending(s, run_pipeline=False)
    with s.db() as db:
        job = db.get(Job, j)
        assert len(attempts) == (1 if failure == "pause" else 2), job.error_json
        if failure == "pause":
            assert job.state == "cancelled"
        else:
            assert job.state == "succeeded" and not job.error_json, job.error_json
            assert db.scalar(select(KnowledgeMaintenanceRun)).checkpoint_json["model_calls"] == 2


def test_second_project_does_not_wait_for_slow_model(pilot, materials, monkeypatch):
    ws, j, _ = setup(pilot, monkeypatch, "check")
    s, owner, _, _, _ = ws
    pid2, aid2 = materials[-1][1]
    token = s.create_token(owner, pid2, {"name": "audit", "scopes": ["knowledge:read", "knowledge:edit"]})["token"]
    result = k._data(
        pilot["web"].post(
            f"/api/v4/projects/{pid2}/knowledge/autopilot",
            json={"operation": "check", "analysis_set_id": aid2, "expected_version": 0},
            headers={"Authorization": "Bearer " + token, "Idempotency-Key": str(k.uuid4())},
        )
    )
    other = result["recent"][0]["job_id"]
    start = threading.Event()
    done = threading.Event()

    def block(*a, **kw):
        start.set()
        done.wait(8)
        return {"q1": {"answerability": "insufficient", "_resolved": []}}

    monkeypatch.setattr(review, "evaluate_gap_materials", block)
    s.start_worker()
    try:
        assert start.wait(10)
        for _ in range(40):
            with s.db() as db:
                if db.get(Job, other).state == "succeeded":
                    break
            time.sleep(0.1)
        with s.db() as db:
            assert db.get(Job, j).state == "running"
            assert db.get(Job, other).state == "succeeded"
    finally:
        done.set()
        s.stop_worker()


@pytest.mark.parametrize("action", ["prototype", "remove", "document"])
def test_source_event(materials, monkeypatch, action):
    monkeypatch.setenv("VKS_TASK_MODE", "local")
    web, s, owner, manager, projects = materials
    pid, aid = projects[0]
    base = s, owner, manager, pid, aid
    original = k.test_materials.stage(*base, "prototype", '<title>Desk</title><button id="save">Save</button>')
    doc = k.test_materials.stage(*base, "documents", "# Guide\n\nSave invoice.")
    k.test_materials.activate(*base, [original, doc])
    token = s.create_token(owner, pid, {"name": "audit", "scopes": ["knowledge:read", "knowledge:edit"]})["token"]
    result = k._data(
        web.post(
            f"/api/v4/projects/{pid}/knowledge/autopilot",
            json={"operation": "enable", "analysis_set_id": aid, "expected_version": 0},
            headers={"Authorization": "Bearer " + token, "Idempotency-Key": str(k.uuid4())},
        )
    )
    assert result["enabled"]
    k.execute_job(s, result["recent"][0]["job_id"])
    k.dispatch_events(s)

    def report():
        with s.db() as db:
            return (
                db.get(k.Analysis, aid).selection_version,
                db.scalar(select(func.count()).select_from(KnowledgeOriginEvent)),
                db.scalar(select(func.count()).select_from(KnowledgeMaintenanceRun)),
                [j.kind + ":" + j.state for j in db.scalars(select(Job))],
            )

    before = report()
    if action == "prototype":
        update = k.test_materials.stage(
            *base, "prototype", '<title>Desk</title><button id="send">Send</button>', package_id=original["package_id"]
        )
        k.test_materials.activate(*base, [update])
    elif action == "remove":
        k.test_materials.activate(*base, remove=[doc["package_id"]])
    else:
        update = k.test_materials.stage(*base, "documents", "# Guide\n\nSend invoice.", package_id=doc["package_id"])
        k.test_materials.activate(*base, [update])
    for _ in range(4):
        run_pending(s, run_pipeline=False)
    after = report()
    assert after[1:3] == (before[1] + 1, before[2] + 1)
    assert after[3][-1] == "knowledge_maintenance_run:succeeded"
    assert after[0] > before[0]


def test_continuation_budget_and_stalled_cursor():
    from types import SimpleNamespace

    from vks_api.knowledge_autopilot import next_window
    from vks_api.service import future, now

    run = SimpleNamespace(created_at=now())
    inputs = {}
    for i in range(71):
        delay, inputs = next_window(run, inputs, {"model_calls": 4, "next_offset": i + 1}, 1)
        assert inputs["task_calls"] == 4 * (i + 1)
        assert inputs["since_snapshot"] == (i + 1) * 4 % 32
        assert delay == 1
    assert next_window(run, {"window_started": future(-901)}, {}, 1)[0] == 1
    checkpoint = {"next_offset": 5}
    _, inputs = next_window(run, {}, checkpoint, 1)
    _, inputs = next_window(run, inputs, checkpoint, 1)
    assert next_window(run, inputs, checkpoint, 1) is None
    assert checkpoint["steps"][-1]["code"] == "NO_PROGRESS"


def test_missing_event_catches_up_once(pilot, monkeypatch):
    ws, jid, _ = setup(pilot, monkeypatch, "enable")
    service, _, _, aid, _ = ws
    monkeypatch.setattr(review, "evaluate_gap_materials", lambda *a, **kw: {"q1": {"answerability": "insufficient"}})
    k.execute_job(service, jid)
    k.dispatch_events(service)
    with service.db() as db:
        db.get(k.Analysis, aid).selection_version += 1
    for _ in range(3):
        service._next_watch_check = 0
        run_pending(service, run_pipeline=False)
    with service.db() as db:
        event = db.scalars(select(KnowledgeOriginEvent).where(KnowledgeOriginEvent.kind == "watch_catchup")).one()
        assert event.processed
        run = db.scalars(select(KnowledgeMaintenanceRun).where(KnowledgeMaintenanceRun.event_id == event.id)).one()
        assert event.inputs_json["deliveries"][run.rule_id]["run_id"] == run.id
        assert db.get(Job, run.job_id).state == "succeeded"


def test_pending_snapshot_is_saved_once_on_failure(pilot, monkeypatch):
    ws, jid, _ = setup(pilot, monkeypatch, "enable")
    service = ws[0]
    with service.db() as db:
        run = db.scalar(select(KnowledgeMaintenanceRun).where(KnowledgeMaintenanceRun.job_id == jid))
        run.checkpoint_json = {"pending_snapshot": True, "graphs_checked": True}

    def offline(*args, **kwargs):
        from vks_api.ai_gateway import ModelNotSent

        raise ModelNotSent("VKS_DEPENDENCY_UNAVAILABLE", "offline", 503, retryable=True)

    monkeypatch.setattr(review, "evaluate_gap_materials", offline)
    releases = set()
    for attempt in range(1, 5):
        k.execute_job(service, jid)
        with service.db() as db:
            run = db.scalar(select(KnowledgeMaintenanceRun).where(KnowledgeMaintenanceRun.job_id == jid))
            job = db.get(Job, jid)
            assert job.attempt == attempt
            assert job.state == ("retry_wait" if attempt < 4 else "failed"), job.error_json
            assert not run.checkpoint_json["pending_snapshot"]
            releases.add(run.checkpoint_json["release_id"])
            assert len([s for s in run.checkpoint_json["steps"] if s["action"] == "save_snapshot"]) == 1
            if attempt < 4:
                from vks_api.jobs import requeue

                requeue(db, job)
    assert len(releases) == 1


def test_migration_delays_delivery_and_burst_coalesces(pilot, monkeypatch):
    ws, jid, _ = setup(pilot, monkeypatch, "enable")
    service, owner, pid, aid, _ = ws
    monkeypatch.setattr(review, "evaluate_gap_materials", lambda *a, **kw: {"q1": {"answerability": "insufficient"}})
    k.execute_job(service, jid)
    k.dispatch_events(service)
    k.install(ws, {"a.md": "# Update A"})
    k.install(ws, {"b.md": "# Update B"})
    with service.db() as db:
        migration = service._new_job(
            db, owner, pid, "material_migrate", {"analysis_set_id": aid, "local_plan_complete": True}
        )
        db.flush()
        migration_id = migration.id
    k.dispatch_events(service)
    with service.db() as db:
        assert db.scalar(select(func.count()).select_from(KnowledgeMaintenanceRun)) == 1
        db.get(Job, migration_id).state = "succeeded"
    k.dispatch_events(service)
    with service.db() as db:
        runs = list(db.scalars(select(KnowledgeMaintenanceRun)))
        assert len(runs) == 2
        latest = next(row for row in runs if row.job_id != jid)
        assert (
            db.get(Job, latest.job_id).input_json["expected_selection_version"]
            == db.get(k.Analysis, aid).selection_version
        )


@pytest.mark.parametrize("changed", [False, True])
def test_worker_restarts_after_prototype_write_before_finish(pilot, monkeypatch, changed):
    ws, jid, _ = setup(pilot, monkeypatch, "enable")
    service, _, _, aid, _ = ws
    with service.db() as db:
        run = db.scalar(select(KnowledgeMaintenanceRun).where(KnowledgeMaintenanceRun.job_id == jid))
        draft = db.get(k.Analysis, aid)
        draft.selection_version += 1
        run.checkpoint_json = {
            "pending_snapshot": True,
            "snapshot_version": draft.selection_version,
            "steps": [{"action": "refresh_citation", "state": "completed"}],
        }
        if changed:
            draft.selection_version += 1
    monkeypatch.setattr(review, "evaluate_gap_materials", lambda *a, **kw: pytest.fail("duplicate request"))
    k.execute_job(service, jid)
    with service.db() as db:
        run = db.scalar(select(KnowledgeMaintenanceRun).where(KnowledgeMaintenanceRun.job_id == jid))
        cp = run.checkpoint_json
        assert not cp.get("release_id")
        if changed:
            assert not cp.get("continuation")
            assert cp["state"] == "conflict"
        else:
            assert cp["continuation"] and cp["state"] == "completed"
            assert cp["pending_snapshot"]


def test_new_independent_evidence_rechecks_only_managed_answers(pilot, monkeypatch):
    import json

    ws, jid, _ = setup(pilot, monkeypatch, "enable")
    service = ws[0]
    calls = []
    revised = "Visible question now uses the revised collection record."
    effective = "Visible question now explicitly replaces the previous rule effective today."

    def model(config, body):
        [entry] = json.loads(body["input"][1]["content"])["gaps"]
        excerpts = "\n".join(entry["excerpts"])
        calls.append(excerpts)
        conflict = revised in excerpts and effective not in excerpts
        decision = {
            "key": "q1", "answerability": "conflicting" if conflict else "answerable",
            "reason": "Check current sources.", "quotes": [k.QUOTE, revised] if conflict else [effective if effective in excerpts else k.QUOTE],
        }
        return k.response_for({"decisions": [decision]}, config["protocol"], (32, 32), ())

    def current():
        with service.db() as db:
            return db.get(k.Revision, k.documents(ws)["Guide"]["entity_revision_id"]).content

    def ingest(name, text):
        k.install(ws, {name: text})
        for _ in range(3):
            run_pending(service, run_pipeline=False)

    monkeypatch.setattr(k.ai_gateway, "request_model", model)
    k.execute_job(service, jid)
    k.dispatch_events(service)
    original = current()
    assert k.QUOTE in original
    ingest("unrelated.md", "# Delivery\n\nShipping dates.")
    assert len(calls) == 1
    ingest("additional.md", "# Visible question revised\n\n" + revised)
    assert len(calls) == 2 and k.QUOTE in calls[-1] and revised in calls[-1]
    assert current() == original
    with service.db() as db:
        latest = db.scalar(select(KnowledgeMaintenanceRun).order_by(KnowledgeMaintenanceRun.created_at.desc()))
        assert latest.checkpoint_json["state"] == "conflict", latest.checkpoint_json["steps"]
    ingest("duplicate.md", "# Visible question revised\n\n" + revised)
    assert len(calls) == 2 and current() == original
    ingest("effective.md", "# Visible question updated\n\n" + effective)
    assert len(calls) == 3 and effective in current() and k.QUOTE not in current()
    ingest("other.md", "# Invoices\n\nBilling dates.")
    assert len(calls) == 3


@pytest.mark.parametrize("mode", ["enable", "pause", "check", "credential"])
def test_background_model_recovery_requires_active_watch(pilot, monkeypatch, mode):
    ws, jid, mutate = setup(pilot, monkeypatch, "check" if mode == "check" else "enable")
    service, _, pid, aid, _ = ws
    calls = []

    def configure(available):
        with service.db() as db:
            policy = db.scalar(select(k.ai_gateway.ModelPolicy).filter_by(project_id=pid))
            policy.settings = {**policy.settings, "allow_external": available or mode == "credential",
                               "secret_ref": "model-default" if mode == "credential" and not available else None}

    def evaluate(*args, **kwargs):
        calls.append(1)
        return {"q1": {"answerability": "insufficient"}}

    monkeypatch.setattr(review, "evaluate_gap_materials", evaluate)
    monkeypatch.setattr("vks_api.model_credentials.key_for_ref", lambda *args: "")
    configure(False)
    k.execute_job(service, jid)
    for _ in range(2):
        service._next_watch_check = 0
        run_pending(service, run_pipeline=False)
    with service.db() as db:
        run = db.scalars(select(KnowledgeMaintenanceRun)).one()
        assert run.checkpoint_json["waiting_for_model"] and not calls
    if mode == "pause":
        k._data(mutate("/autopilot", {"operation": "pause", "analysis_set_id": aid, "expected_version": 1}))
    configure(True)
    for _ in range(3):
        service._next_watch_check = 0
        run_pending(service, run_pipeline=False)
    expected = int(mode in {"enable", "credential"})
    with service.db() as db:
        assert db.scalar(select(func.count()).select_from(KnowledgeMaintenanceRun)) == 1 + expected
    assert len(calls) == expected


def test_recheck_filters_restricted_evidence_and_preserves_manual_changes(pilot, monkeypatch):
    from vks_api.project_tools import ProjectTools

    from tests.documents.test_reference_core import write_doc

    ws, jid, _ = setup(pilot, monkeypatch, "enable")
    service, owner, pid, _, _ = ws
    calls = []

    def evaluate(_service, _actor, _pid, materials, **kwargs):
        excerpts = materials[0]["excerpts"]
        calls.append(excerpts)
        index = next(i for i, excerpt in enumerate(excerpts) if k.QUOTE in excerpt)
        return {"q1": {"answerability": "answerable", "_resolved": [("q1", index, k.QUOTE)]}}

    monkeypatch.setattr(review, "evaluate_gap_materials", evaluate)
    k.execute_job(service, jid)
    k.dispatch_events(service)
    policy = review.revision_policy

    def restricted(s, revision):
        if "restricted passage" in revision.content:
            return {"requires_source_read": True}
        return policy(s, revision)

    monkeypatch.setattr(review, "revision_policy", restricted)
    k.install(ws, {"secret.md": "# Visible question\n\nVisible question restricted passage."})
    for _ in range(3):
        run_pending(service, run_pipeline=False)
    assert len(calls) == 1
    doc = k.documents(ws)["Guide"]
    manual = "# Guide\n\n## Visible question?\n\nHuman replacement."
    ProjectTools(service).save_document(owner, pid, write_doc(ws, doc, manual), "human-replacement")
    k.install(ws, {"other.md": "# Visible question\n\nVisible question has a new policy."})
    for _ in range(3):
        run_pending(service, run_pipeline=False)
    with service.db() as db:
        assert db.get(k.Revision, k.documents(ws)["Guide"]["entity_revision_id"]).content.strip() == manual
    assert len(calls) == 1


def test_independent_statement_conflict_is_traced_without_editing(pilot, monkeypatch):
    import json

    owner, service, aid, pid, _, _, _, mutate = k._fixture(pilot)
    ws = service, owner, pid, aid, k.test_materials.MaterialService(service)
    first = "押金必须在离场后七日内退款。"
    second = "押金必须在离场后十五日内退款。"
    k.install(ws, {"base.md": "# 退款指南\n\n## 押金退款规则\n\n" + first})
    k.test_business_graph_gap_ai.configure(service, pid)
    calls = []

    def model(config, body):
        [entry] = json.loads(body["input"][1]["content"])["gaps"]
        calls.append(entry["excerpts"])
        return k.response_for({"decisions": [{"key": "q1", "answerability": "conflicting",
                               "reason": "期限冲突", "quotes": [first, second]}]}, config["protocol"], (32, 32), ())

    monkeypatch.setattr(k.ai_gateway, "request_model", model)
    run = k._data(mutate("/autopilot", {"operation": "enable", "analysis_set_id": aid, "expected_version": 0}))
    k.execute_job(service, run["recent"][0]["job_id"])
    k.dispatch_events(service)
    original = k.documents(ws)["退款指南"]["entity_revision_id"]
    assert not calls
    def no_search(*args, **kwargs):
        pytest.fail("fully pinned comparison performed a full-text search")

    monkeypatch.setattr(service, "search", no_search)
    k.install(ws, {"next.md": "# 财务指南\n\n## 押金退款规则（新版）\n\n" + second})
    for _ in range(3):
        run_pending(service, run_pipeline=False)
    with service.db() as db:
        latest = db.scalar(select(KnowledgeMaintenanceRun).order_by(KnowledgeMaintenanceRun.created_at.desc()))
        assert len(calls) == 1, (latest.checkpoint_json, db.get(Job, latest.job_id).error_json)
        assert latest.checkpoint_json["totals"]["document_tokens"] == 64
        assert "document_ms" in latest.checkpoint_json["totals"]
        assert latest.checkpoint_json["state"] == "conflict", latest.checkpoint_json
        assert any(row["action"] == "review_statement" and row.get("pack_id") and row["state"] == "conflict"
                   for row in latest.checkpoint_json["steps"])
    k.install(ws, {"unrelated.md": "# 资料归档\n\n## 设备操作规则\n\n设备必须定时进行维护。"})
    for _ in range(3):
        run_pending(service, run_pipeline=False)
    assert len(calls) == 1 and k.documents(ws)["退款指南"]["entity_revision_id"] == original


def test_graph_watch_reuses_exact_inputs_until_new_evidence(pilot, monkeypatch):
    import json

    from vks_api import knowledge_maintenance_run
    from vks_api.knowledge_maintenance import list_issues

    owner, service, aid, pid, _, _, _, mutate = k._fixture(pilot)
    ws = service, owner, pid, aid, k.test_materials.MaterialService(service)
    graph, issue = k.test_business_graph_supplements.current_gap(pilot, "Visible question")
    with service.db() as s:
        selected = list_issues(service, s, owner, pid, None, release_id=graph["release_id"],
                               graph_key="example", gap_key=issue["key"])
    assert len(selected) == 1
    monkeypatch.setattr(knowledge_maintenance_run, "list_issues", lambda *args, **kwargs: selected)
    k.test_business_graph_gap_ai.configure(service, pid)
    k.install(ws, {"base.md": "# Visible question\n\n" + k.QUOTE})
    calls = []

    def model(config, payload):
        [entry] = json.loads(payload["input"][1]["content"])["gaps"]
        calls.append(entry["excerpts"])
        return k.response_for({"decisions": [{"key": "q1", "answerability": "insufficient",
                               "reason": "Partial evidence.", "quotes": []}]}, config["protocol"], (32, 32), ())

    monkeypatch.setattr(k.ai_gateway, "request_model", model)
    run = k._data(mutate("/autopilot", {"operation": "enable", "analysis_set_id": aid, "expected_version": 0}))
    k.execute_job(service, run["recent"][0]["job_id"])
    k.dispatch_events(service)
    assert len(calls) == 1
    for number, title in enumerate(["Shipping", "Visible question revised"], 1):
        k.install(ws, {f"input{number}.md": f"# {title}\n\nUpdated details for {title}."})
        k.dispatch_events(service)
        with service.db() as db:
            latest = db.scalar(select(KnowledgeMaintenanceRun).order_by(KnowledgeMaintenanceRun.created_at.desc()))
            jid = latest.job_id
        k.execute_job(service, jid)
        with service.db() as db:
            assert db.get(Job, jid).state == "succeeded", db.get(Job, jid).error_json
            assert len(calls) == number, calls
    assert any("revised" in text for text in calls[-1])


def test_graph_correction_uses_next_window_without_resending_original(pilot, monkeypatch):
    import json
    from functools import partial

    from vks_api import knowledge_autopilot, knowledge_maintenance_run
    from vks_api.knowledge_maintenance import list_issues
    from vks_api.models import now

    owner, service, aid, pid, _, _, _, mutate = k._fixture(pilot)
    ws = service, owner, pid, aid, k.test_materials.MaterialService(service)
    graph, issue = k.test_business_graph_supplements.current_gap(pilot, "Visible question")
    with service.db() as s:
        selected = list_issues(service, s, owner, pid, None, release_id=graph["release_id"],
                               graph_key="example", gap_key=issue["key"])
    assert len(selected) == 1
    monkeypatch.setattr(knowledge_maintenance_run, "list_issues", lambda *a, **kw: selected[kw["offset"]:])
    k.test_business_graph_gap_ai.configure(service, pid)
    k.install(ws, {"base.md": "# Visible question\n\n" + k.QUOTE})
    calls = []

    def model(config, payload):
        item, = json.loads(payload["input"][1]["content"])["gaps"]
        calls.append(payload["input"][0]["content"])
        result = {"key": item["key"], "reason": "需要更多原文", "supports": [],
                  "answerability": "answerable" if len(calls) == 1 else "insufficient"}
        return k.response_for({"decisions": [result]}, config["protocol"], (32, 32), ())

    monkeypatch.setattr(k.ai_gateway, "request_model", model)
    monkeypatch.setattr(knowledge_autopilot, "MaintenanceRuleFields",
                        partial(knowledge_autopilot.MaintenanceRuleFields, limits={"max_model_calls": 1}))
    start = k._data(mutate("/autopilot", {"operation": "check", "analysis_set_id": aid, "expected_version": 0}))
    jid = start["recent"][0]["job_id"]
    k.execute_job(service, jid)
    with service.db() as s:
        first = s.scalar(select(KnowledgeMaintenanceRun).filter_by(job_id=jid))
        state = first.checkpoint_json
        assert state["model_calls"] == len(calls) == 1
        assert state["pending_review"] and state["next_offset"] == 0
        assert s.query(k.ai_gateway.ModelUsage).filter_by(project_id=pid).count() == 1
        s.get(KnowledgeOriginEvent, state["continuation"]).created_at = now()
    k.dispatch_events(service)
    with service.db() as s:
        follow = s.scalar(select(KnowledgeMaintenanceRun.job_id).filter_by(event_id=state["continuation"]))
    assert follow
    k.execute_job(service, follow)
    with service.db() as s:
        last = s.scalar(select(KnowledgeMaintenanceRun).filter_by(job_id=follow)).checkpoint_json
        assert last["model_calls"] == 1 and last.get("assessment_ids")
        assert last["task_calls"] == len(calls) == 2
        assert "上次引用格式不合格" not in calls[0] and "上次引用格式不合格" in calls[1]
        assert s.query(k.ai_gateway.ModelUsage).filter_by(project_id=pid).count() == 2


@pytest.mark.parametrize("heading,eligible", [("处理规则", True), ("现场待核对", False)])
def test_external_answer_requires_eligible_original_chapter(pilot, heading, eligible):
    from vks_api.knowledge_assessments import graph_question
    from vks_api.maintenance_evidence import validate_document_receipt

    owner, service, aid, pid, _, _, _, mutate = k._fixture(pilot)
    graph, issue = k.test_business_graph_supplements.current_gap(pilot, "Visible question")
    workspace = service, owner, pid, aid, k.test_materials.MaterialService(service)
    k.install(workspace, {"answer.md": f"# Visible question\n\n## {heading}\n\n### 条件\n\n{k.QUOTE}"})
    pack = k._data(mutate("/evidence-packs", {"analysis_set_id": aid, "question": issue["question"]}))
    source = next(item for item in pack["items"] if k.QUOTE in item["quote"])
    subject = graph["release_id"], graph["graph_key"], issue["key"]
    receipt = k._data(mutate("/assessments", {
        "graph_key": subject[1], "gap_key": subject[2], "graph_release_id": subject[0],
        "pack_id": pack["pack_id"], "answerability": "answerable", "evaluator_version": "external-test",
        "reason": "The answer identifies the receipt.",
        "quotes": [{"pack_id": pack["pack_id"], "item_id": source["item_id"], "quote": k.QUOTE}],
    }))
    assert receipt["origin"] == "external_agent"
    with service.db() as session:
        gap, _ = graph_question(service, session, owner, pid, *subject)
        assert validate_document_receipt(
            service, session, owner, pid, aid, subject, gap, receipt, {}, False,
        ) is eligible


def test_watch_adapts_after_backoff_without_fixed_window():
    from types import SimpleNamespace

    from vks_api.knowledge_autopilot import next_window
    from vks_api.service import now

    run = SimpleNamespace(created_at=now())
    inputs = {"window_calls": 31}
    success = {"model_calls": 1, "prototype_first": True,
               "steps": [{"action": "save_explanation", "state": "completed"}]}
    delay, inputs = next_window(run, inputs, success, 1)
    assert success["snapshot_due"] and delay == 1 and inputs["lanes"] == 4
    assert inputs["since_snapshot"] == 0
    delay, inputs = next_window(run, inputs, {"retry_delay": 123, "retry_attempt": 1}, 1)
    assert delay == 123 and inputs["lanes"] == 1
    delay, inputs = next_window(run, inputs, dict(success), 1)
    assert delay == 1 and inputs["lanes"] == 2
    delay, inputs = next_window(run, inputs, {"preview_busy": True, "retry_delay": 10}, 1)
    assert delay == 10 and inputs["lanes"] == 1


def test_wave_mixes_ready_lectures_with_independent_renewals():
    from vks_api.knowledge_prototype_review import wave

    items = ["L1", "L2", "R1", "R2", "L3"]
    renew = lambda entry: entry.startswith("R")
    assert wave(items, renew, 1) == ["L1"]
    assert wave(items, renew, 4) == ["R1", "L1", "R2", "L2"]
    assert wave(items[:2], renew, 4) == items[:2]


def test_proof_pass_does_not_replay_uncertain_transport_or_permission_failures():
    from vks_api.knowledge_prototype_review import retry_with_proof

    item = {"id": "target"}
    for code in ("VKS_FORBIDDEN", "VKS_DEPENDENCY_UNAVAILABLE", "VKS_LIMIT_EXCEEDED", "VKS_EVIDENCE_STALE"):
        assert not retry_with_proof(item, {"target": code})
    for code in ("LOW_CONFIDENCE", "NO_DIRECT_ANSWER", "VKS_INVALID_EVIDENCE"):
        assert retry_with_proof(item, {"target": code})


def test_pace_counts_dispatch_wait_and_reports_foreground(monkeypatch):
    from types import SimpleNamespace
    from vks_api import knowledge_autopilot as auto

    monkeypatch.setattr(auto, "now", lambda: "2026-12-30T01:02:03Z")
    pending = SimpleNamespace(processed=False, created_at="2026-12-30T01:02:11Z")
    start = int(auto.datetime.fromisoformat(auto.now()).timestamp()) - 36
    cp = {"preview_busy": True, "retry_delay": 10, "totals": {
        "sample_from": start, "sample_before": 7, "save_explanation": 5, "refresh_binding": 5}}
    metrics = auto.task_totals(cp, pending)
    assert metrics["seconds_per_item"] == 12 and metrics["wait_seconds"] == 8
    assert metrics["waiting_foreground"] and "sample_from" not in metrics
    assert "wait_seconds" not in cp["totals"]
    finished = auto.task_totals(cp, pending, live=False)
    assert "wait_seconds" not in finished and "seconds_per_item" not in finished


def test_refill_is_bounded_and_yields_to_pressure():
    from vks_api.knowledge_prototype_review import run_wave

    released = threading.Event()
    visited = []

    def process(index):
        visited.append(index)
        if index == 0:
            assert released.wait(5)
        elif index == 2:
            released.set()
        return index == 1

    assert run_wave(range(6), 2, process, lambda: True)
    assert sorted(visited) == list(range(6))
    visited.clear()
    assert run_wave(range(6), 2, process, lambda: False)
    assert sorted(visited) == [0, 1]


@pytest.mark.parametrize("local", [True, False])
def test_snapshot_before_graph_and_only_isolate_local_sources(pilot, monkeypatch, local):
    from types import SimpleNamespace
    from vks_api import knowledge_maintenance_run as maintenance

    (service, _, _, _, _), jid, _ = setup(pilot, monkeypatch, "check")
    with service.db() as db:
        run = db.scalar(select(KnowledgeMaintenanceRun).where(KnowledgeMaintenanceRun.job_id == jid))
        run.checkpoint_json = {"pending_snapshot": True, "graphs_checked": True}

    batch = [
        ("release", "graph", SimpleNamespace(gap_id=str(i), key=str(i), question="Q", missing_evidence="source"))
        for i in range(9)
    ]
    monkeypatch.setattr(maintenance, "list_issues", lambda *a, **kw: batch)
    monkeypatch.setattr(maintenance.MaintenanceExecutor, "_blocked_sources",
                        lambda *args: {("graph", "0")} if local else set())
    monkeypatch.setattr(maintenance.MaintenanceExecutor, "_current_subject",
                        lambda *args: ("release", "graph", args[-1][2].key))
    monkeypatch.setattr("vks_api.assessment_inheritance.scoped_assessments", lambda *args, **kw: {})
    seen = []

    def collect(*args, **kwargs):
        with service.db() as db:
            cp = db.get(KnowledgeMaintenanceRun, run.id).checkpoint_json
            assert cp["release_id"] and not cp["pending_snapshot"]
        seen.append(1)
        raise DomainError("VKS_EVIDENCE_STALE", "scope changed", 412)

    monkeypatch.setattr(maintenance, "collect_evidence", collect)
    k.execute_job(service, jid)
    with service.db() as db:
        cp = db.get(KnowledgeMaintenanceRun, run.id).checkpoint_json
        assert cp["state"] == "conflict" and not cp.get("continuation")
        assert cp["totals"]["save_snapshot"] == 1 and len(seen) == 1
        assert cp["totals"].get("pending_graph_sources", 0) == int(local)

def test_refill_checks_remaining_capacity_before_scheduling():
    from vks_api.knowledge_prototype_review import run_wave

    processed = []
    def available(pending, waiting):
        assert len(pending) + len(waiting) <= 2
        return int(waiting[0] == 2)

    def process(item):
        processed.append(item)
        return True

    assert run_wave(range(8), 2, process, lambda: True, admit=available)
    assert sorted(processed) == [0, 1, 2]


def test_bulk_negative_scan_keeps_held_and_eligible_distinct(pilot, monkeypatch):
    from types import SimpleNamespace
    from vks_api import knowledge_maintenance_run as maintenance

    (service, _, _, _, _), jid, _ = setup(pilot, monkeypatch, "check")
    issues = [("release", "graph", SimpleNamespace(gap_id=str(i), key=str(i))) for i in range(10)]
    monkeypatch.setattr(maintenance, "list_issues", lambda *a, **kw: issues)
    monkeypatch.setattr(maintenance.MaintenanceExecutor, "_blocked_sources",
                        lambda *args: {("graph", str(i)) for i in range(9)})
    monkeypatch.setattr(maintenance.MaintenanceExecutor, "_current_subject",
                        lambda *args: ("release", "graph", args[-1][2].key))
    monkeypatch.setattr("vks_api.assessment_inheritance.scoped_assessments", lambda *args, **kw: {})
    held = maintenance.sha(maintenance.canonical(["graph", "5"]))
    monkeypatch.setattr("vks_api.graph_review_dispatch.pending_for_graphs", lambda *args: {held})
    monkeypatch.setattr(maintenance, "collect_evidence", lambda *a, **kw: pytest.fail("unexpected search"))
    k.execute_job(service, jid)
    with service.db() as db:
        cp = db.scalar(select(KnowledgeMaintenanceRun).where(KnowledgeMaintenanceRun.job_id == jid)).checkpoint_json
        assert cp["next_offset"] == 9 and cp["totals"]["pending_graph_sources"] == 8
        assert sum(x.get("code") == "REVIEW_DELIVERY_PENDING" for x in cp["steps"]) == 1
        assert not cp.get("model_calls")


def test_external_question_keeps_verified_body_through_apply(pilot, monkeypatch):
    monkeypatch.setattr("vks_api.documents.INLINE_LIMIT", 1)
    monkeypatch.setattr(pilot["service"], "catalogue_writes", True)
    ws, jid, _ = setup(pilot, monkeypatch, "check")
    service = ws[0]
    original = k.documents(ws)["Guide"]["entity_revision_id"]
    with service.db() as s:
        assert s.get(k.Revision, original).external_content_hash

    def answer(config, body):
        return k.response_for({"decisions": [{"key": "q1", "answerability": "answerable",
                              "reason": "Exact answer", "quotes": [k.QUOTE]}]}, config["protocol"], (32, 32), ())

    monkeypatch.setattr(k.ai_gateway, "request_model", answer)
    k.execute_job(service, jid)
    updated = k.documents(ws)["Guide"]["entity_revision_id"]
    with service.db() as s:
        hidden = s.scalar(select(Job.id).where(Job.project_id == ws[2], Job.kind == "graph_evolution_scan",
                                               Job.created_by != ws[1].id))
        assert hidden
        assert updated != original and k.QUOTE in s.get(k.Revision, updated).content
        cp = s.scalar(select(KnowledgeMaintenanceRun).where(KnowledgeMaintenanceRun.job_id == jid)).checkpoint_json
        assert cp["totals"]["document_tokens"] == 64
    assert hidden not in {job["id"] for job in service.workspace(ws[1], ws[2], ws[3])["jobs"]}
    with pytest.raises(DomainError) as denied:
        service.get_job(ws[1], hidden)
    assert denied.value.code == "VKS_NOT_FOUND"


@pytest.mark.parametrize("disconnect", [False, True])
def test_watch_repairs_references_without_browser_and_remembers_no_match(pilot, monkeypatch, disconnect):
    import json
    from vks_api.document_references import DocumentReferenceService
    from vks_api.knowledge_autopilot import control
    from vks_api.knowledge_maintenance_contracts import AutopilotCommand
    from uuid import uuid4

    owner, service, aid, pid, *_ = k._fixture(pilot)
    ws = service, owner, pid, aid, k.test_materials.MaterialService(service)
    text = "# Guide\n\n[Payment policy](lost.md)\n\n[Payment details](unknown.md)"
    text += "".join(f"\n\n[Payment option {i}](unknown{i}.md)" for i in range(8))
    k.install(ws, {"guide.md": text, "pay.md": "# Payment policy\n\nReceipt information."})
    k.test_business_graph_gap_ai.configure(service, pid)
    calls = []

    def model(config, body):
        data = json.loads(body["input"][1]["content"])
        nonlocal disconnect
        if disconnect and "Payment policy" in calls:
            disconnect = False
            raise k.ai_gateway.ModelNotSent("VKS_DEPENDENCY_UNAVAILABLE", "offline", 503, retryable=True)
        calls.append(data["link"])
        choice = next(i["id"] for i in data["candidates"] if i["document"] == "Payment policy")
        return k.response_for({"candidate": choice if data["link"] == "Payment policy" else None,
                               "reason": "Only match the policy."}, config["protocol"], (20, 10), ())

    monkeypatch.setattr(k.ai_gateway, "request_model", model)
    status = control(service, owner, pid, aid, AutopilotCommand(operation="check", analysis_set_id=aid,
                     expected_version=0), str(uuid4()))
    jid = status["recent"][0]["job_id"]
    from vks_api.jobs import reconcile
    for _ in range(6):
        reconcile(service)
        k.execute_job(service, jid)
        with service.db() as s:
            job = s.get(Job, jid)
            cp = s.get(KnowledgeMaintenanceRun, job.input_json["run_id"]).checkpoint_json
            if job.state == "retry_wait":
                from vks_api.models import now
                assert cp["reference_choices"]
                job.lease_until = now()
                continue
            assert job.state == "succeeded", job.error_json
            if not cp.get("continuation"):
                break
            from vks_api.models import now
            s.get(KnowledgeOriginEvent, cp["continuation"]).created_at = now()
        k.dispatch_events(service)
        with service.db() as s:
            jid = s.scalar(select(KnowledgeMaintenanceRun.job_id).where(KnowledgeMaintenanceRun.event_id == cp["continuation"]))
    assert not disconnect
    assert len(calls) == len(set(calls)) == 10
    assert cp["totals"]["references_fixed"] == 1 and cp["totals"]["reference_tokens"] == 300
    page = DocumentReferenceService(service).check(owner, pid, {"analysis_set_id": aid})
    assert page["summary"]["unresolved_reference_count"] == 9
    with service.db() as s:
        assert s.get(k.Revision, k.documents(ws)["Guide"]["entity_revision_id"]).content.strip() == text


def test_enabled_watch_catches_up_once_after_reference_upgrade(pilot):
    from uuid import uuid4

    from vks_api.knowledge_autopilot import control
    from vks_api.knowledge_maintenance import reconcile_watches
    from vks_api.knowledge_maintenance_contracts import AutopilotCommand

    owner, service, aid, pid, *_ = k._fixture(pilot)
    ws = service, owner, pid, aid, k.test_materials.MaterialService(service)
    k.install(ws, {"guide.md": "# Guide\n\n[Payment policy](lost.md)"})
    k.test_business_graph_gap_ai.configure(service, pid)
    status = control(service, owner, pid, aid, AutopilotCommand(operation="enable", analysis_set_id=aid,
                     expected_version=0), str(uuid4()))
    with service.db() as s:
        job = s.get(Job, status["recent"][0]["job_id"])
        job.state = "succeeded"
        run = s.get(KnowledgeMaintenanceRun, job.input_json["run_id"])
        run.checkpoint_json = {"state": "completed", "covered_version": job.input_json["expected_selection_version"]}
        s.flush()
        for _ in range(2):
            reconcile_watches(service, s)
            s.flush()
        event = s.scalars(select(KnowledgeOriginEvent).where(
            KnowledgeOriginEvent.project_id == pid, KnowledgeOriginEvent.kind == "watch_catchup")).one()
        assert event.inputs_json["watch"] == run.rule_id
        event_id = event.id
    k.dispatch_events(service)
    with service.db() as s:
        assert s.scalar(select(KnowledgeMaintenanceRun.id).where(KnowledgeMaintenanceRun.event_id == event_id))
