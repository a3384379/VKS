"""A lost write-time decision is recoverable only from its exact immutable predecessor."""

from copy import deepcopy
from uuid import uuid4

import pytest
from vks_api.graph_review_history import carry_history
from vks_api.versioning.graphs import graph_read_root, update_graph_workspace
from vks_api.versioning.state_tree import StateTree

from tests.interactive.test_business_graph_authoring import authoring, save
from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_incremental import data, direct, overview

x, auto, materials, pilot, pytestmark = (
    fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot, fixtures.pytestmark,
)


def lose_decision(x, key, fault=None):
    with x.s.db() as s:
        tree = StateTree.for_read(x.s.objects, s)
        root = graph_read_root(s, x.pid, None, x.aid)
        ref = tree.find(x.pid, root, "graphs", "example")
        prior = tree.record(ref)
        record = deepcopy(prior)
        record["previous_graph_ref"] = ref
        record["gap_judgments"].pop(key)
        for field in ("auto_resolved_gaps", "gap_proof_sets", "gap_statuses"):
            record.get(field, {}).pop(key, None)
        carry_history(prior, record)
        if fault == "identity":
            record["gap_ids"][key] = "a" * 64
        if fault == "scope":
            record["gap_reviews"][key] = "scope_changed"
        if fault == "archive":
            record["review_history"][key][-1]["inputs"] = []
        update_graph_workspace(x.s, s, x.pid, x.o.id, [record], kind="graph.gap_status")


@pytest.mark.parametrize("fault", [None, "identity", "scope", "archive"])
def test_recovery_before_dispatch(x, fault):
    direct(x)
    verified = x.read()
    assert verified["status"] == "已核实"
    lose_decision(x, verified["key"], fault)
    stale = x.read()
    assert stale["status"] == ("待补资料" if fault == "scope" else "待验证")
    frozen = x.snapshot("lost")
    calls = len(x.calls)
    request = {"gap_ids": [stale["gap_id"]], "operation_id": str(uuid4())}
    for _ in range(2):
        result = data(x.review(**request))["modules"][0]["gaps"][0]
        assert result["review_receipt"]["model_calls"] == int(bool(fault))
        assert result["status"] == "已核实"
        assert len(x.calls) == calls + int(bool(fault))
    assert x.read()["verification_evidence"] == verified["verification_evidence"]
    assert overview(x, frozen)["gaps"][0]["status"] == stale["status"]


def test_unexplained_loss_aborts_publication(x, monkeypatch):
    from vks_api import business_graph_generation

    direct(x)
    before = x.read()
    rid = x.snapshot("verified")
    ctx = authoring(x.p, x.h, rid)
    graph = deepcopy(ctx["graph"])
    graph["title"] += "（重新整理）"
    monkeypatch.setattr(business_graph_generation, "retained_gap_proofs", lambda *a, **kw: {})
    monkeypatch.setattr(x.s.objects, "put", lambda *args: pytest.fail("preflight must precede object writes"))
    response = save(x.p, x.h, ctx, graph)
    assert response.status_code == 409
    assert "verification_regression" in response.text
    assert authoring(x.p, x.h, rid)["graph_version"] == ctx["graph_version"]
    assert x.read() == before


def test_lost_local_receipt_aborts_publication(x, monkeypatch):
    from vks_api import assessment_inheritance

    from tests.versioning.test_assessment_inheritance import assess

    assess(x)
    x.change(x.snapshot("initial"), lambda graph: graph.update(title="保留历史"))
    before = x.read()
    ctx = authoring(x.p, x.h, x.snapshot("pinned"))
    graph = deepcopy(ctx["graph"])
    graph["title"] += "（重新整理）"
    monkeypatch.setattr(assessment_inheritance, "carry_receipts", lambda *a, **kw: {})
    response = save(x.p, x.h, ctx, graph)
    assert response.status_code == 409
    assert "verification_regression" in response.text
    assert x.read()["assessment_state"] == before["assessment_state"]


