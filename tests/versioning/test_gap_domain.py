"""48 independent audit cases covering imports, snapshots, SDK and recovery."""

import json
from uuid import uuid4

import pytest

from tests.interactive.test_business_graph_authoring import authoring, save
from tests.versioning import test_gap_audit as f
from tests.versioning.test_gap_audit import ANSWER, ai_gateway, data, inline, md, overview, response_for, two
from tests.versioning.test_gap_closure import run_scan, states
from tests.versioning.test_gap_incremental import scan
from tests.versioning.test_graph_auto_evolution import scene

x, auto, materials, pilot, pytestmark = f.x, f.auto, f.materials, f.pilot, f.pytestmark


RULE = "4. 审批退款超时后进入渠道回查原单。"
BAN = "审批退款超时后禁止进入渠道回查原单。"


def edge_in_snapshot(x, version):
    return any(t["outcome"] == "渠道回查原单" for t in authoring(x.p, x.h, version)["graph"]["transitions"])


def edge(x):
    return [t for t in scene(x.auto)["transitions"] if t["outcome"] == "渠道回查原单"]


@pytest.mark.parametrize(
    "act,line,ok",
    [
        (BAN, RULE, False),
        (BAN, "4. 超时后进入渠道回查原单。", False),
        ("超时后禁止进入渠道回查原单。", RULE, False),
        ("审批退款超时前禁止进入渠道回查原单。", RULE, True),
        ("审批退款超时后不得进入渠道回查原单。", RULE, False),
        ("审批退款超时后禁止进入渠道回查原单。", "4. 审批退款超时后，进入渠道回查原单。", False),
        ("审批退款超时后禁止进入渠道回查原单。", "4. 审批退款超时后系统进入渠道回查原单。", False),
    ],
    ids=["both", "short-source", "short-step", "before", "alternate", "comma", "actor"],
)
def test_auto(x, act, line, ok):
    def edit(g):
        x.public(g)
        next(s for s in g["steps"] if s["key"] == "secret_step")["action"] = act

    x.change(x.frozen["release_id"], edit)
    x.snapshot("origin")
    run_scan(x, "document", line, overview(x))
    snap = x.snapshot("result")
    actual = states(x, snap)
    assert not x.calls
    assert (actual[0] == "已核实") == ok and bool(edge(x)) == ok


@pytest.mark.parametrize(
    "where", ["source", "destination", "destination_unrelated", "source_short", "destination_same"]
)
def test_author(x, where):
    run_scan(x, "document", RULE, overview(x))
    rid = x.snapshot("origin")
    assert x.read()["status"] == "已核实"
    ctx = authoring(x.p, x.h, rid)
    g = ctx["graph"]
    target = edge(x)[0]["to_step"]
    s = next(s for s in g["steps"] if s["key"] == (target if where.startswith("destination") else "secret_step"))

    s["action"] = {
        "source": BAN,
        "destination": BAN,
        "source_short": "超时后禁止进入渠道回查原单。",
        "destination_unrelated": "审批退款超时前禁止进入渠道回查原单。",
        "destination_same": "审批退款超时后进入渠道回查原单。",
    }[where]
    r = save(x.p, x.h, ctx, g)
    new = x.snapshot("edited")
    assert len(set(states(x, new))) == 1
    if where in ("source", "destination", "source_short"):
        assert r.status_code == 409
    else:
        assert r.status_code == 200


@pytest.mark.parametrize(
    "first",
    [
        "4. 审批退款超时后回查原单共执行 79 项测试，全部通过。",
        RULE,
        "4. 审批退款超时后必须记录退款原因。",
        "4. 审批退款超时后回查原单测试已完成。",
        "4. 审批退款超时后回查原单测试通过 79 项。",
        "4. 审批退款超时后回查原单的 20 张实收记录已归档。",
        "4. 审批退款超时后回查原单的 79 项自动化测试均已通过。",
        "4. 审批退款超时后回查原单的测试执行完毕。",
    ],
    ids=["count", "rule", "other_rule", "done", "tested", "records", "all", "done2"],
)
def test_second(x, first):
    x.change(x.frozen["release_id"], x.public)
    x.snapshot("checklist")
    mod = overview(x)
    g = x.read()
    run_scan(x, "supplement", first, mod)
    assert not x.calls
    rid = x.snapshot("scanned")
    current = x.read()
    assert current["gap_id"] == g["gap_id"] and len(set(states(x, rid))) == 1
    response = md(x, mod, g, ANSWER, "follow")

    assert data(response)["linked_gaps"] == 1
    result = x.review(gap_ids=[g["gap_id"]])
    assert result.status_code == 200 and x.read()["status"] == "已核实" and ANSWER in str(x.calls)
    if "测试" in first or "归档" in first or "记录退款原因" in first:
        assert current["status"] not in ("已核实", "未补资料")


