import json

import pytest

from tests.interactive.test_business_graph_authoring import writer
from tests.versioning import test_gap_review_dependencies as fixtures
from tests.versioning.test_gap_review_dependencies import (
    ANSWER,
    Revision,
    ai_gateway,
    data,
    import_document,
    inline,
    response_for,
)

x, auto, materials, pilot, pytestmark = (
    fixtures.x,
    fixtures.auto,
    fixtures.materials,
    fixtures.pilot,
    fixtures.pytestmark,
)


def overview(x, rid=None):
    params = {"release_id": rid} if rid else {"analysis_set_id": x.aid}
    v = data(x.w.get(x.path + "overview", headers=x.h, params=params))
    return next(m for m in v["modules"] if m["graph_key"] == "example")


def gaps(x):
    return overview(x)["gaps"]


def state(g):
    return (g["status"], g.get("review_detail"), g.get("review_notice"))


def direct(x, text=ANSWER):
    ev, pkg = x.add_doc(text)
    rid = x.snapshot("fresh")
    x.change(rid, x.public)
    result, form = x.submit(rid, ev)
    return ev, rid, result, form, pkg


def two(x):
    def edit(g):
        x.public(g)
        g["gaps"].append(
            {
                "question": "如何通知用户？",
                "target_key": "after",
                "missing_evidence": "通知方式",
                "evidence_keys": ["public"],
            }
        )

    x.change(x.frozen["release_id"], edit)
    saved = x.snapshot("two")
    x.change(saved, lambda g: g.update(title="新版"))
    assert len(gaps(x)) == 2


def test_changed_action(x):
    _ev, rid, g, _form, _pkg = direct(x)
    assert g["status"] == "已核实"

    def edit(graph):
        next(row for row in graph["steps"] if row["key"] == "secret_step").update(action="禁止渠道回查，改为关闭交易")

    x.change(rid, edit)
    before = state(x.read())
    res = x.review()
    assert before[0] == "待验证" and res.status_code == 200
    assert x.read()["status"] == "待验证" and "禁止渠道回查" in str(x.calls[-1])


@pytest.mark.parametrize(
    "extra",
    [
        "超时后禁止通过渠道流水号回查原单的交易结果。",
        "- 超时后禁止通过渠道流水号回查原单的交易结果。",
        "1. 超时后禁止通过渠道流水号回查原单的交易结果。",
        "超时后不得通过渠道流水号回查原单的交易结果。",
    ],
)
def test_markdown(x, extra):
    _ev, _rid, g, _form, _pkg = direct(x, ANSWER + "\n" + extra)
    assert g["status"] != "已核实"


def test_progress(x, monkeypatch):
    ev, rid, g, _form, _pkg = direct(x)

    def weak(config, body):
        pytest.fail("进度变化不应调用模型")

    monkeypatch.setattr(ai_gateway, "request_model", weak)
    after, _ = x.submit(rid, ev, progress_note="已补充需求说明")
    assert after["progress_note"] == "已补充需求说明"
    assert after["status"] == g["status"]


def test_repeat_insufficient(x):
    ev, rid, g, form, _pkg = direct(x, "当前只有流程图，还缺少规则详情。")
    again, f = x.submit(rid, ev)
    assert g["status"] == again["status"] == "待补资料" and f["base_graph_version"] != form["base_graph_version"]
    assert len(x.calls) == 1


def test_frozen_negative(x):
    _ev, _rid, g, _f, pkg = direct(x, "当前只有流程图，还缺少规则详情。")
    prior = x.snapshot("before-negative-change")
    job = import_document(x.auto, "# 渠道处理\n\n已更新业务说明。\n", package_id=pkg["package_id"])
    x.s.process_job(job)
    before = state(x.read())
    saved = x.snapshot("newneg")
    frozen = state(overview(x, saved)["gaps"][0])
    assert g["status"] == "待补资料" and before[0] == "待验证"
    assert before == frozen
    assert state(overview(x, prior)["gaps"][0]) == state(g)
    assert g["assessment_state"]["answerability"] == "insufficient"
    assert overview(x, prior)["gaps"][0]["assessment_state"]["validity"] == "current"
    assert x.read()["assessment_state"]["validity"] == "stale"
    assert overview(x, saved)["gaps"][0]["assessment_state"]["validity"] == "stale"


