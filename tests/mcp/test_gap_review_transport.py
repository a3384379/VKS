"""HTTP bridge budgets must cover serial reviews without duplicating writes."""

import json
from uuid import uuid4

import httpx
import pytest
from vks_api.business_graph_contracts import BusinessGraphInput
from vks_api.graph_gap_review import GapReview
from vks_api.mcp_gateway import APIBridge, GatewayError
from vks_connect.gateway import MAX_GRAPH_GAPS, graph_overview_view

REVIEW = "reassess_business_graph_gaps"
SUBMIT = "submit_business_graph_gap_evidence"
IDS = [f"{i:064x}" for i in range(MAX_GRAPH_GAPS)]


def test_review_index_does_not_hide_a_broken_full_result():
    # A missing scenario list would disappear from the compact projection.
    result = {"data": {
        "module_count": 1, "available_count": 1, "gap_count": 0, "closed_gap_count": 0,
        "modules": [{"graph_key": "a", "module_label": "示例", "has_graph": True, "gaps": []}],
    }}
    with pytest.raises(GatewayError) as error:
        graph_overview_view(result, "review")
    assert error.value.error["code"] == "VKS_CONTRACT_MISMATCH"


def test_graph_digest_binds_scope_grants_view_and_data_not_the_request_id():
    pid, aid = str(uuid4()), str(uuid4())
    overview = {
        "analysis_set_id": aid, "module_count": 0, "available_count": 0,
        "gap_count": 0, "closed_gap_count": 0, "can_replay": True, "modules": [],
    }

    def read(*, previous=None, scope=pid, workspace=aid, view="full", sequence=7, **updates):
        result = {"data": {**overview, **updates},
                  "meta": {"graph_read_sequence": sequence, "request_id": str(uuid4())}}
        return graph_overview_view(result, view, project=scope, workspace=workspace, previous=previous)

    first = read()
    digest = first["meta"]["graph_read_digest"]
    again = read(previous=digest)
    assert again["meta"]["request_id"] != first["meta"]["request_id"]
    assert again["data"] == {"analysis_set_id": aid, "unchanged": True, "graph_read_digest": digest}
    for change in ({"sequence": 8}, {"scope": str(uuid4())}, {"view": "review"},
                   {"workspace": str(uuid4())}, {"can_replay": False}, {"sequence": None},
                   {"sequence": True}, {"sequence": -1}):
        result = read(previous=digest, **change)
        assert "modules" in result["data"] and result["meta"].get("graph_read_digest") != digest
    # A forged matching digest must not mask an invalid source result.
    invalid = read(modules=None)["meta"]["graph_read_digest"]
    with pytest.raises(GatewayError) as caught:
        read(modules=None, previous=invalid)
    assert caught.value.error["code"] == "VKS_CONTRACT_MISMATCH"


def test_review_digest_detects_full_graph_changes_outside_the_compact_view():
    pid, aid = str(uuid4()), str(uuid4())
    menu = {"label": "Menu", "package_key": str(uuid4()), "page_ref": "c" * 64}

    def read(label, previous=None):
        module = {
            "graph_key": "module", "module_label": "Example", "has_graph": True,
            "menu": menu, "scenarios": [{"key": "case", "label": label}], "gaps": [],
        }
        value = {"data": {
            "analysis_set_id": aid, "module_count": 1, "available_count": 1,
            "gap_count": 0, "closed_gap_count": 0, "modules": [module],
        }, "meta": {"graph_read_sequence": 3}}
        return graph_overview_view(value, "review", project=pid, workspace=aid, previous=previous)

    first = read("Before")
    token = first["meta"]["graph_read_digest"]
    updated = read("After", token)
    assert updated["data"] == first["data"]
    assert updated["meta"]["graph_read_digest"] != token
    assert read("After", updated["meta"]["graph_read_digest"])["data"]["unchanged"]


