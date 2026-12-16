"""Observe state, actual edges and citations across import, scan, review and snapshots."""

import pytest
from vks_api.graph_gap_rules import rejection
from vks_api.models import Job

from tests.interactive.test_business_graph_authoring import authoring, save
from tests.versioning import test_gap_audit as fixtures
from tests.versioning.test_gap_audit import ANSWER, data, direct, md, overview
from tests.versioning.test_gap_incremental import scan
from tests.versioning.test_graph_auto_evolution import import_document, scene

x, auto, materials, pilot, pytestmark = (
    fixtures.x,
    fixtures.auto,
    fixtures.materials,
    fixtures.pilot,
    fixtures.pytestmark,
)


def states(x, saved):
    return [x.read()["status"], scene(x.auto)["gaps"][0]["status"], overview(x, saved)["gaps"][0]["status"]]


def run_scan(x, route, text, module):
    if route == "supplement":
        receipt = data(md(x, module, x.read(), text))
        assert receipt["linked_gaps"] == 1 and x.read()["status"] == receipt["links"][0]["status"]
        scan(x)
    else:
        job = import_document(x.auto, "# 渠道回查\n\n" + text + "\n")
        x.s.process_job(job)
        with x.s.db() as db:
            assert db.get(Job, job).state == "succeeded"


@pytest.mark.parametrize("route", ["document", "supplement"])
@pytest.mark.parametrize("modal", ["禁止", "不得", "严禁"])
def test_conflicting_branch_cannot_be_written_or_counted(x, route, modal):
    def prohibit(graph):
        x.public(graph)
        step = next(r for r in graph["steps"] if r["key"] == "secret_step")
        step["action"] = f"审批退款超时后{modal}进入渠道回查原单。"

    x.change(x.frozen["release_id"], prohibit)
    original = x.snapshot("original")
    gap = x.read()
    run_scan(x, route, "4. 审批退款超时后进入渠道回查原单。", overview(x))
    assert not x.calls
    saved = x.snapshot("scanned")
    assert "已核实" not in states(x, saved)
    for params in ({}, {"gap_ids": [gap["gap_id"]]}):
        result = data(x.review(**params))
        assert result["gap_count"] == 1
        assert not any(t.get("outcome") == "渠道回查原单" for t in scene(x.auto)["transitions"])
    assert overview(x, original)["gaps"][0]["status"] == gap["status"]
    assert "已核实" not in states(x, saved)


@pytest.mark.parametrize("report", ["通过率达到 100%", "共执行 79 项测试。全部通过。", "全部通过"])
def test_statistics_do_not_change_scope_or_prevent_next_submission(x, report):
    x.change(x.frozen["release_id"], x.public)
    x.snapshot("checklist")
    module, gap = overview(x), x.read()
    run_scan(x, "supplement", "4. 审批退款超时后回查原单测试" + report, module)
    saved = x.snapshot("pending")
    assert states(x, saved) == ["待补资料"] * 3
    assert x.read()["gap_id"] == gap["gap_id"]
    assert data(md(x, module, gap, ANSWER, "next"))["linked_gaps"] == 1
    data(x.review(gap_ids=[gap["gap_id"]]))
    assert states(x, saved) == ["已核实", "已核实", "待补资料"]
    assert states(x, x.snapshot("resolved")) == ["已核实"] * 3


def test_direct_edit_cannot_create_conflicting_condition(x):
    x.s.process_job(import_document(x.auto, "# 渠道回查\n\n4. 审批退款超时后进入渠道回查原单。\n"))
    saved = x.snapshot("applied")
    ctx = authoring(x.p, x.h, saved)
    graph = ctx["graph"]
    assert any(t.get("outcome") == "渠道回查原单" for t in graph["transitions"])
    next(r for r in graph["steps"] if r["key"] == "secret_step")["action"] = "审批退款超时后禁止进入渠道回查原单。"
    assert save(x.p, x.h, ctx, graph).status_code == 409
    assert authoring(x.p, x.h, saved)["graph_version"] == ctx["graph_version"]


@pytest.mark.parametrize("action", ["超时后，系统禁止", "超时后禁止重发申请、"])
def test_direct_reassessment_checks_actor_and_enumeration(x, action):
    _, rid, gap, *_ = direct(x)

    def edit(g):
        next(r for r in g["steps"] if r["key"] == "secret_step")["action"] = (
            action + "通过渠道流水号回查原单的交易结果。"
        )

    x.change(rid, edit)
    data(x.review(gap_ids=[gap["gap_id"]]))
    assert states(x, x.snapshot("reviewed")) == ["待验证"] * 3
    assert rejection("如何查询原单？", ["超时后提交渠道流水号并查询原交易记录。"]) is None
