"""Exercise the actual SDK, gateway and HTTP endpoint with a local model fixture."""

import json
from uuid import uuid4

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from vks_api.mcp_gateway import FULL, APIBridge, create_http_app

from tests.interactive.test_business_graph_authoring import authoring
from tests.ui.test_frontend_browser import live_api
from tests.versioning import test_gap_incremental as fixtures

x, auto, materials, pilot, pytestmark = (
    fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot, fixtures.pytestmark,
)


@pytest.mark.asyncio
async def test_review_batch_one_snapshot_order_scope_and_conditional_details(x, monkeypatch):
    from vks_api import graph_review_batch

    fixtures.two(x)
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=x.w.app), headers=x.h, trust_env=False) as client,
        streamable_http_client("http://127.0.0.1/api/v3/site-mcp", http_client=client) as (receive, send, _),
        ClientSession(receive, send) as sdk,
    ):
        await sdk.initialize()
        scope = {"project_id": x.pid, "analysis_set_id": x.aid}

        async def call(name="list_business_graphs", **args):
            result = await sdk.call_tool(name, {"project_id": x.pid, **args})
            assert not result.isError, result.structuredContent
            assert json.loads(result.content[0].text) == result.structuredContent
            return result.structuredContent

        initial = await call(**scope)
        module = next(m for m in initial["data"]["modules"] if m["graph_key"] == "example")
        documents = (await call("list_workspace_documents", **scope, limit=30))["data"]
        targets = [{"graph_key": "example", "gap_id": g["gap_id"]} for g in reversed(module["gaps"])]
        batch = {"selection_version": documents["selection_version"], "gaps": targets, "authoring_graph_key": "example"}
        details = [{"graph_key": "example", "gap": (await call("get_business_graph_gap", **scope, **t))["data"]}
                   for t in targets]
        context = (await call("get_business_graph_authoring", graph_key="example", release_id=module["source_release_id"]))["data"]
        expected = {"documents": documents, "details": details, "authoring": context}
        assert len(targets) == 2 and initial["meta"]["graph_review_batch"]
        reads = []
        original = graph_review_batch.gap_overview

        def count(*args, **kwargs):
            reads.append(kwargs["session"].get_transaction())
            return original(*args, **kwargs)

        monkeypatch.setattr(graph_review_batch, "gap_overview", count)
        combined = await call(**scope, review_batch=batch)
        assert combined["data"] == initial["data"] and combined["review_batch"] == expected
        digest = initial["meta"]["graph_read_digest"]
        assert digest == combined["meta"]["graph_read_digest"]
        changed_targets = {**batch, "gaps": targets[1:]}
        del changed_targets["authoring_graph_key"]
        repeated = await call(**scope, review_batch=changed_targets, if_graph_digest=digest)
        assert repeated["data"]["unchanged"]
        assert repeated["review_batch"] == {"documents": documents, "details": details[1:]}
        compact = await call(**scope, review_batch=batch, if_graph_digest=digest, view="review")
        assert compact["data"]["view"] == "review" and compact["review_batch"] == expected
        assert len(reads) == len(set(reads)) == 3 and None not in reads
        for condition in ({}, {"if_graph_digest": digest}):
            result = await sdk.call_tool("list_business_graphs", {
                **scope, "review_batch": batch, "structured_only": True, **condition,
            })
            assert not result.isError and result.content == []
            assert result.structuredContent["data"] == (repeated if condition else initial)["data"]
            assert result.structuredContent["review_batch"] == expected
        for change in ({"selection_version": batch["selection_version"] + 1},
                       {"authoring_graph_key": "missing"},
                       {"gaps": [targets[0], {**targets[1], "gap_id": "f" * 64}]}):
            result = await sdk.call_tool("list_business_graphs", {
                **scope, "review_batch": {**batch, **change}, "if_graph_digest": digest, "structured_only": True,
            })
            assert result.isError and "review_batch" not in result.structuredContent
            assert json.loads(result.content[0].text) == result.structuredContent
    token = x.s.create_token(x.o, x.pid, {"name": "readonly", "scopes": ["knowledge:read"]})
    denied = x.w.post(x.path + "review-snapshot", headers={"Authorization": f"Bearer {token['token']}"},
                      json={"analysis_set_id": x.aid, "review_batch": batch})
    assert denied.status_code in (403, 404) and "data" not in denied.json()
    assert not x.calls


