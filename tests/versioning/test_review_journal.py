"""The original and corrective sends have independent, private, durable receipts."""

import copy
import json
from uuid import uuid4

import pytest
from sqlalchemy import select
from vks_api import ai_gateway, business_graph_gap_ai
from vks_api import graph_review_journal as journal
from vks_api.association_inference import response_for
from vks_api.models import Idempotency
from vks_api.service import DomainError

from tests.versioning import test_review_citations as fixtures
from tests.versioning.test_gap_acceptance import prepare
from tests.versioning.test_review_citations import ANSWER, data, evidence, gap

x, auto, materials, pilot = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot


def attempts(x, s):
    return list(s.scalars(select(Idempotency).filter_by(
        project_id=x.pid, operation="graph.gaps.attempt",
    ).order_by(Idempotency.key)))


@gap
@pytest.mark.parametrize("fault", ["timeout", "missing_usage", "success", "disk"])
def test_original_journal_before_follow_up(x, monkeypatch, fault):
    row = prepare(x, ANSWER)
    ordered = []
    calls = []
    batches = business_graph_gap_ai._batches

    def capture(config, items, **kwargs):
        ordered[:] = copy.deepcopy(items)
        return batches(config, items, **kwargs)

    def send(config, body):
        trace = config["_review_trace"]
        calls.append(trace.client_request_id)
        trace.note("provider_request_id", f"req_{len(calls)}")
        assert 30 < config["_request_timeout_seconds"] <= 90
        item, = json.loads(body["input"][1]["content"])["gaps"]
        if len(calls) == 1:
            result = {"key": item["key"], "reason": "没有渠道流水号回查原单的说明", "answerability": "insufficient", "supports": []}
        else:
            with x.s.db() as s:
                first, second = attempts(x, s)
                assert first.response_json["response_state"] == "recorded"
                assert second.response_json["client_request_id"] == calls[1]
                denial = journal.read_result(x.s, first, ordered)[item["key"]]
                assert denial["_unresolved_denial"] and denial["answerability"] == "unknown"
            if fault == "timeout":
                raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "timeout", 503, details={"failure_class": "timeout"})
            ref = next(r["id"] for r in item["focus"] if r["quote"] == ANSWER)
            result = {"key": item["key"], "reason": "已说明回查方法", "answerability": "answerable", "supports": [evidence(ref)]}
        response = response_for({"decisions": [result]}, "responses", (123, 45), ())
        if len(calls) == 2 and fault == "missing_usage":
            del response["usage"]
        return dict(response, id=f"resp_{len(calls)}")

    if fault == "disk":
        def reject_write(*args, **kwargs):
            raise OSError("storage unavailable")

        monkeypatch.setattr(journal, "write_private_file", reject_write)
    monkeypatch.setattr(business_graph_gap_ai, "_batches", capture)
    monkeypatch.setattr(ai_gateway, "request_model", send)
    args = {"gap_ids": [row["gap_id"]], "operation_id": str(uuid4())}
    x.review(**args)
    status = data(x.review(**args, status_only=True))["operation_status"]
    assert not status["safe_to_retry"]
    usage_rows = data(x.w.get(f"/api/v1/projects/{x.pid}/model-usage"))
    bases = {u["id"]: u.get("usage_basis") for u in usage_rows}
    assert bases[calls[0]] == "actual"
    if len(calls) == 2:
        assert bases[calls[1]] == ("actual" if fault == "success" else "estimated")
    assert (x.read()["status"] == "已核实") == (fault == "success")
    with x.s.db() as s:
        rows = attempts(x, s)
        assert len(rows) == len(set(calls)) == len(calls) == (1 if fault == "disk" else 2)
        for entry, sent in zip(rows, calls, strict=True):
            d = entry.response_json
            assert d["usage_id"] == d["client_request_id"] == sent
            assert "excerpts" not in d and ANSWER not in json.dumps(d, ensure_ascii=False)
        first = rows[0].response_json
        assert first["usage_basis"] == "actual" and first["provider_response_id"] == "resp_1"
        assert first["provider_request_id"] == "req_1"
        if fault == "disk":
            assert first["response_state"] == "unavailable" and "receipt_digest" not in first
            assert s.get(ai_gateway.ModelUsage, calls[0]).state == "succeeded"
            return
        last = rows[1].response_json
        assert last["provider_request_id"] == "req_2"
        if fault == "success":
            assert last["usage_basis"] == "actual"
            result = journal.read_result(x.s, rows[1], ordered)
            assert result[row["key"]]["quotes"] == [ANSWER]
            changed = [dict(ordered[0], question="不同问题")]
            assert journal.read_result(x.s, rows[1], changed) is None
            path = journal._path(x.s, rows[1])
            assert ANSWER not in path.read_text()
            path.write_text("{}")
            assert journal.read_result(x.s, rows[1], ordered) is None
        else:
            assert last["usage_basis"] == "estimated"
            assert journal.read_result(x.s, rows[1], ordered) is None
            usage = s.get(ai_gateway.ModelUsage, calls[1])
            assert usage.input_tokens + usage.output_tokens == usage.reservation_tokens


def test_socket_trace_uses_trusted_header_before_body_failure(monkeypatch):
    import http.client

    from vks_api.model_transport import MODEL_CONNECTIONS

    sent = []
    trace = journal.RequestTrace(str(uuid4()))

    class Response:
        def getheader(self, name):
            assert name == "x-request-id"
            return "req_external"

        def read(self, limit):
            raise TimeoutError

    def request(self, method, path, *, headers, body):
        sent.append(headers)

    config = {"protocol": "responses", "endpoint": "http://127.0.0.1:8090/v1", "_review_trace": trace,
              "_request_timeout_seconds": journal.review_timeout(10611, 2400)}
    monkeypatch.setenv("VKS_MODEL_ALLOWED_ORIGINS", "http://127.0.0.1:8090")
    monkeypatch.setenv("VKS_MODEL_ALLOW_LOOPBACK", "1")
    monkeypatch.setattr(http.client.HTTPConnection, "connect", lambda self: None)
    monkeypatch.setattr(http.client.HTTPConnection, "request", request)
    monkeypatch.setattr(http.client.HTTPConnection, "getresponse", lambda self: Response())
    MODEL_CONNECTIONS.close()
    with pytest.raises(DomainError) as error:
        ai_gateway.request_model(config, {})
    assert error.value.details["failure_class"] == "timeout"
    assert [v["X-Client-Request-Id"] for v in sent] == [trace.client_request_id]
    assert trace.metadata == {"provider_request_id": "req_external", "request_timeout_seconds": 76}
    trace.note("provider_response_id", "Bearer secret")
    assert "provider_response_id" not in trace.metadata
    assert journal.review_timeout(1000000, 2400) == 90