def test_publication_guard_checks_the_entire_answer_not_just_proof_keys(x):
    from vks_api.business_graphs import BusinessGraphService
    from vks_api.graph_review_recovery import guard_regressions
    from vks_api.service import DomainError
    from vks_api.versioning.graphs import graph_revision

    direct(x)
    key = x.read()["key"]
    graphs = BusinessGraphService(x.s)
    with x.s.db() as s:
        tree, root = graphs._selected_graphs(s, x.o, x.pid, None, x.aid)
        record = tree.record(tree.find(x.pid, root, "graphs", "example"))
        graph = graph_revision(x.s, s, x.pid, record).graph
        analysis, _ = graphs.reading.baseline(s, x.o, x.pid, analysis_set_id=x.aid, graph=True)
        choices, _ = graphs.reading.selections(s, analysis, None)
        for field in ("inputs", "members", "quotes", "reason", "supplements"):
            modified = deepcopy(record)
            modified["gap_judgments"][key][field] = [] if field != "reason" else "其他判断"
            if field == "supplements":
                modified["gap_judgments"][key][field] = [graph.evidence[0].model_dump(mode="json")]
            args = (graphs, s, x.o, x.pid, choices, graph, graph, record, modified)
            with pytest.raises(DomainError) as error:
                guard_regressions(*args, (), ())
            assert error.value.details["reason"] == "verification_regression"
            guard_regressions(*args, {key}, ())


def test_publication_guard_protects_supplement_members_and_accepts_equivalent_revisions(x):
    from vks_api.business_graphs import BusinessGraphService
    from vks_api.graph_review_recovery import guard_regressions
    from vks_api.service import DomainError
    from vks_api.versioning.graphs import graph_revision

    from tests.versioning.test_gap_incremental import ANSWER, template, two

    two(x)
    template(x, [(0, ANSWER)], "first")
    data(x.review(gap_ids=[x.read()["gap_id"]]))
    g = x.read()
    assert g["status"] == "已核实"
    key = g["key"]
    calls = len(x.calls)
    graphs = BusinessGraphService(x.s)

    def selected(s):
        tree, root = graphs._selected_graphs(s, x.o, x.pid, None, x.aid)
        return tree.record(tree.find(x.pid, root, "graphs", "example"))

    with x.s.db() as s:
        prior = selected(s)
    template(x, [(1, "审核完成后通过短信通知用户。")], "second")
    with x.s.db() as s:
        current = selected(s)
        old = prior["gap_judgments"][key]
        new = current["gap_judgments"][key]
        assert old["supplements"] != new["supplements"] and old["quotes"] == new["quotes"]
        before, after = (graph_revision(x.s, s, x.pid, row).graph for row in (prior, current))
        analysis, _ = graphs.reading.baseline(s, x.o, x.pid, analysis_set_id=x.aid, graph=True)
        choices, _ = graphs.reading.selections(s, analysis, None)

        def check(record):
            guard_regressions(graphs, s, x.o, x.pid, choices, before, after, prior, record, (), ())

        check(current)
        for damage in ("drop", "digest", "claim", "wrong_source", "rename", "duplicate"):
            proposed = deepcopy(current)
            judgment = proposed["gap_judgments"][key]
            pin = judgment["supplements"][0]
            if damage == "drop":
                del judgment["supplements"]
            elif damage == "digest":
                pin["content_sha256"] = "0" * 64
            elif damage == "claim":
                pin["claim"] += "已改写"
            elif damage == "wrong_source":
                other = after.evidence[0].model_dump(mode="json")
                for field in ("document_revision_id", "section_revision_id", "content_sha256"):
                    pin[field] = other[field]
            elif damage == "rename":
                for field in ("inputs", "members"):
                    judgment[field] = ["different" if name == pin["key"] else name for name in judgment[field]]
                pin["key"] = "different"
            else:
                judgment["supplements"].append(pin)
            with pytest.raises(DomainError) as error:
                check(proposed)
            assert error.value.details["reason"] == "verification_regression"
    assert x.read()["status"] == "已核实" and len(x.calls) == calls


@pytest.mark.parametrize("error, status", [("VKS_EVIDENCE_STALE", 412), ("VKS_INTEGRITY_ERROR", 422)])
def test_stale_review_isolated_from_storage_failure(x, monkeypatch, error, status):
    from vks_api import graph_review_maintenance
    from vks_api.service import DomainError

    direct(x)
    lose_decision(x, x.read()["key"])
    calls = len(x.calls)

    def unavailable(*args, **kwargs):
        raise DomainError(error, "unavailable", status)

    monkeypatch.setattr(graph_review_maintenance, "prepare", unavailable)
    result = graph_review_maintenance.reconcile_reviews(x.s, apply=True)
    assert result[error] == 1
    assert result["errors"] == result.get("storage_error", 0) == int(error == "VKS_INTEGRITY_ERROR")
    assert not result["restored"] and x.read()["status"] == "待验证" and len(x.calls) == calls