def scan(x):
    from sqlalchemy import select
    from vks_api.models import Job

    with x.s.db() as db:
        jobs = list(
            db.scalars(
                select(Job.id).where(
                    Job.project_id == x.pid,
                    Job.kind == "graph_evolution_scan",
                    Job.input_json["auto_graph"]["source"].as_string() == "supplement",
                )
            )
        )
    assert jobs
    for jid in jobs:
        with x.s.db() as db:
            if db.get(Job, jid).state == "succeeded":
                continue
        x.s.process_job(jid)
        with x.s.db() as db:
            assert db.get(Job, jid).state == "succeeded"


def template(x, entries, key, *, replay=False):
    mod = overview(x)
    rid = mod["source_release_id"]
    no = mod["source_release_no"]
    md = f"# 退款模块｜VKS 图谱资料补充\n\n- 模块键 `example`\n- 缺口清单 {no}（{rid}）\n- {no} 原型定位标识 `{mod['menu']['page_ref']}`\n"
    for n, answer in entries:
        g = mod["gaps"][n]
        md += f"\n## 缺口 {n + 1:02d} · {g['question']}\n\n- 缺口编号 `{g['key']}`\n\n### 结论与依据\n{answer}\n"
    body = inline.body(x.p, {"example.md": md}, key=key, version=inline.workspace(x.p)[-1])
    headers = inline.inline_token(x.p)
    res = inline.submit(x.p, body, headers)
    if replay:
        before = inline.workspace(x.p)
        # A new token is a different caller, so its stale selection must fail.
        assert inline.submit(x.p, body, inline.inline_token(x.p)).status_code == 412
        repeated = inline.submit(x.p, body, headers)
        assert data(repeated)["source_release_id"] == data(res)["source_release_id"]
        assert before == inline.workspace(x.p)
    return data(res)


@pytest.mark.parametrize("batch", [True, False])
def test_real_template(x, batch):
    two(x)
    a = (0, ANSWER)
    b = (1, "退款后短信通知用户。")
    if not batch:
        template(x, [a], "one")
        scan(x)
        data(x.review(gap_ids=[x.read()["gap_id"]]))
        assert x.read()["status"] == "已核实"
    saved = x.snapshot("before-final")
    last = template(x, [a, b] if batch else [b], "two")
    scan(x)
    with x.s.db() as db:
        doc = db.get(Revision, str(last["links"][0]["document_revision_id"]))
        assert ANSWER in doc.content and b[1] in doc.content
    before = state(x.read())
    if not batch:
        assert before[0] == "已核实"
    x.calls.clear()
    result = data(x.review(gap_ids=[x.read()["gap_id"]]))
    old = overview(x, saved)
    assert result["gap_count"] == 1
    assert (old["gaps"][0]["status"] == "已核实") == (not batch)
    assert x.read()["status"] == "已核实" and ANSWER in str(x.calls)


