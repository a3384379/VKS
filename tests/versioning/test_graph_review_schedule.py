"""Event delivery and periodic reconciliation must agree on a pure restoration."""

from uuid import uuid4

import pytest
from vks_api.business_graphs import BusinessGraphService
from vks_api.graph_evolution import GraphEvolution
from vks_api.graph_evolution_models import GraphEvolutionEvent, GraphEvolutionRun, GraphEvolutionSchedule
from vks_api.graph_evolution_runs import GraphScanService
from vks_api.graph_evolution_scan_contracts import GraphScheduleInput
from vks_api.graph_evolution_schedule import configure, dispatch_graph_events
from vks_api.graph_review_maintenance import reconcile_reviews
from vks_api.models import Job, now

from tests.versioning import test_graph_review_recovery as fixtures
from tests.versioning.test_gap_incremental import data, direct
from tests.versioning.test_graph_review_recovery import lose_decision

x, auto, materials, pilot, pytestmark = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot, fixtures.pytestmark


@pytest.mark.parametrize("entry", ["reassess", "maintenance"])
def test_restore_does_not_reschedule_until_business_input_changes(x, entry):
    direct(x)
    row = x.read()
    lose_decision(x, row["key"])
    runs = GraphScanService(GraphEvolution(BusinessGraphService(x.s)))
    configure(runs, x.o, x.pid, x.aid, GraphScheduleInput(mode="shadow", engine="rules"), "review-schedule")

    def counts():
        with x.s.db() as s:
            policy = s.get(GraphEvolutionSchedule, x.pid)
            policy.next_check_at = now()
            return (
                s.query(GraphEvolutionRun).filter_by(project_id=x.pid).count(),
                s.query(GraphEvolutionEvent).filter_by(project_id=x.pid).count(),
                policy.last_input_sha256,
            )

    dispatch_graph_events(x.s)
    with x.s.db() as s:
        job = s.query(GraphEvolutionRun).filter_by(project_id=x.pid).one().job_id
    x.s.process_job(job)
    with x.s.db() as s:
        assert s.get(Job, job).state == "succeeded"
    before, calls = counts(), len(x.calls)
    if entry == "maintenance":
        assert reconcile_reviews(x.s, apply=True)["restored"] == 1
    else:
        data(x.review(operation_id=str(uuid4()), gap_ids=[row["gap_id"]]))
    assert counts() == before
    for _ in range(2):
        dispatch_graph_events(x.s)
        assert counts() == before
    assert len(x.calls) == calls
    x.change(x.snapshot("restored"), lambda graph: graph.update(title="新业务范围"))
    dispatch_graph_events(x.s)
    assert counts()[0] == before[0] + 1
