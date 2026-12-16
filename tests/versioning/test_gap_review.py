import pytest

from tests.interactive.test_business_graph_authoring import authoring, writer
from tests.versioning import test_graph_auto_evolution as fixtures
from tests.versioning.test_graph_auto_evolution import data, import_document

auto, materials, pilot = fixtures.auto, fixtures.materials, fixtures.pilot


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
@pytest.mark.parametrize("change", ["punctuation", "progress", "evidence", "scope"])
def test_question_identity(auto, change):
    p, pid, aid, _, _, versions, _ = auto
    service = p["service"]
    service.process_job(import_document(auto, "# 渠道回查\n\n4. 审批退款超时时进入渠道回查原单。\n"))
    rid = versions.save_workspace(p["owner"], pid, {"name": "已核实", "analysis_set_id": aid}, "proof")["release_id"]
    headers = writer(p)
    ctx = authoring(p, headers, rid)
    gaps = ctx["graph"]["gaps"]

    def read(**params):
        view = data(p["web"].get(p["prefix"] + "/gaps/overview", params=params))
        g = next(m for m in view["modules"] if m["graph_key"] == "example")["gaps"][0]
        return g["status"], g["key"], g["gap_id"], view["gap_count"]

    before = read(analysis_set_id=aid)
    assert before[0] == "已核实"
    if change == "evidence":
        gaps[0]["evidence_keys"].append(
            next(i["key"] for i in ctx["graph"]["evidence"] if i["key"] not in gaps[0]["evidence_keys"])
        )
    else:
        gaps[0]["missing_evidence"] += {
            "punctuation": "。",
            "progress": "。已补源码依据、79 项测试结果和 20 张实收记录。",
            "scope": "。仍需补充二次冲正结果。",
        }[change]
    data(
        p["web"].put(
            p["prefix"] + "/example/authoring",
            headers=headers,
            json={"release_id": rid, "base_graph_version": ctx["graph_version"], "patch": {"gaps": gaps}},
        )
    )
    after = read(analysis_set_id=aid)
    assert before == read(release_id=rid) and before[2] == after[2]
    if change == "scope":
        assert before[1] != after[1] and after[-1] == 1
    else:
        assert before == after


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_review_without_graph_edits(auto, monkeypatch):
    from vks_api import graph_gap_review as review

    p, _, aid, _, _, _, frozen = auto
    web, headers = p["web"], writer(p)
    path = p["prefix"] + "/gaps/"
    scope = {"analysis_set_id": aid, "graph_key": "example"}

    def read():
        view = data(web.get(path + "overview", headers=headers, params={"analysis_set_id": aid}))
        return next(m for m in view["modules"] if m["graph_key"] == "example")["gaps"][0]

    gap = read()
    query = {**scope, "gap_id": gap["gap_id"]}
    assert data(web.post(path + "detail", headers=headers, json=query))["key"] == gap["key"]
    monkeypatch.setattr(review, "gap_model_config", lambda *a, **kw: {"allow_source": True})
    assert web.post(path + "reassess", headers=headers, json=scope).status_code == 403
    monkeypatch.setattr(review.GraphSupplements, "_may_send", staticmethod(lambda *args: True))

    def decide(*args, **kw):
        kw["preflight"]()
        item = args[-1][0]
        return {item["key"]: {"answerability": "insufficient", "reason": "缺少渠道回查规则", "quotes": []}}

    monkeypatch.setattr(review, "evaluate_gap_materials", decide)
    assert data(web.post(path + "reassess", headers=headers, json=scope))["gap_count"] == 1
    assert read()["review_detail"] == "缺少渠道回查规则"
    quote = "审批退款超时时进入渠道回查原单。"
    job = import_document(auto, "# 渠道回查\n\n4. " + quote + "\n")
    p["service"].process_job(job)
    assert read()["status"] == "已核实"

    def answer(*args, **kw):
        kw["preflight"]()
        item = args[-1][0]
        assert any(quote in text for text in item["excerpts"])
        return {item["key"]: {"answerability": "answerable", "reason": "已找到原单回查规则", "quotes": [quote]}}

    monkeypatch.setattr(review, "evaluate_gap_materials", answer)
    explicit = {**scope, "gap_ids": [gap["gap_id"]]}
    assert data(web.post(path + "reassess", headers=headers, json=explicit))["gap_count"] == 0
    assert read()["review_detail"] == "已找到原单回查规则"
    assert (
        data(web.get(path + "overview", headers=headers, params={"release_id": frozen["release_id"]}))["gap_count"] == 1
    )

    def change_during_review(*args, **kw):
        decisions = answer(*args, **kw)
        import_document(auto, "# 变更记录\n\n审批退款超时处理规则变更。", "changed.md")
        return decisions

    monkeypatch.setattr(review, "evaluate_gap_materials", change_during_review)
    response = web.post(path + "reassess", headers=headers, json=explicit)
    assert response.status_code == 412, response.text
    assert read()["review_detail"] == "已找到原单回查规则"