@pytest.mark.parametrize("fault", [None, "identity", "scope", "archive", "busy", "uncertain"])
def test_model_free_batch_recovery(x, fault):
    from vks_api.graph_review_maintenance import reconcile_reviews
    from vks_api.models import Idempotency
    from vks_api.service import canonical, sha
    from vks_api.versioning.models import ProjectHead

    direct(x)
    original = x.read()
    lose_decision(x, original["key"], fault)
    frozen = x.snapshot("lost")
    before = x.read()
    calls = len(x.calls)
    with x.s.db() as s:
        head = s.get(ProjectHead, x.pid).head_commit_id
        if fault in {"busy", "uncertain"}:
            slot = sha(canonical(["example", original["gap_id"]]))
            operation = "graph.gaps.uncertain" if fault == "uncertain" else "graph.gaps.inflight"
            s.add(Idempotency(project_id=x.pid, actor_id=x.o.id, operation=operation,
                              key=sha(slot) if fault == "uncertain" else slot, payload_hash=slot, response_json={}))

    if fault in {"busy", "uncertain"}:
        hold = "inflight" if fault == "busy" else "uncertain_send"
        before = {**before, "review_hold": hold}
        assert x.read() == before
    preview = reconcile_reviews(x.s)
    assert preview["eligible"] == int(not fault), preview
    assert not preview["restored"] and x.read() == before
    with x.s.db() as s:
        assert s.get(ProjectHead, x.pid).head_commit_id == head
    result = reconcile_reviews(x.s, apply=True)
    assert result["restored"] == int(not fault), result
    assert not result["errors"]
    current = x.read()
    if fault:
        assert current == before
    else:
        assert current["status"] == "已核实"
        assert current["verification_evidence"] == original["verification_evidence"]
        assert current["review_history"] == before["review_history"]
    assert overview(x, frozen)["gaps"][0]["status"] == before["status"]
    assert not reconcile_reviews(x.s, apply=True)["restored"]
    assert len(x.calls) == calls


def test_first_read_after_restart_restores_without_dispatch_or_schedule(x, monkeypatch):
    from fastapi.testclient import TestClient
    from vks_api import graph_evolution_schedule, graph_gap_review
    from vks_api.app import create_app
    from vks_api.versioning.models import ProjectHead

    direct(x)
    gap = x.read()
    lose_decision(x, gap["key"])
    monkeypatch.setattr(graph_gap_review, "evaluate_gap_materials", lambda *a, **kw: pytest.fail("model dispatch"))
    monkeypatch.setattr(graph_evolution_schedule, "record_event", lambda *a, **kw: pytest.fail("evolution event"))
    with x.s.db() as s:
        initial = s.get(ProjectHead, x.pid).workspace_generation
    for restored in (1, 0):
        app = create_app(x.s.data_dir, database_url=str(x.s.engine.url), enable_worker=False)
        try:
            with TestClient(app) as web:
                result = data(web.post(x.path + "detail", headers=x.h, json={**x.scope, "gap_id": gap["gap_id"]}))
                assert result["status"] == "已核实", app.state.review_recovery
                assert result["verification_evidence"] == gap["verification_evidence"]
                assert app.state.review_recovery["restored"] == restored
                assert not app.state.review_recovery["errors"]
                with x.s.db() as s:
                    assert s.get(ProjectHead, x.pid).workspace_generation == initial + 1
        finally:
            app.state.service.engine.dispose()


def test_recovery_is_rechecked_under_lock(x, monkeypatch):
    from vks_api import graph_review_maintenance as maintenance

    direct(x)
    lose_decision(x, x.read()["key"])
    before = x.read()
    original = maintenance.historical_decision
    checked = []

    def race(*args, **kwargs):
        checked.append(True)
        return original(*args, **kwargs) if len(checked) == 1 else None

    monkeypatch.setattr(maintenance, "historical_decision", race)
    result = maintenance.reconcile_reviews(x.s, apply=True)
    assert result["eligible"] == result["changed"] == 1
    assert not result["restored"]
    assert x.read() == before