@pytest.mark.parametrize("kind", ["same", "new", "changed"])
def test_actual_ui_prompt(x, kind):
    import subprocess
    from uuid import uuid4

    from vks_api.models import Release

    def edit(g):
        x.public(g)
        if kind == "new":
            g["gaps"].append(
                {
                    "question": "如何通知用户？",
                    "target_key": "after",
                    "missing_evidence": "通知方式",
                    "evidence_keys": ["public"],
                }
            )
        if kind == "changed":
            g["gaps"][0]["missing_evidence"] += "。还需支付渠道配置。"

    x.change(x.frozen["release_id"], edit)
    new = x.snapshot("after")
    with x.s.db() as db:
        new_no = db.get(Release, new).release_no
    view = data(x.w.get(x.path + "overview", params={"analysis_set_id": x.aid}, headers=x.h))
    js = """import { buildBusinessGraphGapPrompt } from './apps/studio/src/businessGraphGapPrompt.ts';
import {readFileSync} from 'node:fs';
const input=JSON.parse(readFileSync(0,'utf8'));
const prompt=buildBusinessGraphGapPrompt(input,'demo','demo');
console.log(prompt.split('```json')[1].split('```')[0]);"""
    m = json.loads(
        subprocess.check_output(
            ["node", "--experimental-strip-types", "--input-type=module", "-e", js], input=json.dumps(view), text=True
        )
    )["modules"][0]
    g = m["gaps"][-1]

    def send(rid, no, key):
        md = f"# 退款模块｜VKS 图谱资料补充\n\n- 模块键 `{m['graph_key']}`\n- 缺口清单 {no}（{rid}）\n- {no} 原型定位标识 `{m['menu']['page_ref']}`\n\n## 缺口 01 · {g['question']}\n\n- 缺口编号 `{g['key']}`\n\n### 结论与依据\n{ANSWER}\n"
        return inline.submit(
            x.p,
            inline.body(x.p, {"example.md": md}, key=key, version=inline.workspace(x.p)[-1]),
            inline.inline_token(x.p),
        )

    r = send(m["release_id"], m["release_no"], "normal")
    assert r.is_success and m["release_id"] == new and m["release_no"] == new_no
    args = {"gap_ids": [g["gap_id"]], "operation_id": str(uuid4())}
    review = x.review(**args)
    assert ANSWER in str(x.calls)
    if kind == "new":
        # The UI selected the new notification question. The same lookup
        # evidence must reach review, but cannot close a different question.
        assert review.status_code == 422
        details = review.json()["error"]["details"]
        assert details["citation_issue"] == "insufficient_support"
        assert details["coverage_issue"] == "requirement"
        assert details["missing_requirements"] != ["通知方式"]
        status = data(x.review(**args, status_only=True))["operation_status"]
        assert status["citation_diagnostics"][g["gap_id"]]["coverage_issue"] == "requirement"
        assert not status["safe_to_retry"] and not status["result_persisted"]
        assert next(item for item in gaps(x) if item["gap_id"] == g["gap_id"])["status"] != "已核实"
    else:
        data(review)


def test_sibling_identity(x):
    x.change(x.frozen["release_id"], x.public)
    original = x.read()

    def edit(g):
        g["gaps"].append({**g["gaps"][0], "missing_evidence": "另一个配置项的回查规则"})

    x.change(x.frozen["release_id"], edit)
    now = next(g for g in gaps(x) if g["key"] == original["key"])
    r = x.w.post(x.path + "detail", headers=x.h, json={**x.scope, "gap_id": original["gap_id"]})
    assert r.status_code == 200 and now["gap_id"] == original["gap_id"]
    assert len({item["gap_id"] for item in gaps(x)}) == 2


def test_policy_identity(x):
    rid = x.frozen["release_id"]

    def edit(g):
        g["gaps"] = [
            {
                "question": "何时回写",
                "target_key": "start",
                "missing_evidence": "公开范围",
                "evidence_keys": ["public"],
            },
            {
                "question": "何时回写",
                "target_key": "start",
                "missing_evidence": "另一范围",
                "evidence_keys": ["private"],
            },
        ]

    x.change(rid, edit)
    high = next(g for g in gaps(x) if g["missing_evidence"] == "公开范围")
    low = data(
        x.w.get(x.path + "overview", params={"analysis_set_id": x.aid}, headers=writer(x.p, can_read_sources=False))
    )["modules"][0]["gaps"]
    assert high["gap_id"] == low[0]["gap_id"]


def test_second_model_fails(x, monkeypatch):
    two(x)
    n = []

    def partial(config, body):
        i = json.loads(body["input"][1]["content"])["gaps"][0]
        n.append(i["key"])
        decisions = (
            [{"key": i["key"], "answerability": "insufficient", "reason": "第一项已完成，缺渠道号", "quotes": []}]
            if len(n) == 1
            else []
        )
        return response_for({"decisions": decisions}, config["protocol"], (45, 60), ())

    monkeypatch.setattr(ai_gateway, "request_model", partial)
    r = x.review()
    assert r.status_code == 200 and len(n) == 2
    assert any(g.get("review_notice") for m in data(r)["modules"] for g in m["gaps"])
    assert any(g.get("review_detail") == "第一项已完成，缺渠道号" for g in gaps(x))


