import json
from copy import deepcopy
from uuid import uuid4

import pytest

from tests.interactive.test_business_graph_authoring import authoring
from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_incremental import (
    ANSWER,
    ai_gateway,
    data,
    direct,
    gaps,
    inline,
    overview,
    response_for,
    template,
    two,
)
from tests.versioning.test_gap_review_dependencies import link

x, auto, materials, pilot, pytestmark = (
    fixtures.x,
    fixtures.auto,
    fixtures.materials,
    fixtures.pilot,
    fixtures.pytestmark,
)


def test_recreate(x):
    rid = x.frozen["release_id"]
    x.change(rid, x.public)
    link(x)
    data(x.review())
    old = x.read()
    assert old["status"] == "已核实"
    cache = []

    def drop(g):
        cache.extend(deepcopy(g["gaps"]))
        g["gaps"] = []

    x.change(rid, drop)
    x.change(rid, lambda g: g.update(gaps=cache, title="重新开始"))
    new = x.read()
    assert old["gap_id"] != new["gap_id"]
    assert new["status"] == "未补资料"
    x.calls.clear()
    data(x.review(gap_ids=[new["gap_id"]]))
    assert ANSWER not in str(x.calls)


def test_alias(x):
    ev, rid, g, *_ = direct(x)
    assert g["status"] == "已核实"
    new, _ = x.submit(rid, {**ev, "key": "another"})
    assert new["status"] == "已核实"
    assert len(x.calls) == 1


@pytest.mark.parametrize(
    "action", ["超时后禁止通过渠道流水号回查原单的交易结果。", "禁止通过渠道流水号回查原单的交易结果。"]
)
def test_action(x, action):
    _ev, rid, _g, *_ = direct(x)

    def edit(graph):
        next(row for row in graph["steps"] if row["key"] == "secret_step").update(action=action)

    x.change(rid, edit)
    before = x.read()["status"]
    data(x.review())
    assert before == "待验证" and x.calls[-1][0]["target"]["action"] == action
    assert x.read()["status"] != "已核实"


def test_bad_operation(x):
    two(x)
    op = str(uuid4())
    r = x.review(gap_ids=["0" * 64], operation_id=op)
    t = x.review(gap_ids=["0" * 64], operation_id=op)
    assert r.status_code == t.status_code == 404 and not x.calls


def test_scope_switch(x):
    rid = x.frozen["release_id"]
    x.change(rid, x.public)
    link(x)
    data(x.review())

    def edit(g):
        next(r for r in g["steps"] if r["key"] == "secret_step")["action"] = "仅对线下现金退款打印凭证"

    x.change(rid, edit)
    x.calls.clear()
    data(x.review())
    assert ANSWER not in str(x.calls)


def md(x, mod, g, answer, key="md"):
    rid = mod["checklist_release_id"] or mod["source_release_id"]
    no = mod["checklist_release_no"] or mod["source_release_no"]
    text = f"""# 退款模块｜VKS 图谱资料补充

- 模块键 `example`
- 缺口清单 {no}（{rid}）
- {no} 原型定位标识 `{mod["menu"]["page_ref"]}`

## 缺口 01 · {g["question"]}

- 缺口编号 `{g["key"]}`

### 结论与依据
{answer}
"""
    return inline.submit(
        x.p,
        inline.body(x.p, {"example.md": text}, key=key, version=inline.workspace(x.p)[-1]),
        inline.inline_token(x.p),
    )


@pytest.mark.parametrize("value", ["<写明问题的答案，并提供关键原文或实现及其出处>", "- ", ""])
def test_placeholder(x, value):
    two(x)
    before = inline.workspace(x.p)
    r = md(x, overview(x), x.read(), value)
    assert r.status_code == 422 and before == inline.workspace(x.p)


def test_reused_old_template(x):
    two(x)
    mod = overview(x)
    original = mod["gaps"][0]
    rid = mod["source_release_id"]
    cache = []

    def drop(g):
        cache.append(g["gaps"].pop(0))

    x.change(rid, drop)
    x.change(rid, lambda g: g["gaps"].insert(0, cache[0]))
    new = x.read()
    assert new["gap_id"] != original["gap_id"]
    r = md(x, mod, original, ANSWER)
    assert r.status_code == 412


def test_cross_baseline(x):
    two(x)
    first = overview(x)
    data(md(x, first, x.read(), ANSWER, "a"))
    data(x.review(gap_ids=[x.read()["gap_id"]]))
    assert x.read()["status"] == "已核实"
    for _ in range(2):
        summary = data(x.w.get(x.path + "overview", headers=x.h, params={
            "analysis_set_id": x.aid, "summary": True, "construction": True,
        }))
        assert summary["closed_gap_count"] == 1 and summary["gap_count"] == 1
    second = x.snapshot("version2")
    v = overview(x)
    assert v["checklist_release_id"] == second
    data(md(x, v, v["gaps"][1], "第二项已提供通知用户说明。", "b"))
    assert x.read()["status"] == "已核实"


def test_alias_saved(x):
    ev, rid, g, *_ = direct(x)
    other = {**ev, "key": "different"}
    res, _ = x.submit(rid, other, reassess=False)
    ctx = authoring(x.p, x.h, rid)["graph"]
    assert "different" not in ctx["gaps"][0]["evidence_keys"] and g["status"] == res["status"]
    assert res["status"] == "已核实"