@pytest.mark.parametrize("route", ["document", "supplement"])
@pytest.mark.parametrize(
    "sentence,expected",
    [
        ("审批退款超时后必须记录退款原因。", False),
        ("审批退款超时后必须通知财务人员。", False),
        ("审批退款超时后回查原单的 20 张实收记录已归档。", False),
        ("审批退款超时后回查原单测试已完成。", False),
        ("审批退款超时后回查原单共执行 79 项测试，全部通过。", False),
        ("审批退款超时后进入渠道回查原单。", True),
    ],
    ids=["reason", "notify", "receipt", "complete", "counts", "actual"],
)
def test_relevance(x, route, sentence, expected):
    x.change(x.frozen["release_id"], x.public)
    x.snapshot("first")
    run_scan(x, route, "4. " + sentence, overview(x))
    g = x.read()
    snap = x.snapshot("after")
    view = data(x.w.get(x.path + "overview", params={"analysis_set_id": x.aid}, headers=x.h))
    assert not x.calls
    assert len(set(states(x, snap))) == 1
    if not expected:
        assert not g.get("verification_evidence") and g["status"] != "已核实"
        data(x.review())
        assert view["gap_count"] == 1
    elif route == "document":
        assert any(sentence in row["claim"] for row in g["verification_evidence"])
        assert view["gap_count"] == 0
    else:
        assert g["status"] != "未补资料"


@pytest.mark.parametrize("next_mode", ["replace", "extend", "new_baseline", "second_question", "unchanged"])
def test_followup(x, next_mode):
    two(x)
    x.snapshot("checklist")
    old = overview(x)
    g = x.read()
    initial = data(md(x, old, g, RULE))
    src = initial["links"][0]["document_revision_id"]
    scan(x)
    version = x.snapshot("after-first")
    step = next(s for s in authoring(x.p, x.h, version)["graph"]["steps"] if s["key"] == "secret_step")
    assert any(k.startswith("evolution-") for k in step["evidence_keys"])
    current = overview(x)
    mod = current if next_mode == "new_baseline" else old
    other = next_mode == "second_question"
    q = current["gaps"][1 if other else 0]
    text = {
        "replace": ANSWER,
        "extend": RULE + "\n\n" + ANSWER,
        "unchanged": RULE,
        "new_baseline": ANSWER,
        "second_question": "退款后通知用户。",
    }[next_mode]
    receipt = data(md(x, mod, q, text, "next"))
    assert receipt["linked_gaps"] == 1
    scan(x)
    saved = x.snapshot("after-second")
    graph = authoring(x.p, x.h, saved)["graph"]
    newstep = next(s for s in graph["steps"] if s["key"] == "secret_step")
    old_refs = [
        r["key"] for r in graph["evidence"] if r["document_revision_id"] == src and r["key"] in newstep["evidence_keys"]
    ]
    if next_mode in ("replace", "extend", "second_question"):
        assert not old_refs
        assert not any(r["document_revision_id"] == src for r in graph["evidence"])
    assert x.read()["gap_id"] == g["gap_id"]
    resp = x.review(gap_ids=[g["gap_id"]])
    if next_mode == "replace":
        assert RULE not in str(x.calls) and not edge(x)
    if next_mode == "second_question":
        assert "退款后通知用户" not in str(x.calls) and edge(x)
    assert edge_in_snapshot(x, version)

    assert resp.status_code == 200
    if next_mode in ("replace", "extend", "new_baseline"):
        assert x.read()["status"] == "已核实"


@pytest.mark.parametrize("kind", ["plain", "branch", "extend", "next", "irrelevant", "record"])
@pytest.mark.asyncio
async def test_company_mcp(x, kind):
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    from tests.ui.test_frontend_browser import live_api

    two(x)
    x.snapshot("sdk-baseline")
    with live_api(x.p["web"].app) as url:
        async with (
            httpx.AsyncClient(headers=inline.inline_token(x.p), trust_env=False) as client,
            streamable_http_client(url + "/api/v3/site-mcp", http_client=client) as (rd, wr, _),
            ClientSession(rd, wr) as sdk,
        ):
            await sdk.initialize()
            tools = {t.name for t in (await sdk.list_tools()).tools}
            assert {
                "get_business_graph_gap",
                "import_business_graph_supplements",
                "reassess_business_graph_gaps",
            } <= tools

            async def call(name, **args):
                v = await sdk.call_tool(name, dict(project_id=x.pid, **args))
                assert not v.isError, str(v.structuredContent)[:300]
                return v.structuredContent["data"]

            scope = {"analysis_set_id": x.aid}
            view = await call("list_business_graphs", **scope)
            module = next(m for m in view["modules"] if m["graph_key"] == "example")
            rid, no = module["checklist_release_id"], module["checklist_release_no"]
            first, other = module["gaps"]

            async def submit(g, answer, key):
                text = f"""# 退款模块｜VKS 图谱资料补充

- 模块键 `example`
- 缺口清单 {no}（{rid}）
- {no} 原型定位标识 `{module["menu"]["page_ref"]}`

## 缺口 01 · {g["question"]}

- 缺口编号 `{g["key"]}`

### 结论与依据
{answer}
"""
                return await call(
                    "import_business_graph_supplements",
                    **scope,
                    documents=[{"filename": "example.md", "markdown": text}],
                    idempotency_key=key,
                )

            rule = "4. 审批退款超时后进入渠道回查原单。"
            first_text = {
                "plain": ANSWER,
                "irrelevant": "4. 审批退款超时后必须通知财务人员。",
                "record": "4. 审批退款超时后回查原单的 20 张实收记录已归档。",
            }.get(kind, rule)
            get = dict(**scope, graph_key="example", gap_id=first["gap_id"])

            def params():
                return dict(**scope, graph_key="example", gap_ids=[first["gap_id"]], operation_id=str(uuid4()))

            a = await submit(first, first_text, "one")
            assert a["linked_gaps"] == 1
            scan(x)
            current = await call("get_business_graph_gap", **get)
            if kind in ("irrelevant", "record"):
                assert current["status"] != "已核实"
                return
            if kind in ("plain", "next"):
                await call("reassess_business_graph_gaps", **params())
            b = await submit(
                other if kind in ("plain", "next") else first,
                "尚需确认通知方式。"
                if kind in ("plain", "next")
                else (rule + "\n\n" if kind == "extend" else "") + ANSWER,
                "two",
            )
            assert b["linked_gaps"] == 1
            scan(x)
            now = await call("get_business_graph_gap", **get)
            assert now["gap_id"] == current["gap_id"]
            result = await sdk.call_tool("reassess_business_graph_gaps", dict(project_id=x.pid, **params()))

            assert not result.isError
            end = await call("get_business_graph_gap", **get)
            if kind != "next":
                assert end["status"] == "已核实"