def test_disjoint_change(x, monkeypatch):
    _ev, rid, g, _form, _pkg = direct(x)
    original = ai_gateway.request_model

    def reply(config, body):
        res = original(config, body)
        x.change(rid, lambda graph: graph.update(title="只改图谱标题"))
        return res

    monkeypatch.setattr(ai_gateway, "request_model", reply)
    r = x.review(gap_ids=[g["gap_id"]])
    assert r.status_code == 412 and x.read()["status"] == "已核实"


def test_repeated_independent_imports(x, monkeypatch):
    import os

    count = int(os.getenv("VKS_GAP_SEQUENCE_LENGTH", "4"))
    monkeypatch.setenv("VKS_GRAPH_EVOLUTION_RUNS", "0")

    def edit(graph):
        x.public(graph)
        graph["gaps"] = [dict(graph["gaps"][0], question=f"渠道{i}超时后如何回查原单？") for i in range(count)]

    x.change(x.frozen["release_id"], edit)
    rid = x.snapshot("sequence")
    x.change(rid, lambda graph: graph.update(title="连续补充"))
    ids = [g["gap_id"] for g in gaps(x)]
    for i, identity in enumerate(ids):
        receipt = template(x, [(i, ANSWER)], f"sequence-{i}", replay=(i + 1) % 10 == 0)
        assert receipt["linked_gaps"] == 1
        data(x.review(gap_ids=[identity]))
        states = gaps(x)
        assert [g["gap_id"] for g in states] == ids
        assert sum(g["status"] == "已核实" for g in states) == i + 1 == len(x.calls)
        assert all(
            g["verification_evidence"][0]["document_revision_id"] == receipt["links"][0]["document_revision_id"]
            for g in states[: i + 1]
        )
        if (i + 1) % 5 == 0:
            saved = x.snapshot(f"checkpoint-{i}")
            x.s.engine.dispose()
            assert [g["status"] for g in overview(x, saved)["gaps"]] == [g["status"] for g in states]


def test_operation_replay_and_key_reuse(x):
    from uuid import uuid4

    two(x)
    operation_id = str(uuid4())
    ids = [x.read()["gap_id"]]
    data(x.review(gap_ids=ids, operation_id=operation_id))
    data(x.review(gap_ids=ids, operation_id=operation_id))
    assert len(x.calls) == 1
    assert x.review(operation_id=operation_id).status_code == 409
    assert len(x.calls) == 1


def test_binding_repair_dry_run_and_apply(x):
    from vks_api.business_graph_supplements import GraphSupplements
    from vks_api.business_graphs import BusinessGraphService

    two(x)
    supplements = GraphSupplements(BusinessGraphService(x.s))
    template(x, [(0, ANSWER)], "first")
    data(x.review(gap_ids=[x.read()["gap_id"]]))
    with x.s.db() as s:
        old = supplements._store(x.pid, s).links[0]
    template(x, [(1, "退款后通知用户。")], "second")
    with x.s.db() as s:
        current = supplements._store(x.pid, s)
        current.links = [old if item.gap_key == old.gap_key else item for item in current.links]
        assert supplements._publish_index(s, x.o, x.pid, current)

    def repair(**extra):
        return x.w.post(
            x.p["prefix"] + "/supplements/repair",
            headers=inline.inline_token(x.p),
            json={"analysis_set_id": x.aid, **extra},
        )

    preview = data(repair())
    assert not preview["applied"] and preview["relocated"] == [old.gap_key]
    assert repair(expected_plan="0" * 64).status_code == 412
    assert data(repair(expected_plan=preview["plan"]))["applied"]
    assert not data(repair())["relocated"]
    assert x.read()["status"] == "已核实" and len(x.calls) == 1


