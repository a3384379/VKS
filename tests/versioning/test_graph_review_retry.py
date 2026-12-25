"""Deferred startup recovery must never become a periodic full scan."""

from contextlib import nullcontext
from threading import Event, Lock
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from vks_api import graph_review_maintenance as maintenance
from vks_api import graph_review_retry as retry
from vks_api import jobs
from vks_api.app import create_app
from vks_api.models import Idempotency
from vks_api.service import canonical, sha

from tests.versioning import test_graph_review_recovery as fixtures
from tests.versioning.test_gap_incremental import direct
from tests.versioning.test_graph_review_recovery import lose_decision

x, auto, materials, pilot = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot


@fixtures.pytestmark
def test_deferred_startup_waits_for_slot_then_rechecks_only_that_workspace(x, monkeypatch):
    direct(x)
    row = x.read()
    lose_decision(x, row["key"])
    calls = len(x.calls)
    key = sha(canonical(["example", row["gap_id"]]))
    with x.s.db() as s:
        s.add(Idempotency(project_id=x.pid, actor_id=x.o.id, operation="graph.gaps.inflight",
                          key=key, payload_hash=key, response_json={}))

    clock = [100]
    monkeypatch.setattr(retry, "monotonic", lambda: clock[0])
    app = create_app(x.s.data_dir, database_url=str(x.s.engine.url))
    service = app.state.service
    # Drive the real shared maintenance pool deterministically, without unrelated jobs.
    monkeypatch.setattr(service, "start_worker", lambda: None)
    try:
        with TestClient(app):
            queue = service.review_retry
            assert app.state.review_recovery["deferred"] == 1
            assert set(queue.pending) == {x.pid}
            scans = []
            original = maintenance.reconcile_reviews

            def scoped(service, **kwargs):
                scans.append(kwargs)
                return original(service, **kwargs)

            def advance(seconds):
                clock[0] += seconds
                queue.dispatch(service, jobs._submit_maintenance)
                if queue.running:
                    queue.running[1].result(timeout=15)
                    queue.dispatch(service, jobs._submit_maintenance)

            monkeypatch.setattr(maintenance, "reconcile_reviews", scoped)
            advance(5)
            assert not scans and queue.pending[x.pid].delay == 10
            with x.s.db() as s:
                s.delete(s.query(Idempotency).filter_by(project_id=x.pid, operation="graph.gaps.inflight", key=key).one())
            advance(9)
            assert not scans and x.read()["status"] == "待验证"
            advance(1)
            assert not queue.pending and not queue.running
            assert x.read()["verification_evidence"] == row["verification_evidence"]
            assert x.read()["status"] == "已核实" and len(x.calls) == calls
            advance(600)
            assert scans == [{"project_id": x.pid, "expected_analysis_set_id": x.aid, "apply": True}]
            assert app.state.review_recovery["restored"] == 0
        assert service.review_retry is None and service.maintenance_executor is None
    finally:
        service.engine.dispose()


def test_retry_never_schedules_errors_or_unconfirmed_or_new_work():
    queue = retry.ReviewRetry()
    for report in [{"inflight": 1, "errors": 1}, {"uncertain_send": 1}, {"incomplete": 1, "changed": 1},
                   {"deferred": 0, "inflight": 1}, {"storage_error": 1}]:
        queue.record("project", {"deferred": 1, **report}, aid="workspace")
    queue.collecting = False
    queue.record("late", {"deferred": 1, "inflight": 1}, aid="workspace")
    assert not queue.pending


def test_policy_cooldown_workspace_change_and_bounded_rechecks(monkeypatch):
    policy = {}
    scope = SimpleNamespace(analysis_set_id="workspace")
    session = SimpleNamespace(get=lambda *_: scope, scalar=lambda *_: policy)
    monkeypatch.setattr(retry, "ReadingService", lambda _: SimpleNamespace(db=lambda: nullcontext(session)))
    service = SimpleNamespace(stop=Event(), pipeline_lock=Lock(), maintenance_futures={})
    queue = retry.ReviewRetry()
    queue.record("project", {"deferred": 1, "model_policy_unavailable": 1}, aid="workspace")
    item = queue.pending["project"]
    checks = []

    def scan(*args, **kwargs):
        checks.append(kwargs)
        return {"deferred": 1, "lock_conflict": 1}

    monkeypatch.setattr(maintenance, "reconcile_reviews", scan)
    for _ in range(10):
        item = retry._recheck(service, item)
    assert not checks and item.delay == 300 and item.checks == 0
    policy.update(enabled=True, allow_external=True, model_id="selected")
    scope.analysis_set_id = "new"
    assert retry._recheck(service, item) is None and not checks
    scope.analysis_set_id = "workspace"
    for _ in range(retry._MAX_RECHECKS):
        item = retry._recheck(service, item)
    assert item is None and len(checks) == retry._MAX_RECHECKS

    queue.collecting = False
    service.stop.set()
    monkeypatch.setattr(retry, "monotonic", lambda: float("inf"))
    queue.dispatch(service, lambda *_: pytest.fail("dispatch after shutdown"))


def test_only_background_dispatcher_drives_deferred_recovery(monkeypatch):
    from vks_api import scan_pipeline
    from vks_api.versioning import schedule

    seen = []
    service = SimpleNamespace(review_retry=SimpleNamespace(dispatch=lambda *args: seen.append(args)))
    monkeypatch.setattr(jobs, "reconcile", lambda _: None)
    monkeypatch.setattr(scan_pipeline, "reconcile", lambda _: None)
    monkeypatch.setattr(schedule, "enqueue_due", lambda _: None)
    monkeypatch.setattr(jobs, "dispatch_pending", lambda _: None)
    monkeypatch.setattr(jobs, "dispatch_mode", lambda: "celery")
    jobs.run_pending(service)
    assert not seen
    jobs.run_pending(service, background=True)
    assert seen == [(service, jobs._submit_maintenance)]