def test_changed_scope_and_new(x):
    rid = x.frozen["release_id"]
    x.change(rid, x.public)
    link(x)
    data(x.review())

    def edit(g):
        next(r for r in g["steps"] if r["key"] == "secret_step")["action"] = (
            "超时后禁止通过渠道流水号回查原单的交易结果。"
        )

    x.change(rid, edit)
    x.snapshot("after-change")
    m = overview(x)
    data(md(x, m, x.read(), "根据新规则，遇到超时一律转为线下对账。", "new"))
    x.calls.clear()
    data(x.review())
    assert ANSWER not in str(x.calls) and "转为线下对账" in str(x.calls)
    assert x.read()["status"] != "已核实"


@pytest.mark.parametrize(
    "quote",
    [
        "已补充源码依据、79 项测试结果和 20 张实收记录。",
        "共执行 79 项测试，全部通过。",
        "<写明问题的答案，并提供关键原文或实现及其出处>",
        ANSWER,
    ],
)
def test_weak_quote(x, monkeypatch, quote):
    def model(config, body):
        g = json.loads(body["input"][1]["content"])["gaps"][0]
        assert quote in str(g["excerpts"])
        return response_for(
            {
                "decisions": [
                    {"key": g["key"], "answerability": "answerable", "reason": "已提供依据", "quotes": [quote]}
                ]
            },
            config["protocol"],
            (45, 60),
            (),
        )

    monkeypatch.setattr(ai_gateway, "request_model", model)
    _ev, _rid, g, *_ = direct(x, quote)
    assert (g["status"] == "已核实") == (quote == ANSWER)


def test_concurrent_invalid_scope(x, monkeypatch):
    two(x)
    first = x.read()
    rid = overview(x)["source_release_id"]
    old = ai_gateway.request_model
    sent = []

    def model(config, body):
        g = json.loads(body["input"][1]["content"])["gaps"][0]
        sent.append(g["key"])
        if len(sent) == 1:

            def change(graph):
                graph["gaps"][0]["missing_evidence"] += "，另需退款后对账"

            x.change(rid, change)
            assert first["gap_id"] == x.read()["gap_id"]
            r = x.review(gap_ids=[first["gap_id"]], operation_id=str(uuid4()))
            assert r.status_code == 409
        return old(config, body)

    monkeypatch.setattr(ai_gateway, "request_model", model)
    r = x.review(gap_ids=[first["gap_id"]], operation_id=str(uuid4()))
    assert r.status_code == 412 and len(sent) == 1


def test_ambiguous_array(x):
    rid = x.frozen["release_id"]

    def setup(g):
        x.public(g)
        g["gaps"].append({**g["gaps"][0], "missing_evidence": "门店报错"})

    x.change(rid, setup)
    before = {g["gap_id"] for g in gaps(x)}

    def edit(g):
        for row in g["gaps"]:
            row["missing_evidence"] += "应补充渠道号"

    ctx = authoring(x.p, x.h, rid)
    edit(ctx["graph"])
    r = x.w.put(
        x.p["prefix"] + "/example/authoring",
        headers=x.h,
        json={"release_id": rid, "base_graph_version": ctx["graph_version"], "patch": {"gaps": ctx["graph"]["gaps"]}},
    )
    after = {g["gap_id"] for g in gaps(x)}
    assert r.status_code == 412 and before == after, "ambiguous save changed the original ID set"


def test_exact_duplicate(x):
    x.change(x.frozen["release_id"], x.public)
    rid = x.frozen["release_id"]

    def edit(graph):
        x.public(graph)
        graph["gaps"].append(deepcopy(graph["gaps"][0]))

    ctx = authoring(x.p, x.h, rid)
    edit(ctx["graph"])
    save = x.w.put(
        x.p["prefix"] + "/example/authoring",
        headers=x.h,
        json={"release_id": rid, "base_graph_version": ctx["graph_version"], "patch": {"gaps": ctx["graph"]["gaps"]}},
    )
    assert save.status_code == 422
    assert len(authoring(x.p, x.h, rid)["graph"]["gaps"]) == len(gaps(x)) == 1


def test_replay_after_b(x):
    two(x)
    module = overview(x)
    g = x.read()
    text = inline.supplement(
        {**module, "release_id": module["source_release_id"], "release_no": module["source_release_no"]},
        g["key"],
        "待补资料",
    ).replace("人工记录，保留待验证。", ANSWER)
    body = inline.body(x.p, {"example.md": text}, key="original", version=inline.workspace(x.p)[-1])
    h = inline.inline_token(x.p)
    first = data(inline.submit(x.p, body, h))
    template(x, [(1, "通知用户采用短信。")], "second")
    before = inline.workspace(x.p)
    repeated = inline.submit(x.p, body, h)
    assert data(repeated) == first and before == inline.workspace(x.p)


@pytest.mark.parametrize("known", [True, False])
def test_review_failure_receipt(x, monkeypatch, known):
    from vks_api.service import DomainError

    two(x)
    sent = []

    def fail(*args):
        sent.append(1)
        error = ai_gateway.ModelNotSent if known else DomainError
        raise error("VKS_DEPENDENCY_UNAVAILABLE", "模型异常", 503)

    monkeypatch.setattr(ai_gateway, "request_model", fail)
    args = {"gap_ids": [x.read()["gap_id"]], "operation_id": str(uuid4())}
    assert x.review(**args).status_code == 503
    again = x.review(**args)
    assert again.status_code == (503 if known else 409)
    assert len(sent) == 1


def test_counts_are_evidence_only_for_quantity_questions(x):
    from vks_api.graph_proofs import substantive_quote

    assert substantive_quote("共执行 79 项测试，全部通过。", "执行了多少项测试？")
    assert not substantive_quote("共执行 79 项测试，全部通过。", "退款超时后如何处理？")