def test_binding_failure_rolls_back_managed_import(x, monkeypatch):
    from vks_api.business_graph_supplements import GraphSupplements
    from vks_api.service import DomainError

    two(x)
    before = inline.workspace(x.p)
    module = overview(x)
    text = inline.supplement(
        {**module, "release_id": module["source_release_id"], "release_no": module["source_release_no"]},
        x.read()["key"],
        "待补资料",
    )
    body = inline.body(x.p, {"example.md": text})
    headers = inline.inline_token(x.p)

    def fail(*args):
        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "中断", 503)

    with monkeypatch.context() as patch:
        patch.setattr(GraphSupplements, "_publish_index", fail)
        assert inline.submit(x.p, body, headers).status_code == 503
    assert before == inline.workspace(x.p)
    assert data(inline.submit(x.p, body, headers))["linked_gaps"] == 1


def test_single_gap_edit_keeps_identity_and_invalidates_only_scope(x):
    from tests.interactive.test_business_graph_authoring import authoring

    two(x)
    first, sibling = gaps(x)
    rid = overview(x)["source_release_id"]

    def edit(identity, **change):
        context = authoring(x.p, x.h, rid)
        return x.w.put(
            x.p["prefix"] + "/example/authoring",
            headers=x.h,
            json={
                "release_id": rid,
                "base_graph_version": context["graph_version"],
                "patch": {"gap_edits": {identity: change}},
            },
        )

    assert edit("0" * 64, question="已改题目").status_code == 412
    data(edit(first["gap_id"], progress_note="已补充 79 项测试结果"))
    assert gaps(x)[0]["key"] == first["key"]
    data(edit(first["gap_id"], question="渠道流水如何回查？"))
    changed, other = gaps(x)
    assert other == sibling and changed["gap_id"] == first["gap_id"]
    assert changed["key"] != first["key"] and changed["review_reason"] == "scope_changed"
    assert not x.calls


@pytest.mark.parametrize("change", ["action", "empty"])
def test_reject_stale_or_empty_template_before_writing(x, change):
    two(x)
    module = overview(x)
    text = inline.supplement(
        {**module, "release_id": module["source_release_id"], "release_no": module["source_release_no"]},
        x.read()["key"],
        "待补资料",
    )
    if change == "action":

        def edit(graph):
            next(r for r in graph["steps"] if r["key"] == "secret_step")["action"] = "禁止渠道回查"

        x.change(module["source_release_id"], edit)
    else:
        text = text.split("### 可用于图谱的结论")[0]
    before = inline.workspace(x.p)
    res = inline.submit(x.p, inline.body(x.p, {"example.md": text}), inline.inline_token(x.p))
    assert res.status_code == (412 if change == "action" else 422)
    assert before == inline.workspace(x.p) and not x.calls


def test_save_direct_evidence_before_review(x):
    ev, _ = x.add_doc()
    rid = x.snapshot("direct")
    x.change(rid, x.public)
    result, _ = x.submit(rid, ev, reassess=False)
    assert result["status"] == "待验证" and not x.calls
    data(x.review(gap_ids=[result["gap_id"]]))
    assert x.read()["status"] == "已核实" and len(x.calls) == 1


def test_overlapping_review_has_one_sender(x, monkeypatch):
    from uuid import uuid4

    two(x)
    ids = [x.read()["gap_id"]]
    original = ai_gateway.request_model
    overlaps = []

    def reply(config, body):
        if not overlaps:
            overlaps.append(None)
            overlaps[0] = x.review(gap_ids=ids, operation_id=str(uuid4())).status_code
        return original(config, body)

    monkeypatch.setattr(ai_gateway, "request_model", reply)
    data(x.review(gap_ids=ids, operation_id=str(uuid4())))
    assert overlaps == [409] and len(x.calls) == 1
    data(x.review(gap_ids=ids, operation_id=str(uuid4())))
    assert len(x.calls) == 2


def test_crash_slot_requires_new_explicit_review(x):
    from uuid import uuid4

    from vks_api.models import Idempotency
    from vks_api.service import canonical, sha

    two(x)
    gap = x.read()
    key = sha(canonical(["example", gap["key"]]))
    with x.s.db() as db:
        db.add(
            Idempotency(
                project_id=x.pid,
                actor_id=str(uuid4()),
                operation="graph.gaps.inflight",
                key=key,
                payload_hash=key,
                response_json={},
                created_at="2000-01-01T00:00:00Z",
            )
        )
    assert x.review(gap_ids=[gap["gap_id"]]).status_code == 409
    assert not x.calls
    data(x.review(gap_ids=[gap["gap_id"]], operation_id=str(uuid4())))
    assert len(x.calls) == 1


