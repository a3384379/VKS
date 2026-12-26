"""Historical authority, budget and model dispatch are separate decisions."""

import time
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from vks_api import ai_gateway
from vks_api.graph_review_accounting import import_usage
from vks_api.graph_review_maintenance import reconcile_reviews
from vks_api.graph_review_scan import scan_usage
from vks_api.models import Idempotency
from vks_api.service import DomainError

from packages.private_files import write_private_file
from scripts.import_graph_review_usage import main
from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_dispatch_interlock import blocked
from tests.versioning.test_gap_acceptance import prepare
from tests.versioning.test_gap_incremental import ANSWER, direct, gaps, overview
from tests.versioning.test_graph_review_recovery import lose_decision
from tests.versioning.test_review_usage import status

x, auto, materials, pilot, pytestmark = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot, fixtures.pytestmark


def test_provider_usage_is_not_a_judgment_or_retry_permission(x, monkeypatch, tmp_path):
    gap = prepare(x, ANSWER)
    args = {"operation_id": str(uuid4()), "gap_ids": [gap["gap_id"]]}
    sent = []

    def timeout(config, body):
        trace = config["_review_trace"]
        sent.append(trace.client_request_id)
        trace.note("provider_request_id", "req_original")
        trace.metadata["request_timeout_seconds"] = 42
        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "timeout", 503, details={"failure_class": "timeout"})

    monkeypatch.setattr(ai_gateway, "request_model", timeout)
    assert x.review(**args).status_code == 503
    attempt, = status(x, args)["usage_attempts"]
    assert attempt["disposition"] == "awaiting_provider"
    assert gaps(x)[0]["review_hold"] == "uncertain_send"
    with x.s.db() as s:
        usage = s.get(ai_gateway.ModelUsage, sent[0])
        original = usage.input_tokens, usage.output_tokens, usage.state
        model_id = usage.model_id
    private = Ed25519PrivateKey.generate()
    folder = x.s.data_dir / "usage-verifiers"
    folder.mkdir(mode=0o700)
    write_private_file(folder / f"{x.pid}.pem", private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    now = int(time.time())
    claims = {"aud": x.pid, "iss": "vks-usage-export", "sub": sent[0], "iat": now, "exp": now + 600,
                  "model_id": model_id, "request_id": "req_original", "input_tokens": 101, "output_tokens": 25}

    def sign(key=private, **delta):
        return jwt.encode({**claims, **delta}, key, algorithm="EdDSA").encode()

    for bad in [sign(Ed25519PrivateKey.generate()), sign(aud=str(uuid4())), sign(sub=str(uuid4())),
                sign(request_id="req_other"), sign(output_tokens=True), sign(exp=now - 1), sign(model_id="other"),
                sign(free=True), b"bad"]:
        with pytest.raises(DomainError):
            import_usage(x.s, x.pid, bad, apply=True)
    path = tmp_path / "statement"
    write_private_file(path, sign())
    cmd = ["--project-id", x.pid, "--data-dir", str(x.s.data_dir), "--statement", str(path)]
    assert main(cmd) == 0
    assert "provider_usage" not in status(x, args)["usage_attempts"][0]
    assert main(cmd + ["--apply"]) == 0
    assert import_usage(x.s, x.pid, sign(), apply=True)["existing"]
    with pytest.raises(DomainError):
        import_usage(x.s, x.pid, sign(output_tokens=26), apply=True)
    st = status(x, args)
    attempt, = st["usage_attempts"]
    assert attempt["disposition"] == "metered_without_result"
    assert "recoverable_attempt_ids" not in st and not st["safe_to_retry"]
    finding, = scan_usage(x.s, x.pid)["findings"]
    assert finding["attempts"][0]["provider_usage"]["output_tokens"] == 25
    assert x.review(**args, reconcile_attempt_id=attempt["attempt_id"]).status_code == 409
    assert x.review(gap_ids=args["gap_ids"], operation_id=str(uuid4())).status_code == 409
    with x.s.db() as s:
        usage = s.get(ai_gateway.ModelUsage, sent[0])
        assert original == (usage.input_tokens, usage.output_tokens, usage.state)
    assert len(sent) == 1


@pytest.mark.parametrize("fault", [None, "archive", "scope", "inflight"])
def test_explicit_isolated_history_never_clears_billing(x, fault):
    direct(x)
    row = x.read()
    lose_decision(x, row["key"], fault)
    frozen = x.snapshot("before")
    count = len(x.calls)
    with x.s.db() as s:
        s.add(Idempotency(project_id=x.pid, actor_id=x.o.id, operation="graph.gaps.review", key=str(uuid4()),
                          payload_hash="b" * 64, response_json={
                              "scope": {"graph_key": "example"},
                              "reviews": {row["gap_id"]: {"model_calls": 1, "outcome": "not_sent"}}}))
    assert gaps(x)[0]["review_hold"] == "uncertain_send"
    assert "review_hold" not in overview(x, frozen)["gaps"][0]
    assert not reconcile_reviews(x.s, project_id=x.pid)["eligible"]
    opts = {"project_id": x.pid, "isolated_history": True}
    preview = reconcile_reviews(x.s, **opts)
    assert preview["eligible"] == int(fault in (None, "inflight"))
    if fault == "inflight":
        from vks_api.service import canonical, sha

        slot = sha(canonical(["example", row["gap_id"]]))
        with x.s.db() as s:
            s.add(Idempotency(project_id=x.pid, actor_id=x.o.id, operation="graph.gaps.inflight",
                              key=slot, payload_hash=slot, response_json={}))
    result = reconcile_reviews(x.s, apply=True, expect_plan=preview["plan_digest"], **opts)
    assert result["restored"] == int(fault is None)
    assert (x.read()["status"] == "已核实") == (fault is None)
    assert blocked(x, row) == {row["key"]: "uncertain_send"}
    assert len(x.calls) == count


def test_maintenance_skips_held_subject_before_collecting(x, monkeypatch):
    from types import SimpleNamespace

    from vks_api import knowledge_maintenance_run as jobs
    from vks_api.business_graph_contracts import GraphGapOverviewItem
    from vks_api.knowledge_maintenance_run import MaintenanceExecutor

    prepare(x, ANSWER)
    module = overview(x)
    gap = GraphGapOverviewItem.model_validate(module["gaps"][0])
    worker = MaintenanceExecutor(x.s, str(uuid4()), 1)
    steps = []
    worker._record_step = steps.append
    with x.s.db() as s:
        s.add(Idempotency(project_id=x.pid, actor_id=x.o.id, operation="graph.gaps.review", key=str(uuid4()),
                          payload_hash="a" * 64, response_json={"scope": {"graph_key": "example"},
                              "reviews": {gap.gap_id: {"outcome": "unconfirmed", "model_calls": 1}}}))
    monkeypatch.setattr(jobs, "collect_evidence", lambda *a, **kw: pytest.fail("must not collect"))
    cfg = SimpleNamespace(actions={"collect_evidence", "reevaluate"})
    assert worker._assessment(x.pid, x.aid, x.o, cfg, {}, {}, {"rule_id": str(uuid4())},
                              (module["source_release_id"], "example", gap)) is None
    assert steps[-1]["code"] == "REVIEW_DELIVERY_PENDING"
