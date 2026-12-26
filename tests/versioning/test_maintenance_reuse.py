from types import SimpleNamespace as Obj
from uuid import uuid4

import pytest
from vks_api.assessment_inheritance import scoped_assessments
from vks_api.knowledge_assessments import latest_assessments, matches_model_inputs, save_assessment
from vks_api.knowledge_maintenance_run import (
    EvidenceCollect,
    MaintenanceExecutor,
    SearchControl,
    collect_evidence,
    gap_model_config,
    graph_question,
    require_current_evidence_pack,
    resolve_scope,
)

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_acceptance import prepare
from tests.versioning.test_gap_incremental import ANSWER
from tests.versioning.test_graph_review_recovery import direct, overview

x, auto, materials, pilot, pytestmark = (
    fixtures.x,
    fixtures.auto,
    fixtures.materials,
    fixtures.pilot,
    fixtures.pytestmark,
)


@pytest.mark.parametrize("active", [True, False])
def test_repeated_claim(x, active):
    if active:
        direct(x)
    else:
        prepare(x, ANSWER)
    module = overview(x)
    g = x.read()
    subject = module["source_release_id"], module["graph_key"], g["key"]
    w = MaintenanceExecutor(x.s, str(uuid4()), 1)
    w.refresh_sources = True
    w._record_step = lambda *a, **k: None
    claims = []

    def stop(*args):
        claims.append(1)

    w._claim_model = stop
    request = EvidenceCollect(
        analysis_set_id=x.aid,
        question=g["question"],
        max_items=16,
        max_total_chars=8000,
        page_size=8,
        max_page_chars=3600,
    ).model_dump(mode="json", exclude_none=True)
    pid = x.pid
    page = collect_evidence(x.s, x.o, pid, request, control=SearchControl(background=True))
    settings = gap_model_config(x.s, x.o, pid, background=True)
    with x.s.db() as s:
        pack = require_current_evidence_pack(x.s, s, x.o, pid, page["pack_id"])
        gap, refs = graph_question(x.s, s, x.o, pid, *subject)
        eligible = w._approved(s, x.o, pid, settings, refs, pack["items"])
        assert eligible
        receipt = save_assessment(
            x.s,
            s,
            x.o,
            pid,
            {
                "graph_release_id": subject[0],
                "graph_key": subject[1],
                "gap_key": subject[2],
                "pack_id": page["pack_id"],
                "answerability": "insufficient",
                "reason": "仍缺业务回执。",
                "quotes": [],
            },
            model_config=settings,
            used_item_ids={item["item_id"] for item in eligible},
        )
    with x.s.db() as s:
        _, _, scope = resolve_scope(x.s, s, x.o, pid, {"analysis_set_id": x.aid})
        raw = latest_assessments(x.s, s, x.o, pid, [subject], active={subject})[subject]
        assert raw["assessment_id"] == receipt["assessment_id"]
        assert matches_model_inputs(x.s, s, x.o, pid, raw, gap, refs, eligible, settings)
        vis = scoped_assessments(x.s, s, x.o, pid, [subject], aid=x.aid)
    cfg = Obj(actions={"collect_evidence", "reevaluate"}, conditions=Obj(assessment_origin={"service_model"}))
    r = w._assessment(pid, x.aid, x.o, cfg, scope, {}, {"rule_id": str(uuid4())}, (*subject[:2], gap))
    assert not claims and r["assessment_id"] == receipt["assessment_id"]
    assert bool(vis) != active
