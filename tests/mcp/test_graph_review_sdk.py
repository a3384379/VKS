"""Exercise the actual SDK, gateway and HTTP endpoint with a local model fixture."""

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
            attempt, = state["recoverable_attempt_ids"]
            for _ in range(2):
                applied = await sdk.call_tool(tool, {**form, "reconcile_attempt_id": attempt})
                assert not applied.isError, applied.structuredContent
                assert applied.structuredContent["data"]["operation_status"]["effective_now"]
            assert len(calls) == 2
