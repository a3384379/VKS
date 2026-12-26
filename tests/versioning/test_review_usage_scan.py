"""A local billing scan must not expose questions, clear locks or dispatch requests."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import select
from vks_api import ai_gateway
from vks_api.graph_review_scan import scan_usage
from vks_api.models import Idempotency
from vks_api.service import DomainError

from scripts.scan_graph_review_usage import main
from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_dispatch_interlock import background, blocked
from tests.versioning.test_gap_acceptance import prepare
from tests.versioning.test_gap_incremental import ANSWER

x, auto, materials, pilot, pytestmark = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot, fixtures.pytestmark


@pytest.mark.parametrize("kind", ["interactive", "maintenance"])
def test_scan_preserves_unknown_and_writes_only_private_report(x, tmp_path, monkeypatch, capsys, kind):
    gap = prepare(x, ANSWER)
    sent = []

    def timeout(*args):
        sent.append(True)
        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "private error", 503, details={"failure_class": "timeout"})

    monkeypatch.setattr(ai_gateway, "request_model", timeout)
    if kind == "interactive":
        op = str(uuid4())
        assert x.review(gap_ids=[gap["gap_id"]], operation_id=op).status_code == 503
    else:
        with pytest.raises(DomainError):
            background(x, gap)()

    capsys.readouterr()
    folder = tmp_path / "private"
    folder.mkdir(mode=0o700)
    report = folder / "report.json"
    args = ["--data-dir", str(x.s.data_dir), "--project-id", x.pid, "--report", str(report)]
    assert main(args) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == {"projects": 1, "issues": 1, "incomplete": False}
    assert report.stat().st_mode & 0o077 == 0
    raw = report.read_text()
    assert ANSWER not in raw and "private error" not in raw and gap["gap_id"] not in raw
    entry, = json.loads(raw)["findings"]
    assert entry["kind"] == kind and entry["project_id"] == x.pid
    if kind == "interactive":
        assert entry["operation_id"] == op
    attempt, = entry["attempts"]
    assert attempt["usage_basis"] == "estimated" and "input_tokens" not in attempt
    with pytest.raises(SystemExit):
        main(args)
    with pytest.raises(SystemExit):
        main(args[:-2] + ["--apply"])
    assert scan_usage(x.s, str(uuid4()))["findings"] == []
    assert blocked(x, gap) == {gap["key"]: "uncertain_send"} and len(sent) == 1


def test_scan_hides_legacy_payload_and_fails_closed_without_management(x, monkeypatch):
    with x.s.db() as s:
        s.add(Idempotency(project_id=x.pid, actor_id=x.o.id, key="secret-operation-key",
                          operation="graph.gaps.review", payload_hash="a" * 64, response_json={
                              "reviews": {"private-key": {"model_calls": 1, "outcome": "unconfirmed"}}}))
    report = scan_usage(x.s, x.pid)
    assert report["issues"] == 1 and report["findings"][0]["issue"] == "legacy"
    assert "private-key" not in str(report) and "secret-operation" not in str(report)
    require = x.s.require

    def deny(session, actor, pid, scope):
        if scope == "project:manage":
            raise DomainError("VKS_FORBIDDEN", "denied", 403)
        require(session, actor, pid, scope)

    monkeypatch.setattr(x.s, "require", deny)
    assert scan_usage(x.s, x.pid) == {"projects": 0, "incomplete": True, "issues": 0, "findings": []}


def test_maintenance_lost_result_is_not_treated_as_available(x):
    gap = prepare(x, ANSWER)
    background(x, gap)()
    assert scan_usage(x.s, x.pid)["issues"] == 0
    with x.s.db() as s:
        row = s.scalar(select(Idempotency).filter_by(project_id=x.pid, operation="evaluation.maintenance.result"))
        row.response_json = dict(row.response_json, digest="a" * 64)
    report = scan_usage(x.s, x.pid)
    assert report["findings"][0]["issue"] == "receipt_unreadable"


def test_legacy_version_conflict_is_not_an_uncertain_delivery(x):
    with x.s.db() as s:
        s.add(Idempotency(project_id=x.pid, actor_id=x.o.id, key=str(uuid4()),
                          operation="graph.gaps.review", payload_hash="b" * 64, response_json={
                              "state": "unconfirmed", "code": "VKS_VERSION_CONFLICT",
                              "reviews": {"legacy": {"model_calls": 1, "outcome": "unconfirmed"}}}))
    assert scan_usage(x.s, x.pid) == {"projects": 1, "incomplete": False, "issues": 0, "findings": []}