def test_limited_submit_reports_save_and_skipped_review(x):
    from vks_api.models import Artifact

    from tests.interactive.test_business_graph_authoring import authoring
    from tests.versioning.test_gap_review_dependencies import link

    ev, _ = x.add_doc("补充新的支付方式。")
    rid = x.snapshot("fresh")
    x.change(rid, x.public)
    link(x)
    data(x.review())
    assert x.read()["status"] == "已核实"
    citation = x.read()["verification_evidence"][0]
    with x.s.db() as db:
        sec = db.get(Revision, citation["section_revision_id"])
        art = db.get(Artifact, sec.artifact_id)
        art.metadata_json = {**art.metadata_json, "requires_trace_read": True}
    tok = x.s.create_token(
        x.o, x.pid, {"name": "partial", "scopes": ["knowledge:read", "knowledge:edit", "source:read"]}
    )
    h = {"Authorization": f"Bearer {tok['token']}"}
    ctx = authoring(x.p, h, rid)
    g = x.read()
    form = dict(
        **x.scope,
        release_id=rid,
        base_graph_version=ctx["graph_version"],
        gap_id=g["gap_id"],
        gap_key=g["key"],
        evidence=[ev],
    )
    r = x.w.post(x.path + "evidence", headers=h, json=form)
    result = data(r)
    assert "证据已保存" in result["review_notice"] and "未完成" in result["review_notice"]
    assert ANSWER not in r.text and len(x.calls) == 1
    assert x.read()["status"] == "待验证"


def test_pending_first_answer_relocated_before_review(x):
    two(x)
    template(x, [(0, ANSWER)], "first")
    scan(x)
    last = template(x, [(1, "退款后通知用户。")], "second")
    scan(x)
    assert not x.calls
    data(x.review(gap_ids=[x.read()["gap_id"]]))
    first = x.read()
    assert first["status"] == "已核实" and len(x.calls) == 1
    assert first["verification_evidence"][0]["document_revision_id"] == last["links"][0]["document_revision_id"]


def test_retry_failed_question_only(x, monkeypatch):
    two(x)
    model = ai_gateway.request_model
    seen = []

    def respond(config, body):
        item = json.loads(body["input"][1]["content"])["gaps"][0]
        seen.append(item["key"])
        if len(seen) == 2:
            return response_for({"decisions": []}, config["protocol"], (45, 60), ())
        return model(config, body)

    monkeypatch.setattr(ai_gateway, "request_model", respond)
    result = data(x.review())
    failed = [g["gap_id"] for m in result["modules"] for g in m["gaps"] if g.get("review_notice")]
    assert len(failed) == 1
    data(x.review(gap_ids=failed))
    assert len(seen) == 3 and seen[0] != seen[1] == seen[2]


@pytest.mark.parametrize("order", ["reverse", "batch", "shuffle"])
def test_independent_answer_order(x, monkeypatch, order):
    import os
    import random

    count = int(os.getenv("VKS_GAP_SEQUENCE_LENGTH", "4"))
    monkeypatch.setenv("VKS_GRAPH_EVOLUTION_RUNS", "0")

    def edit(graph):
        x.public(graph)
        graph["gaps"] = [dict(graph["gaps"][0], question=f"渠道{i}超时后如何回查原单？") for i in range(count)]

    x.change(x.frozen["release_id"], edit)
    rid = x.snapshot("sequence")
    x.change(rid, lambda graph: graph.update(title="连续补充"))
    ids = [g["gap_id"] for g in gaps(x)]
    indices = list(range(count))
    if order == "reverse":
        indices.reverse()
    if order == "shuffle":
        random.Random(20261215).shuffle(indices)
    size = {"reverse": 1, "batch": count, "shuffle": 3}[order]
    for start in range(0, count, size):
        batch = indices[start : start + size]
        receipt = template(x, [(i, ANSWER) for i in batch], f"{order}-{start}")
        assert receipt["linked_gaps"] == len(batch)
        data(x.review(gap_ids=[ids[i] for i in batch]))
        assert len(x.calls) == start + len(batch)
    current = gaps(x)
    assert [g["gap_id"] for g in current] == ids
    assert all(g["status"] == "已核实" for g in current)
    assert all(
        g["verification_evidence"][0]["document_revision_id"] == receipt["links"][0]["document_revision_id"]
        for g in current
    )
    assert sorted(item["key"] for batch in x.calls for item in batch) == sorted(g["key"] for g in current)


