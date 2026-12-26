import json

import pytest
from vks_api.association_inference import response_for
from vks_api.models import Idempotency
from vks_api.service import DomainError

from tests.interactive import test_business_graph_supplements as fixtures
from tests.interactive.test_business_graph_gap_ai import configure
from tests.interactive.test_business_graph_supplements import (
    GraphSupplements,
    ai_gateway,
    current_gap,
    gap,
    manifest,
    supplement_release,
    writer,
)

materials, pilot, use_test_data_directory = fixtures.materials, fixtures.pilot, fixtures.use_test_data_directory


@pytest.mark.parametrize("fault", ["timeout", "failed_save", "successful", "invalid", "private"])
def test_auto_reopen(pilot, monkeypatch, fault):
    graph, pending = current_gap(pilot, "Visible question")
    release_id = graph["release_id"]
    pid = pilot["raw"]["project_id"]
    s = pilot["service"]
    answer = "审批通过后回写同一笔原实收单。"
    source = supplement_release(
        pilot,
        {
            "answer.md": manifest("example", release_id, graph["release_no"], graph["menu"]["page_ref"])
            + gap(pending["key"], "待验证").replace("人工记录，保留待验证。", answer)
        },
    )
    h = writer(pilot)
    url = pilot["prefix"]
    assert (
        pilot["web"]
        .post(url + "/supplements", headers=h, json={"source_release_id": source["id"], "filenames": ["answer.md"]})
        .is_success
    )
    configure(s, pid)
    calls = []

    def fake(c, b):
        calls.append(b)
        if fault == "timeout":
            raise DomainError(
                "VKS_DEPENDENCY_UNAVAILABLE", "simulated timeout", 503, details={"failure_class": "timeout"}
            )
        items = json.loads(b["input"][1]["content"])["gaps"]
        return response_for(
            {
                "decisions": [
                    {"key": i["key"], "sufficient": fault == "invalid", "reason": "还缺明确回写条件", "quote": ""}
                    for i in items
                ]
            },
            c["protocol"],
            (40, 55),
            (),
        )

    monkeypatch.setattr(ai_gateway, "request_model", fake)

    def fail(*a, **k):
        raise DomainError("VKS_STORAGE_ERROR", "storage fail", 503)

    def click():
        return pilot["web"].post(url + "/gaps/assessment", headers=h, json={"release_id": release_id})

    with monkeypatch.context() as m:
        if fault == "failed_save":
            m.setattr(GraphSupplements, "save_coverage", fail)
        if fault == "private":

            def fail_write(*a, **kw):
                raise OSError("private storage unavailable")

            m.setattr("vks_api.evaluation_dispatch.write_private_file", fail_write)
        r = click()
    assert len(calls) == 1, (r.status_code, r.text[:90])
    r2 = click()
    with s.db() as db:
        states = [r.state for r in db.query(ai_gateway.ModelUsage).filter_by(project_id=pid)]
        events = db.query(Idempotency).filter(Idempotency.operation == "evaluation.coverage").count()
    assert len(calls) == 1 and events == 1 and len(states) == 1
    assert (r.status_code, r2.status_code) == {
        "timeout": (503, 409),
        "failed_save": (503, 200),
        "successful": (200, 200),
        "invalid": (422, 422),
        "private": (503, 409),
    }[fault]