@pytest.mark.asyncio
async def test_structured_batch_through_connector_preserves_the_authorized_snapshot(x, monkeypatch):
    from vks_api import business_graph_overview

    fixtures.two(x)
    scope = {"project_id": x.pid, "analysis_set_id": x.aid}
    with live_api(x.w.app) as api, live_api(create_http_app(APIBridge(api), FULL)) as gateway:
        async with (
            httpx.AsyncClient(headers=x.h, trust_env=False) as client,
            streamable_http_client(gateway + "/mcp", http_client=client) as (receive, send, _),
            ClientSession(receive, send) as sdk,
        ):
            await sdk.initialize()
            docs = await sdk.call_tool("list_workspace_documents", scope)
            initial = await sdk.call_tool("list_business_graphs", scope)
            module = next(m for m in initial.structuredContent["data"]["modules"] if m["graph_key"] == "example")
            author = await sdk.call_tool("get_business_graph_authoring", {
                "project_id": x.pid, "graph_key": "example", "release_id": module["source_release_id"],
            })
            assert author.structuredContent["data"]["workspace_check"]

            # The authoring read must use the just-verified directory. The
            # standalone route exercised above still checks its own module.
            def unexpected(*args, **kw):
                raise AssertionError("duplicate workspace projection")

            monkeypatch.setattr(business_graph_overview, "gap_overview", unexpected)
            args = {**scope, "structured_only": True, "review_batch": {
                "selection_version": docs.structuredContent["data"]["selection_version"],
                "gaps": [{"graph_key": "example", "gap_id": module["gaps"][0]["gap_id"]}],
                "authoring_graph_key": "example",
            }}
            result = await sdk.call_tool("list_business_graphs", args)
            assert not result.isError and result.content == []
            assert result.structuredContent["data"] == initial.structuredContent["data"]
            assert result.structuredContent["review_batch"]["authoring"] == author.structuredContent["data"]