def test_restore_transaction_rollback(x, monkeypatch):
    from vks_api import graph_review_maintenance as maintenance
    from vks_api.versioning.models import ProjectHead

    direct(x)
    lose_decision(x, x.read()["key"])
    before = x.read()
    with x.s.db() as s:
        head = s.get(ProjectHead, x.pid).head_commit_id

    def abort(*args, **kwargs):
        assert update_graph_workspace(*args, **kwargs)
        raise RuntimeError("interrupted after workspace update")

    with monkeypatch.context() as patch:
        patch.setattr(maintenance, "update_graph_workspace", abort)
        result = maintenance.reconcile_reviews(x.s, apply=True)
        assert result["errors"] == 1 and not result["restored"]
    with x.s.db() as s:
        assert s.get(ProjectHead, x.pid).head_commit_id == head
    assert x.read() == before
    assert maintenance.reconcile_reviews(x.s, apply=True)["restored"] == 1


def test_disconnected_receipt_is_history_only(x):
    from vks_api.assessment_inheritance import predecessor_pins

    from tests.versioning.test_assessment_inheritance import assess

    *_, receipt = assess(x)
    key = x.read()["key"]
    x.change(x.snapshot("tracked"), lambda graph: graph.update(title="标题一"))
    source = x.snapshot("prior")
    x.change(source, lambda graph: graph.update(title="标题二"))
    with x.s.db() as s:
        tree = StateTree.for_read(x.s.objects, s)
        prior = tree.find(x.pid, graph_read_root(s, x.pid, source, None), "graphs", "example")
        current = tree.find(x.pid, graph_read_root(s, x.pid, None, x.aid), "graphs", "example")
        record = deepcopy(tree.record(current))
        record["previous_graph_ref"] = prior
        assert tree.record(prior)["gap_ids"][key] == record["gap_ids"][key]
        pin = predecessor_pins(x.s, s, x.o, x.pid, record)[key]
        assert pin["history_only"] and pin["validity"] == "stale"
        assert pin["assessment_id"] == receipt["assessment_id"]
        record["gap_ids"][key] = "a" * 64
        assert not predecessor_pins(x.s, s, x.o, x.pid, record)


@pytest.mark.parametrize("when", ["before_archive", "after_archive"])
def test_newer_independent_receipt_blocks_automatic_restore(x, when):
    from vks_api.graph_review_maintenance import reconcile_reviews
    from vks_api.knowledge_assessments import ASSESSMENT_KIND
    from vks_api.models import Artifact

    direct(x)
    key = x.read()["key"]
    if when == "after_archive":
        lose_decision(x, key)
    with x.s.db() as s:
        # Even an inaccessible receipt must block fallback to an older decision.
        s.add(Artifact(project_id=x.pid, snapshot_id=str(uuid4()), relative_path="receipt.json",
                       sha256="c" * 64, size_bytes=1, kind=ASSESSMENT_KIND, object_key="c" * 64,
                       metadata_json={"graph_key": "example", "gap_key": key}))
    if when == "before_archive":
        lose_decision(x, key)
    result = reconcile_reviews(x.s, apply=True)
    assert result.get("later_receipt") == 1, result
    assert not result["restored"] and not result["errors"]


def test_maintenance_cli_preview_uses_read_only_database(x, monkeypatch, capsys, tmp_path):
    import json
    import sys

    from sqlalchemy.exc import OperationalError
    from vks_api import graph_review_maintenance

    from scripts.reconcile_graph_reviews import main

    direct(x)
    lose_decision(x, x.read()["key"])
    run = graph_review_maintenance.reconcile_reviews

    def checked(service, **kwargs):
        if not kwargs["apply"]:
            with service.engine.connect() as connection, pytest.raises(OperationalError, match="readonly"):
                connection.exec_driver_sql("CREATE TABLE should_be_denied (n INT)")
        return run(service, **kwargs)

    monkeypatch.setattr(graph_review_maintenance, "reconcile_reviews", checked)
    args = ["reconcile_graph_reviews", "--data-dir", str(x.s.data_dir), "--project-id", x.pid]
    capsys.readouterr()
    report = tmp_path / "preview.json"
    monkeypatch.setattr(sys, "argv", args + ["--report", str(report)])
    assert main() == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview == json.loads(report.read_text())
    assert not report.stat().st_mode & 0o077
    monkeypatch.setattr(sys, "argv", [*args[:-1], str(uuid4())])
    assert main() == 3
    assert json.loads(capsys.readouterr().out)["incomplete"]
    for flags, expected in ((["--apply", "--expect-plan", preview["plan_digest"]], 1), (["--apply"], 0)):
        monkeypatch.setattr(sys, "argv", args + flags)
        assert main() == 0
        result = json.loads(capsys.readouterr().out)
        assert result["restored"] == expected, result
    assert x.read()["status"] == "已核实"


