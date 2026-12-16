import json
from uuid import uuid4

import pytest

from tests.versioning import test_gap_audit as fixtures
from tests.versioning.test_gap_audit import ANSWER, ai_gateway, data, direct, inline, md, overview, response_for, two

x, auto, materials, pilot, pytestmark = (
    fixtures.x,
    fixtures.auto,
    fixtures.materials,
    fixtures.pilot,
    fixtures.pytestmark,
)


@pytest.mark.parametrize(
    "quote",
    [
        "共执行 79 项测试，全部通过。",
        "79 项测试全部通过。",
        "测试结果：79 项全部通过，实收记录共 20 张。",
        "源码依据已补充，79 项测试通过，20 张实收记录核对无误。",
        ANSWER,
    ],
    ids=["original", "count", "count_two", "counts_progress", "rule"],
)
def test_counts(x, monkeypatch, quote):
    def model(config, body):
        item = json.loads(body["input"][1]["content"])["gaps"][0]
        assert any(quote in t for t in item["excerpts"])
        return response_for(
            {
                "decisions": [
                    {"key": item["key"], "answerability": "answerable", "quotes": [quote], "reason": "模型认为充分"}
                ]
            },
            config["protocol"],
            (45, 60),
            (),
        )

    monkeypatch.setattr(ai_gateway, "request_model", model)
    _ev, _rid, g, *_ = direct(x, quote)
    assert (g["status"] == "已核实") == (quote == ANSWER)


@pytest.mark.parametrize(
    "action",
    [
        "超时后禁止通过渠道流水号回查原单的交易结果。",
        "超时后，禁止通过渠道流水号回查原单的交易结果。",
        "超时后不得通过渠道流水号回查原单的交易结果。",
        "超时后禁止通过渠道流水号回查原单的交易结果，改为人工处理。",
        "未超时禁止通过渠道流水号回查原单的交易结果。",
    ],
    ids=["original", "comma", "modal", "added", "unrelated"],
)
def test_scope(x, action):
    _ev, rid, _g, *_ = direct(x)

    def edit(graph):
        next(r for r in graph["steps"] if r["key"] == "secret_step").update(action=action)

    x.change(rid, edit)
    before = x.read()["status"]
    data(x.review())
    status = x.read()["status"]
    assert before == "待验证" and x.calls[-1][0]["target"]["action"] == action
    assert (status == "已核实") == action.startswith("未超时")


@pytest.mark.asyncio
async def test_company_mcp(x):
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

            a = await submit(first, ANSWER, "first-sdk")
            args = dict(**scope, graph_key="example", gap_ids=[first["gap_id"]], operation_id=str(uuid4()))
            assert (await call("reassess_business_graph_gaps", **args))["gap_count"] == 1
            b = await submit(other, "尚需确认通知方式。", "second-sdk")
            assert a == await submit(first, ANSWER, "first-sdk")
            assert (await call("reassess_business_graph_gaps", **args))["gap_count"] == 1
            now = await call("get_business_graph_gap", **scope, graph_key="example", gap_id=first["gap_id"])
            assert a["linked_gaps"] == b["linked_gaps"] == 1
            assert len(x.calls) == 1 and now["status"] == "已核实"
            assert now["verification_evidence"][0]["document_revision_id"] == b["links"][0]["document_revision_id"]


@pytest.mark.asyncio
async def test_mcp_patch(x):
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    from tests.ui.test_frontend_browser import live_api

    _ev, rid, g, _, _ = direct(x)
    assert g["status"] == "已核实"
    with live_api(x.p["web"].app) as url:
        async with (
            httpx.AsyncClient(headers=inline.inline_token(x.p), trust_env=False) as client,
            streamable_http_client(url + "/api/v3/site-mcp", http_client=client) as (rd, wr, _),
            ClientSession(rd, wr) as sdk,
        ):
            await sdk.initialize()

            async def call(name, **args):
                v = await sdk.call_tool(name, dict(project_id=x.pid, graph_key="example", **args))
                assert not v.isError, str(v.structuredContent)[:260]
                return v.structuredContent["data"]

            previous = await call("get_business_graph_authoring", release_id=rid)
            note = "源码依据已补充，79 项测试通过、20 张实收记录已归档。"
            args = {
                "release_id": rid,
                "base_graph_version": previous["graph_version"],
                "patch": {"gap_edits": {g["gap_id"]: {"progress_note": note}}},
            }
            stored = await call("save_business_graph", **args)
            again = await call("save_business_graph", **args)
            assert again["graph_version"] == stored["graph_version"]
            now = await call("get_business_graph_gap", analysis_set_id=x.aid, gap_id=g["gap_id"])
            assert (
                now["key"] == g["key"]
                and now["status"] == "已核实"
                and now["progress_note"] == note
                and len(x.calls) == 1
            )


@pytest.mark.parametrize(
    "quote",
    ["共执行 79 项测试，全部通过。", "测试结果：79 项全部通过，实收记录共 20 张。", ANSWER],
    ids=["count", "combined", "actual"],
)
def test_inline_only(x, monkeypatch, quote):
    two(x)
    x.snapshot("inline-only")
    g = x.read()
    receipt = data(md(x, overview(x), g, quote))
    assert receipt["linked_gaps"] == 1

    def model(config, body):
        item = json.loads(body["input"][1]["content"])["gaps"][0]
        assert any(quote in t for t in item["excerpts"])
        return response_for(
            {
                "decisions": [
                    {"key": item["key"], "answerability": "answerable", "quotes": [quote], "reason": "模型认为充分"}
                ]
            },
            config["protocol"],
            (45, 60),
            (),
        )

    monkeypatch.setattr(ai_gateway, "request_model", model)
    r = x.review(gap_ids=[g["gap_id"]], operation_id=str(uuid4()))
    current = x.read()
    saved = x.snapshot("after-review")
    frozen = next(t for t in overview(x, saved)["gaps"] if t["gap_id"] == g["gap_id"])
    assert r.status_code in (200, 422)
    assert current["status"] == frozen["status"]
    assert (current["status"] == "已核实") == (quote == ANSWER)


@pytest.mark.parametrize("source", [True, False])
def test_pending_state(x, source):
    two(x)
    x.snapshot("new-checklist")
    m = overview(x)
    assert m["checklist_release_id"] != m["source_release_id"]
    g = x.read()
    if source:
        m.update(checklist_release_id=m["source_release_id"], checklist_release_no=m["source_release_no"])
    receipt = data(md(x, m, g, ANSWER))
    assert receipt["linked_gaps"] == 1
    from tests.versioning.test_graph_auto_evolution import scene

    current = x.read()
    assert next(t for t in scene(x.auto)["gaps"] if t["key"] == g["key"])["status"] == current["status"]
    frozen = next(t for t in overview(x, x.snapshot("after-attach"))["gaps"] if t["gap_id"] == g["gap_id"])
    data(x.review(gap_ids=[g["gap_id"]]))
    assert current["status"] == frozen["status"] == receipt["links"][0]["status"] != "未补资料"
    assert ANSWER in str(x.calls) and x.read()["status"] == "已核实"
    assert next(t for t in scene(x.auto)["gaps"] if t["key"] == g["key"])["status"] == "已核实"
    assert overview(x)["gaps"][0]["gap_id"] == g["gap_id"]