@pytest.mark.parametrize(
    ("key", "field"),
    [
        ("example", "default_scenario_key"),
        ("entry_module", "label"),
        ("secret_step", "action"),
        ("finish", "condition"),
        ("effect", "timing"),
        ("amount", "label"),
        ("normal", "applicability"),
        ("handoff", "basis"),
    ],
)
def test_business_context_and_invalidation_for_every_target(x, key, field):
    from copy import deepcopy

    from vks_api.business_graph_contracts import BusinessGraphInput
    from vks_api.business_graph_generation import review_contexts, review_targets, target_context

    raw = deepcopy(x.p["raw"])
    raw["gaps"][0]["target_key"] = key
    raw["impacts"] = [
        {
            "key": "handoff",
            "scenario_key": "normal",
            "source_step_key": "start",
            "target_graph_key": "finance",
            "target_scenario_key": "normal",
            "target_label": "财务",
            "kind": "handoff",
            "label": "转交财务",
            "condition": "支付成功",
            "basis": "交易结果",
            "timing": "次日",
            "status": "documented",
            "evidence_keys": ["public"],
        }
    ]
    before = BusinessGraphInput.model_validate(raw)
    after = before.model_copy(deep=True)

    def target(graph):
        return graph if key == graph.graph_key else review_targets(graph)[key]

    value = after.scenarios[1].key if key == "example" else "仅限当天退款"
    setattr(target(after), field, value)
    after = BusinessGraphInput.model_validate(after.model_dump())
    assert review_contexts(before) != review_contexts(after)
    assert target_context(before, target(before)) != target_context(after, target(after))
    assert value in target_context(after, target(after)).values()
    assert after.gaps[0].evidence_keys == ["public"]


def test_three_questions_five_reviews(x, monkeypatch):
    monkeypatch.setenv("VKS_GRAPH_EVOLUTION_RUNS", "0")

    def create(graph):
        x.public(graph)
        graph["gaps"] = [dict(graph["gaps"][0], question=f"渠道{i}超时后如何回查原单？") for i in range(3)]

    x.change(x.frozen["release_id"], create)
    rid = x.snapshot("start")
    x.change(rid, lambda g: g.update(title="核实三题"))
    ids = [g["gap_id"] for g in gaps(x)]
    history = {}

    def check(count, calls, save=None):
        view = gaps(x)
        assert [g["gap_id"] for g in view] == ids
        assert sum(g["status"] != "已核实" for g in view) == count
        assert len(x.calls) == calls
        if save:
            history[x.snapshot(save)] = [g["status"] for g in view]

    def answer(index, value, key):
        template(x, [(index, value)], key)
        data(x.review(gap_ids=[ids[index]]))

    check(3, 0)
    answer(0, ANSWER, "first")
    check(2, 1, "S1")
    answer(1, "渠道编号需要补充。", "second")
    check(2, 2)
    x.change(rid, lambda g: g.update(title="新标题"))
    x.s.engine.dispose()
    template(x, [(1, "渠道编号需要补充。")], "same-second")
    check(2, 2, "S2")
    answer(0, ANSWER + "\n- 超时后禁止通过渠道流水号回查原单的交易结果。", "opposite")
    check(3, 3, "S3")
    answer(0, ANSWER, "corrected")
    check(2, 4)
    answer(1, ANSWER, "complete")
    check(1, 5, "S4")
    for saved, expected in history.items():
        assert [g["status"] for g in overview(x, saved)["gaps"]] == expected
    check(1, 5)