@pytest.mark.parametrize("mode", ["edit_first", "restore_first", "snapshot_first"])
def test_disconnected_receipt_survives_first_write(x, mode):
    from vks_api.graph_review_maintenance import reconcile_reviews

    from tests.versioning.test_assessment_inheritance import assess

    *_, receipt = assess(x)
    x.change(x.snapshot("tracked"), lambda graph: graph.update(title="标题一"))
    source = x.snapshot("prior")
    x.change(source, lambda graph: graph.update(title="标题二"))
    with x.s.db() as s:
        tree = StateTree.for_read(x.s.objects, s)
        parent = tree.find(x.pid, graph_read_root(s, x.pid, source, None), "graphs", "example")
        current = tree.find(x.pid, graph_read_root(s, x.pid, None, x.aid), "graphs", "example")
        record = dict(tree.record(current), previous_graph_ref=parent)
        update_graph_workspace(x.s, s, x.pid, x.o.id, [record], review_entries={"example": {}})

    before = x.read()
    state = before["assessment_state"]
    assert state["assessment_id"] == receipt["assessment_id"]
    assert "history_only" in state["stale_reasons"] and state["validity"] == "stale"
    if mode == "restore_first":
        preview = reconcile_reviews(x.s)
        assert preview["history_eligible"] == 1 and not preview["eligible"]
        result = reconcile_reviews(x.s, apply=True, expect_plan=preview["plan_digest"])
        assert result["history_linked"] == 1 and not result["restored"], result
        assert not reconcile_reviews(x.s, apply=True)["history_linked"]
        assert x.read() == before
    elif mode == "snapshot_first":
        source = x.snapshot("frozen")

    x.change(source, lambda graph: graph["gaps"][0].update(progress_note="已检查"))
    assert x.read()["assessment_state"] == state
    assert x.read()["status"] == before["status"]
    assert not x.calls


def test_plan_revalidated_and_storage_failure_reported(x, monkeypatch):
    from vks_api import graph_review_maintenance as maintenance
    from vks_api.service import DomainError

    direct(x)
    lose_decision(x, x.read()["key"])
    before = x.read()
    result = maintenance.reconcile_reviews(x.s, apply=True, expect_plan="0" * 64)
    assert result["plan_mismatch"] and result["incomplete"] and not result["restored"]

    def fail(*args, **kwargs):
        raise DomainError("VKS_OBJECT_CORRUPT", "damaged", 409)

    monkeypatch.setattr(maintenance, "update_graph_workspace", fail)
    result = maintenance.reconcile_reviews(x.s, apply=True)
    assert result["errors"] == result["storage_error"] == 1 and not result["restored"]
    assert x.read() == before


@pytest.mark.parametrize("legacy", [False, True])
def test_receipt_order_survives_snapshots_and_repeated_restore(x, legacy, monkeypatch):
    from vks_api import graph_review_authority
    from vks_api.graph_review_maintenance import reconcile_reviews
    from vks_api.knowledge_assessments import ASSESSMENT_KIND
    from vks_api.models import Artifact

    evidence, _ = x.add_doc()
    source = x.snapshot("start")
    x.change(source, x.public)
    key = x.read()["key"]

    def external():
        with x.s.db() as s:
            # Deliberately tie all wall clocks and backdate a later receipt.
            s.add(Artifact(project_id=x.pid, snapshot_id=str(uuid4()), relative_path="receipt.json",
                           created_at="2000-01-01T00:00:00Z", sha256="e" * 64, size_bytes=1,
                           kind=ASSESSMENT_KIND, object_key="e" * 64,
                           metadata_json={"graph_key": "example", "gap_key": key}))

    external()
    if legacy:
        monkeypatch.setattr(graph_review_authority, "record_origins", lambda *a: {})
    x.submit(source, evidence)
    assert x.read()["status"] == "已核实"
    lose_decision(x, key)
    first = x.snapshot("first loss")
    result = reconcile_reviews(x.s, apply=True)
    assert overview(x, first)["gaps"][0]["status"] == "待验证"
    if legacy:
        assert result["order_unproven"] and not result["restored"]
        return
    assert result["restored"] == 1, result
    x.snapshot("recovery")
    external()
    lose_decision(x, key)
    x.snapshot("second loss")
    result = reconcile_reviews(x.s, apply=True)
    assert result["later_receipt"] == 1 and not result["restored"]
    assert len(x.calls) == 1