@pytest.mark.parametrize("condition", ["审批退款超时后", "审批退款超时前"])
def test_branch_context(x, monkeypatch, condition):
    x.change(x.frozen["release_id"], x.public)
    quote = "审批退款超时后进入渠道回查原单。"
    run_scan(x, "document", "4. " + quote, overview(x))
    rid = x.snapshot("original")
    ctx = authoring(x.p, x.h, rid)
    graph = ctx["graph"]
    edge = next(t for t in graph["transitions"] if t["outcome"] == "渠道回查原单")
    ban = condition + "禁止进入渠道回查原单。"
    next(t for t in graph["steps"] if t["key"] == edge["to_step"])["action"] = ban
    res = save(x.p, x.h, ctx, graph)
    if condition.endswith("后"):
        assert res.status_code == 409
        return
    assert res.status_code == 200

    def model(config, body):
        item = json.loads(body["input"][1]["content"])["gaps"][0]
        assert quote in str(item["excerpts"])
        assert any(
            p["destination"]["action"] == ban and p["transition"]["condition"] == edge["condition"]
            for p in item["target"]["paths"]
        )
        d = {"key": item["key"], "answerability": "answerable", "quotes": [quote], "reason": "原文提及渠道"}
        return response_for({"decisions": [d]}, config["protocol"], (45, 60), ())

    monkeypatch.setattr(ai_gateway, "request_model", model)
    data(x.review(gap_ids=[x.read()["gap_id"]]))
    after = x.snapshot("after")
    retained = authoring(x.p, x.h, after)["graph"]
    assert edge in retained["transitions"] and set(states(x, after)) == {"已核实"}


@pytest.mark.parametrize("mode", ["fresh_first", "after_error", "same_bytes"])
def test_recovery(x, mode, monkeypatch):
    from vks_api.business_graph_supplements import GraphSupplements

    two(x)
    x.snapshot("baseline")
    old = overview(x)
    g = x.read()
    run_scan(x, "supplement", "4. 审批退款超时后进入渠道回查原单。", old)
    x.snapshot("initial")
    if mode != "fresh_first":
        # Simulate a pre-migration writer. A real stale graph must still return
        # 412 before the operator applies the repair plan.
        with monkeypatch.context() as legacy:
            legacy.setattr(GraphSupplements, "_relocate", lambda *args: None)
            assert data(md(x, old, g, ANSWER, "same"))["linked_gaps"] == 1
        scan(x)
        r = x.review(gap_ids=[g["gap_id"]])
        assert r.status_code == 412 and r.json()["error"]["code"] == "VKS_EVIDENCE_STALE"
        x.snapshot("after-error")
    rep = data(x.w.post(x.p["prefix"] + "/supplements/repair", headers=x.h, json={"analysis_set_id": x.aid}))
    if mode != "fresh_first":
        assert rep["relocated"] == [g["key"]] and not rep["unresolved"] and not rep["applied"]
        assert x.review(gap_ids=[g["gap_id"]]).status_code == 412
        applied = data(
            x.w.post(
                x.p["prefix"] + "/supplements/repair",
                headers=x.h,
                json={"analysis_set_id": x.aid, "expected_plan": rep["plan"]},
            )
        )
        assert applied["applied"] and not edge(x)
        assert x.review(gap_ids=[g["gap_id"]]).status_code == 200 and x.read()["status"] == "已核实"
        x.snapshot("repaired")
    assert (
        data(
            md(
                x,
                overview(x),
                x.read(),
                ANSWER if mode != "same_bytes" else "4. 审批退款超时后进入渠道回查原单。",
                "fresh",
            )
        )["linked_gaps"]
        == 1
    )
    scan(x)
    r = x.review(gap_ids=[g["gap_id"]])
    assert r.status_code == 200