@pytest.mark.asyncio
async def test_site_sdk_keeps_disconnected_assessment_on_first_append(x):
    from vks_api.versioning.graphs import update_graph_workspace

    from tests.versioning.test_assessment_history_workflow import retired_proof, selection

    source, original, receipt, _, _ = retired_proof(x)
    with x.s.db() as s:
        _, current, _ = selection(x, s)
        update_graph_workspace(x.s, s, x.pid, x.o.id, [current], review_entries={"example": {}})
    evidence, _ = x.add_doc("归档后收到的渠道日志。", filename="later.md")
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=x.w.app), headers=x.h, trust_env=False) as client,
        streamable_http_client("http://127.0.0.1/api/v3/site-mcp", http_client=client) as (receive, send, _),
        ClientSession(receive, send) as sdk,
    ):
        await sdk.initialize()

        async def call(name, **args):
            result = await sdk.call_tool(name, {"project_id": x.pid, **args})
            assert not result.isError, result.structuredContent
            return result.structuredContent["data"]

        scope = {**x.scope, "gap_id": original["gap_id"]}
        detail = await call("get_business_graph_gap", **scope)
        assert detail["receipt_comparison"]["assessment_id"] == receipt["assessment_id"]
        docs = await call("list_workspace_documents", analysis_set_id=x.aid, limit=30)
        grouped = await sdk.call_tool("list_business_graphs", {
            "project_id": x.pid, "analysis_set_id": x.aid,
            "review_batch": {"selection_version": docs["selection_version"],
                             "gaps": [{"graph_key": "example", "gap_id": original["gap_id"]}]},
        })
        assert not grouped.isError and grouped.structuredContent["review_batch"]["details"][0]["gap"] == detail
        state = detail["assessment_state"]
        assert state["validity"] == "stale" and "history_only" in state["stale_reasons"]
        draft = await call("get_business_graph_authoring", graph_key="example", release_id=source)
        form = dict(**scope, gap_key=original["key"], base_graph_version=draft["graph_version"],
                    release_id=source, evidence=[evidence], operation_id=str(uuid4()), reassess=False)
        for preview in (True, False, False):
            item = await call("submit_business_graph_gap_evidence", **form, preflight_only=preview)
            assert item["assessment_state"] == state and item["review_reason"] == "proof_changed"
            assert len(item["evidence"]) == len(detail["evidence"]) + int(not preview)
        saved = x.snapshot("after SDK evidence")
        for params in ({"analysis_set_id": x.aid}, {"release_id": saved}):
            view = await call("list_business_graphs", **params)
            gap, = [g for m in view["modules"] for g in m["gaps"] if g["gap_id"] == original["gap_id"]]
            assert gap["assessment_state"] == state and gap["status"] == "待验证"
            assert not gap.get("verification_evidence")
            indexed = await sdk.call_tool("list_business_graphs", {"project_id": x.pid, **params, "view": "review"})
            assert not indexed.isError
            assert json.loads(indexed.content[0].text) == indexed.structuredContent
            index = indexed.structuredContent["data"]
            if "analysis_set_id" in params:
                digest = indexed.structuredContent["meta"]["graph_read_digest"]
                condition = {"project_id": x.pid, **params, "if_graph_digest": digest}
                same = await sdk.call_tool("list_business_graphs", {**condition, "view": "review"})
                assert not same.isError and json.loads(same.content[0].text) == same.structuredContent
                assert same.structuredContent["data"] == {
                    "analysis_set_id": x.aid, "unchanged": True, "graph_read_digest": digest,
                }
                other = await sdk.call_tool("list_business_graphs", condition)
                assert not other.isError and other.structuredContent["data"] == view
                assert other.structuredContent["meta"]["graph_read_digest"] != digest
            else:
                assert "graph_read_digest" not in indexed.structuredContent["meta"]
            assert index["view"] == "review" and "view" not in view
            assert index["gap_count"] == view["gap_count"]
            for module, row in zip(view["modules"], index["modules"], strict=True):
                assert row["graph_key"] == module["graph_key"]
                assert row.get("workspace_check") == module.get("workspace_check")
                assert "scenarios" not in row
                for full, brief in zip(module["gaps"], row["gaps"], strict=True):
                    for key in ("key", "question", "gap_id", "status", "assessment_state", "review_reason", "review_hold"):
                        assert brief.get(key) == full.get(key)
                    assert not {"evidence", "verification_evidence", "review_history", "locations"}.intersection(brief)
    assert not x.calls


@pytest.mark.asyncio
async def test_sdk_evidence_replay_uses_the_original_review(x):
    evidence, _ = x.add_doc()
    rid = x.snapshot("sdk")
    x.change(rid, x.public)
    ctx = authoring(x.p, x.h, rid)
    gap = x.read()
    operation = str(uuid4())
    scope = {**x.scope, "project_id": x.pid, "operation_id": operation}
    form = {**scope, "release_id": rid, "base_graph_version": ctx["graph_version"],
            "gap_id": gap["gap_id"], "gap_key": gap["key"], "evidence": [evidence]}
    with live_api(x.w.app) as api, live_api(create_http_app(APIBridge(api), FULL)) as gateway:
        async with (
            httpx.AsyncClient(headers=x.h, trust_env=False) as client,
            streamable_http_client(gateway + "/mcp", http_client=client) as (receive, send, _),
            ClientSession(receive, send) as sdk,
        ):
            await sdk.initialize()
            preview = await sdk.call_tool("submit_business_graph_gap_evidence", {**form, "preflight_only": True})
            assert not preview.isError and not x.calls
            assert preview.structuredContent["data"]["source_preflight"]["new_keys"] == [evidence["key"]]
            for _ in range(2):
                result = await sdk.call_tool("submit_business_graph_gap_evidence", form)
                assert not result.isError, result.structuredContent
                assert result.structuredContent["data"]["review_operation_id"] == operation
            state = await sdk.call_tool("reassess_business_graph_gaps", {**scope, "status_only": True})
            assert not state.isError, state.structuredContent
            status = state.structuredContent["data"]["operation_status"]
            assert status["operation_id"] == operation and status["effective_now"]
            assert status["status"] == "written" and len(x.calls) == 1


