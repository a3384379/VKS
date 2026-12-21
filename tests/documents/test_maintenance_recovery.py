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
    owner, s, aid, pid, web, auth, pre, mut = k._fixture(pilot)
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


@pytest.mark.parametrize("failure", ["not_sent", "timeout", "rate_limit", "pause"])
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
        if failure == "rate_limit":
            raise DomainError(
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
        if failure == "timeout":
            assert job.state == "failed" and not job.lease_until
            return
        assert job.state == "retry_wait" and job.lease_until > now()
        if failure == "rate_limit":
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
    ws, j, mut = setup(pilot, monkeypatch, "check")
    s, owner, pid, aid, manager = ws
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
        assert inputs.get("window_calls", 0) <= 32
        assert (delay >= 60) == ((i + 1) % 7 == 0)
    assert next_window(run, {"window_started": future(-901)}, {}, 1)[0] >= 60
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