@pytest.mark.asyncio
async def test_conditional_reads_always_contact_the_authoritative_service():
    pid, aid = str(uuid4()), str(uuid4())
    args = {"project_id": pid, "analysis_set_id": aid}
    calls = []

    def handle(request):
        calls.append(request)
        assert dict(request.url.params) == {"analysis_set_id": aid}
        assert request.headers["authorization"] == "Bearer fixture"
        if len(calls) == 3:
            return httpx.Response(403, json={"error": {"code": "VKS_FORBIDDEN", "message": "denied"}})
        return httpx.Response(200, json={"data": {
            "analysis_set_id": aid, "module_count": 0, "available_count": 0,
            "gap_count": 0, "closed_gap_count": 0, "modules": [],
        }, "meta": {"graph_read_sequence": 7}})

    bridge = APIBridge("http://127.0.0.1", "fixture", transport=httpx.MockTransport(handle))
    first = await bridge.dispatch("list_business_graphs", args)
    conditional = {**args, "if_graph_digest": first["meta"]["graph_read_digest"]}
    assert (await bridge.dispatch("list_business_graphs", conditional))["data"]["unchanged"]
    with pytest.raises(GatewayError) as error:
        await bridge.dispatch("list_business_graphs", conditional)
    assert error.value.error["code"] == "VKS_FORBIDDEN"
    assert len(calls) == 3


def test_implicit_batch_bound_covers_the_service_contract():
    assert BusinessGraphInput.model_json_schema()["properties"]["gaps"]["maxItems"] == MAX_GRAPH_GAPS
    assert GapReview.model_json_schema()["properties"]["gap_ids"]["maxItems"] == MAX_GRAPH_GAPS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,options,count",
    [
        (REVIEW, {"status_only": True, "operation_id": str(uuid4())}, 0),
        (REVIEW, {"gap_ids": IDS[:1]}, 1),
        (REVIEW, {"gap_ids": IDS[:4]}, 4),
        (REVIEW, {"gap_ids": IDS}, MAX_GRAPH_GAPS),
        (REVIEW, {}, MAX_GRAPH_GAPS),
        (REVIEW, {"gap_ids": []}, MAX_GRAPH_GAPS),
        (SUBMIT, {}, 1),
        (SUBMIT, {"reassess": True}, 1),
        (SUBMIT, {"reassess": False}, 0),
        ("get_business_graph_gap", {}, 0),
    ],
)
async def test_review_window_only_extends_reads(tool, options, count):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"data": {"receipts": count}})

    bridge = APIBridge("http://127.0.0.1", "test", transport=httpx.MockTransport(respond))
    body = {"graph_key": "orders", "analysis_set_id": str(uuid4()), **options}
    result = await bridge.dispatch(tool, {"project_id": str(uuid4()), **body})
    assert result["data"]["receipts"] == count
    request, = calls
    assert json.loads(request.content) == body
    timeout = request.extensions["timeout"].copy()
    read = timeout.pop("read")
    assert timeout == {"pool": 30, "connect": 30, "write": 30}
    if count:
        assert read >= 30 + (2 * (120 + 24) + 60) * count
    else:
        assert read == 30


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,with_id", [(REVIEW, True), (REVIEW, False), (SUBMIT, False)])
async def test_lost_receipt_requires_safe_replay(tool, with_id):
    bodies = []

    def respond(request):
        bodies.append(request.content)
        if len(bodies) == 1:
            raise httpx.ReadTimeout("lost response", request=request)
        return httpx.Response(200, json={"data": {"written": True}})

    bridge = APIBridge("http://127.0.0.1", "test", transport=httpx.MockTransport(respond))
    args = {"project_id": str(uuid4()), "analysis_set_id": str(uuid4()), "graph_key": "orders"}
    if tool == REVIEW:
        args["gap_ids"] = IDS[:4]
    if with_id:
        args["operation_id"] = str(uuid4())
    with pytest.raises(GatewayError) as failed:
        await bridge.dispatch(tool, args)
    assert len(bodies) == 1
    assert failed.value.error["retryable"] is with_id
    assert "先回读" in failed.value.error["message"]
    if with_id:
        assert "operation_id" in failed.value.error["message"]
        assert (await bridge.dispatch(tool, args))["data"]["written"]
        assert bodies[0] == bodies[1]


@pytest.mark.asyncio
async def test_evidence_timeout_guides_to_read_without_automatic_replay():
    attempts = []

    def timeout(request):
        attempts.append(request.content)
        raise httpx.ReadTimeout("lost response", request=request)

    bridge = APIBridge("http://127.0.0.1", "test", transport=httpx.MockTransport(timeout))
    with pytest.raises(GatewayError) as lost:
        await bridge.dispatch(SUBMIT, {"project_id": str(uuid4()), "operation_id": str(uuid4())})
    assert len(attempts) == 1 and not lost.value.error["retryable"]
    assert "status_only=true" in lost.value.error["message"] and REVIEW in lost.value.error["message"]