@pytest.mark.asyncio
async def test_sdk_inspect_and_restore_journal_without_model(x, monkeypatch):
    from tests.versioning.test_review_usage import crash_after_settlement

    args, _, calls = crash_after_settlement(x, monkeypatch, correction=True)
    form = {**args, **x.scope, "project_id": x.pid}
    with live_api(x.w.app) as api, live_api(create_http_app(APIBridge(api), FULL)) as gateway:
        async with (
            httpx.AsyncClient(headers=x.h, trust_env=False) as client,
            streamable_http_client(gateway + "/mcp", http_client=client) as (receive, send, _),
            ClientSession(receive, send) as sdk,
        ):
            await sdk.initialize()
            tool = "reassess_business_graph_gaps"
            query = await sdk.call_tool(tool, {**form, "status_only": True})
            assert not query.isError, query.structuredContent
            state = query.structuredContent["data"]["operation_status"]
            assert len(state["usage_attempts"]) == 2
            assert state["usage_attempts"][-1]["disposition"] == "recoverable"
            held = await sdk.call_tool("list_business_graphs", {"project_id": x.pid, "analysis_set_id": x.aid})
            assert not held.isError, held.structuredContent
            assert any(g.get("review_hold") == "uncertain_send" for m in held.structuredContent["data"]["modules"]
                       for g in m["gaps"] if g.get("gap_id") == args["gap_ids"][0])
            index = await sdk.call_tool("list_business_graphs", {
                "project_id": x.pid, "analysis_set_id": x.aid, "view": "review",
            })
            assert not index.isError and index.structuredContent["data"]["view"] == "review"
            assert any(g.get("review_hold") == "uncertain_send" for m in index.structuredContent["data"]["modules"]
                       for g in m["gaps"] if g.get("gap_id") == args["gap_ids"][0])
            previous = held.structuredContent["meta"]["graph_read_digest"]
            conditional = {"project_id": x.pid, "analysis_set_id": x.aid, "if_graph_digest": previous}
            same = await sdk.call_tool("list_business_graphs", conditional)
            assert not same.isError and same.structuredContent["data"]["unchanged"]
            docs = await sdk.call_tool("list_workspace_documents", {"project_id": x.pid, "analysis_set_id": x.aid})
            held_batch = {"selection_version": docs.structuredContent["data"]["selection_version"],
                          "gaps": [{"graph_key": "example", "gap_id": args["gap_ids"][0]}]}
            held_reply = await sdk.call_tool("list_business_graphs", {**conditional, "review_batch": held_batch})
            assert not held_reply.isError and held_reply.structuredContent["data"]["unchanged"]
            assert held_reply.structuredContent["review_batch"]["details"][0]["gap"]["review_hold"] == "uncertain_send"
            attempt, = state["recoverable_attempt_ids"]
            for _ in range(2):
                applied = await sdk.call_tool(tool, {**form, "reconcile_attempt_id": attempt})
                assert not applied.isError, applied.structuredContent
                assert applied.structuredContent["data"]["operation_status"]["effective_now"]
            current = await sdk.call_tool("list_business_graphs", conditional)
            assert not current.isError and current.structuredContent["meta"]["graph_read_digest"] != previous
            assert all(not g.get("review_hold") for m in current.structuredContent["data"]["modules"]
                       for g in m["gaps"] if g.get("gap_id") == args["gap_ids"][0])
            assert len(calls) == 2