@pytest.mark.asyncio
@pytest.mark.parametrize("auto", ["gap"], indirect=True)
async def test_sdk_submit_then_reassess(auto, monkeypatch):
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from sqlalchemy import select
    from vks_api import graph_gap_review as review
    from vks_api.models import Revision

    from tests.ui.test_frontend_browser import live_api

    p, pid, aid, _, _, versions, _ = auto
    service = p["service"]
    quote = "退款操作超过时限时，使用渠道流水号查询原始订单的最终状态。"
    job = import_document(auto, "# 渠道回查\n\n" + quote + "\n")
    service.cancel_job(p["owner"], job, pid=pid)
    rid = versions.save_workspace(p["owner"], pid, {"name": "待核实", "analysis_set_id": aid}, "fresh")["release_id"]
    headers = writer(p)
    ctx = authoring(p, headers, rid)
    with service.db() as s:
        from vks_api.models import Entity

        def revision(kind):
            return s.scalar(
                select(Revision)
                .join(Entity, Entity.id == Revision.entity_id)
                .where(Entity.type == kind, Revision.project_id == pid, Revision.content.contains(quote))
            )

        doc, section = revision("document"), revision("section")
        evidence = {
            "key": "receipt",
            "document_revision_id": doc.id,
            "section_revision_id": section.id,
            "content_sha256": section.content_sha256,
            "claim": quote,
        }
    import json

    from vks_api import ai_gateway
    from vks_api.association_inference import response_for

    from tests.interactive.test_business_graph_gap_ai import configure

    configure(service, pid)
    monkeypatch.setattr(review.GraphSupplements, "_may_send", staticmethod(lambda *args: True))

    def answer(config, body):
        (item,) = json.loads(body["input"][1]["content"])["gaps"]
        assert any(quote in text for text in item["excerpts"])
        assert "tools" not in body
        return response_for(
            {
                "decisions": [
                    {"key": item["key"], "answerability": "answerable", "reason": "回查规则明确",
                     "supports": [{"fact": "回查原单", "quote": "",
                                   "evidence_id": next(r["id"] for r in item["focus"] if r["quote"] == quote)}]}
                ]
            },
            config["protocol"],
            (45, 60),
            (),
        )

    monkeypatch.setattr(ai_gateway, "request_model", answer)
    with live_api(p["web"].app) as url:
        async with (
            httpx.AsyncClient(headers=headers, trust_env=False) as client,
            streamable_http_client(url + "/api/v3/site-mcp", http_client=client) as (rd, wr, _),
            ClientSession(rd, wr) as sdk,
        ):
            await sdk.initialize()

            async def call(name, **kwargs):
                r = await sdk.call_tool(name, dict(project_id=pid, analysis_set_id=aid, **kwargs))
                assert not r.isError, r.structuredContent
                return r.structuredContent["data"]

            view = await call("list_business_graphs")
            gap = next(m for m in view["modules"] if m["graph_key"] == "example")["gaps"][0]
            query = {"graph_key": "example", "gap_id": gap["gap_id"]}
            args = dict(
                **query,
                release_id=rid,
                gap_key=gap["key"],
                base_graph_version=ctx["graph_version"],
                evidence=[evidence],
                progress_note="已附渠道回查规则",
            )
            bad = await sdk.call_tool(
                "submit_business_graph_gap_evidence",
                dict(project_id=pid, analysis_set_id=aid, **{**args, "evidence": [{**evidence, "claim": "无效引文"}]}),
            )
            assert bad.isError
            result = await call("submit_business_graph_gap_evidence", **args)
            assert result["status"] == "已核实" and not result.get("review_notice")
            assert result["progress_note"] == args["progress_note"]
            assert result["review_receipt"]["model_calls"] == 1
            assert result["assessment_state"]["origin"] == "service_model"
            assert (await call("reassess_business_graph_gaps", graph_key="example"))["gap_count"] == 0
            assert (await call("reassess_business_graph_gaps", graph_key="example", gap_ids=[gap["gap_id"]]))[
                "gap_count"
            ] == 0
            current = await call("get_business_graph_gap", **query)
            assert current["status"] == "已核实" and current["verification_evidence"][0]["claim"] == quote