@pytest.mark.parametrize("later", [False, True, "ambiguous_origin"])
def test_legacy_order_uses_immutable_pins_and_source_releases(x, monkeypatch, later):
    from vks_api import graph_review_authority
    from vks_api.graph_review_maintenance import reconcile_reviews
    from vks_api.knowledge_assessments import ASSESSMENT_KIND
    from vks_api.models import Artifact

    from tests.versioning.test_assessment_inheritance import assess

    x.change(x.snapshot("tracked"), x.public)
    assess(x)
    evidence, _ = x.add_doc()
    source = x.snapshot("prior receipt")
    monkeypatch.setattr(graph_review_authority, "record_origins", lambda *a: {})
    x.submit(source, evidence)
    key = x.read()["key"]
    assert x.read()["status"] == "已核实"
    verified = x.snapshot("model judgment")
    if later == "ambiguous_origin":
        origin = graph_review_authority._legacy_origin

        def ambiguous(*args, **kwargs):
            # The exact selected judgment is known but its introduction is not.
            origin(*args, **kwargs)

        monkeypatch.setattr(graph_review_authority, "_legacy_origin", ambiguous)
    if later:
        with x.s.db() as s:
            s.add(Artifact(project_id=x.pid, snapshot_id=verified, relative_path="receipt.json",
                           created_at="2000-01-01T00:00:00Z", sha256="e" * 64, size_bytes=1,
                           kind=ASSESSMENT_KIND, object_key="e" * 64,
                           metadata_json={"graph_key": "example", "gap_key": key}))
    lose_decision(x, key)
    result = reconcile_reviews(x.s, apply=True)
    if later:
        assert result.get("later_receipt") == 1 and not result["restored"], result
    else:
        assert result["restored"] == 1, result
    assert len(x.calls) == 1


def test_newer_cross_release_receipt_blocks_live_fallback_but_not_frozen_read(x):
    from vks_api.knowledge_assessments import ASSESSMENT_KIND
    from vks_api.models import Artifact

    from tests.versioning.test_assessment_inheritance import assess

    *_, receipt = assess(x)
    before = x.read()
    frozen = x.snapshot("visible receipt")
    with x.s.db() as s:
        # A later receipt from a different release cannot authorise this
        # selection. It still precludes promoting the older live answer.
        s.add(Artifact(project_id=x.pid, snapshot_id=str(uuid4()), relative_path="other.json",
                       sha256="f" * 64, size_bytes=1, kind=ASSESSMENT_KIND, object_key="f" * 64,
                       metadata_json={"graph_key": "example", "gap_key": before["key"]}))
    assert (x.read().get("assessment_state") or {}).get("assessment_id") is None
    original = overview(x, frozen)["gaps"][0]["assessment_state"]
    assert original["assessment_id"] == receipt["assessment_id"]


def test_recovery_reason_is_read_only_and_requires_visible_receipts(x):
    from vks_api.models import Artifact, Revision

    from tests.documents.test_knowledge_maintenance import _data, _fixture

    direct(x)
    checked = x.read()
    *_, mutate = _fixture(x.p)
    pack = _data(mutate("/evidence-packs", {"analysis_set_id": x.aid, "question": checked["question"]}))
    saved = _data(mutate("/assessments", {
        "graph_key": "example", "gap_key": checked["key"], "graph_release_id": overview(x)["source_release_id"],
        "pack_id": pack["pack_id"], "answerability": "insufficient", "reason": "仍缺实际操作反馈。",
        "quotes": [], "evaluator_version": "external-test",
    }))
    lose_decision(x, checked["key"])
    calls = len(x.calls)
    request = {**x.scope, "gap_id": checked["gap_id"]}
    result = data(x.w.post(x.path + "detail", headers=x.h, json=request))
    assert result["recovery_reason"] == "later_receipt" and result["status"] == "待验证"
    with x.s.db() as s:
        doc = s.get(Revision, pack["items"][0]["source"]["document_revision_id"])
        s.get(Artifact, doc.artifact_id).sensitivity = "confidential"
    limited = {"Authorization": "Bearer " + x.s.create_token(x.o, x.pid, {
        "name": "limited", "scopes": ["knowledge:read", "knowledge:edit"],
    })["token"]}
    hidden = x.w.post(x.path + "detail", headers=limited, json=request)
    assert hidden.status_code in (200, 403, 404)
    assert "recovery_reason" not in hidden.text and saved["assessment_id"] not in hidden.text
    assert len(x.calls) == calls
