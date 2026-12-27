"""Exercise a saved independent assessment across an automatic proof's retirement."""

from copy import deepcopy
from uuid import uuid4

import pytest
from vks_api import assessment_inheritance as pins
from vks_api.business_graphs import BusinessGraphService
from vks_api.graph_proofs import proof_map
from vks_api.versioning.graphs import update_graph_workspace

from tests.documents.test_knowledge_maintenance import _data
from tests.versioning import test_assessment_inheritance as fixtures
from tests.versioning.test_assessment_inheritance import assess, comparison, import_document, overview

x, auto, materials, pilot, pytestmark = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot, fixtures.pytestmark


def selection(x, s, release=None):
    tree, root = BusinessGraphService(x.s)._selected_graphs(s, x.o, x.pid, release, None if release else x.aid)
    ref = tree.find(x.pid, root, "graphs", "example")
    record = tree.record(ref)
    entry = pins.review_pins(pins.review_index(tree, x.pid, root), record)
    return ref, record, entry


def retired_proof(x, *, tracked=False, answerability="insufficient"):
    text, package, auth, prefix, receipt = assess(x, answerability=answerability, evolve=False)
    key = receipt["subject"]["gap_key"]
    job = import_document(x.auto, text.replace("进入", "暂缓"), package_id=package)
    x.s.cancel_job(x.o, job, pid=x.pid)
    # The independent assessment and an older automatic proof can coexist.
    # Only the legacy graph layout needs seeding. Use normal saves thereafter.
    with x.s.db() as s:
        ref, record, _ = selection(x, s)
        legacy = dict(record, previous_graph_ref=ref, auto_resolved_gaps={key: "private"})
        if not tracked:
            legacy.pop("gap_ids")
        update_graph_workspace(x.s, s, x.pid, x.o.id, [legacy])
    source = x.snapshot("before evidence repair")
    original = overview(x, source)["gaps"][0]
    assert original["assessment_state"]["assessment_id"] == receipt["assessment_id"]
    assert original["assessment_state"]["validity"] == "stale"

    def repair(graph):
        # Replace an old graph summary, leaving the proof member and question intact.
        next(e for e in graph["evidence"] if e["key"] == "public")["claim"] = "The example."

    x.change(source, repair)
    with x.s.db() as s:
        ref, parent, _ = selection(x, s, source)
        _, current, _ = selection(x, s)
        assert current["previous_graph_ref"] == ref and bool(parent.get("gap_ids")) == tracked
        assert key in proof_map(parent) and key not in proof_map(current)
        assert current["gap_reviews"][key] == "proof_changed"
    return source, original, receipt, auth, prefix


@pytest.mark.parametrize("tracked", [False, True], ids=["legacy", "tracked"])
@pytest.mark.parametrize("answerability", ["insufficient", "answerable"])
def test_save_and_reread_retired_proof(x, tracked, answerability):
    source, original, receipt, auth, prefix = retired_proof(x, tracked=tracked, answerability=answerability)
    key = original["key"]
    rid = receipt["assessment_id"]
    with x.s.db() as s:
        _, _, entry = selection(x, s)
        pin = entry.get("assessment_pins", {}).get(key)
        assert pin and pin["assessment_id"] == rid and pin["history_only"]
    gap = x.read()
    state = gap["assessment_state"]
    assert gap["gap_id"] == original["gap_id"] and gap["review_reason"] == "proof_changed"
    assert gap["status"] == "待验证" and not gap.get("verification_evidence")
    assert state["assessment_id"] == rid and state["answerability"] == answerability
    assert state["validity"] == "stale" and {"evidence_changed", "history_only"} <= set(state["stale_reasons"])
    assert comparison(x)["original_fingerprint_matches"]
    for n in range(2):
        saved = x.snapshot(f"new version {n}")
        assert overview(x, saved)["gaps"][0]["assessment_state"] == state
        x.change(saved, lambda graph, n=n: graph["gaps"][0].update(progress_note=f"核对记录 {n}"))
        assert x.read()["assessment_state"] == state
    assert overview(x, source)["gaps"][0] == original
    issues = _data(x.w.get(prefix + "/maintenance-issues", params={"analysis_set_id": x.aid}, headers=auth))
    match = next(row for row in issues if row["gap_key"] == key)
    assert match["assessment"]["assessment_id"] == rid and match["assessment"]["validity"] == "stale"
    assert not x.calls


@pytest.mark.parametrize("first_write", ["snapshot", "edit", "evidence"])
def test_recover_disconnected_history_before_next_write(x, first_write):
    from vks_api.graph_review_maintenance import reconcile_reviews
    from vks_api.versioning.models import ProjectHead

    source, original, receipt, _, _ = retired_proof(x)
    key = original["key"]
    with x.s.db() as s:
        _, record, _ = selection(x, s)
        # Simulate a workspace written by the old publisher, with no local receipt index.
        update_graph_workspace(x.s, s, x.pid, x.o.id, [record], review_entries={"example": {}})
        head = s.get(ProjectHead, x.pid).head_commit_id
    for _ in range(3):
        state = x.read()["assessment_state"]
        assert state["assessment_id"] == receipt["assessment_id"]
        assert state["validity"] == "stale" and "history_only" in state["stale_reasons"]
    report = reconcile_reviews(x.s, apply=True)
    assert not report["restored"] and not report["history_linked"] and not report["errors"]
    with x.s.db() as s:
        assert s.get(ProjectHead, x.pid).head_commit_id == head
        assert not selection(x, s)[2].get("assessment_pins")

    if first_write == "snapshot":
        saved = x.snapshot("freeze recovered history")
        assert overview(x, saved)["gaps"][0]["assessment_state"] == state
    elif first_write == "edit":
        x.change(source, lambda graph: graph["gaps"][0].update(progress_note="核对旧版规则"))
    else:
        extra, _ = x.add_doc("新增的超时核对记录。", filename="later.md")
        checked, _ = x.submit(source, extra, preflight_only=True, reassess=False)
        assert checked["source_preflight"]["snapshot_misses"] == [extra["key"]]
        with x.s.db() as s:
            assert not selection(x, s)[2].get("assessment_pins")
        updated, _ = x.submit(source, extra, reassess=False)
        assert updated["assessment_state"] == state
        assert extra["key"] in {e["key"] for e in updated["evidence"]}
    with x.s.db() as s:
        _, _, entry = selection(x, s)
        pin = entry["assessment_pins"][key]
        assert pin["history_only"] and pin["assessment_id"] == receipt["assessment_id"]
    assert x.read()["assessment_state"] == state and overview(x, source)["gaps"][0] == original
    assert not x.calls


def test_evidence_append_rolls_back_if_history_is_lost(x, monkeypatch):
    from vks_api import graph_gap_review

    source, _, _, _, _ = retired_proof(x)
    with x.s.db() as s:
        _, record, _ = selection(x, s)
        update_graph_workspace(x.s, s, x.pid, x.o.id, [record], review_entries={"example": {}})
    extra, _ = x.add_doc("超时核对记录补充。", filename="new-append.md")
    before = x.read()
    sent, form = x.submit(source, extra, preflight_only=True, reassess=False)
    assert sent["assessment_state"] == before["assessment_state"]
    form.pop("preflight_only")
    with monkeypatch.context() as patch:
        patch.setattr(graph_gap_review, "_append_history", lambda *args: None)
        response = x.w.post(x.path + "evidence", headers=x.h, json=form)
        assert response.status_code == 412 and response.json()["error"]["code"] == "VKS_VERSION_CONFLICT"
    assert x.read() == before
    saved = _data(x.w.post(x.path + "evidence", headers=x.h, json=form))
    assert saved["assessment_state"] == before["assessment_state"]
    assert _data(x.w.post(x.path + "evidence", headers=x.h, json=form)) == saved
    assert not x.calls


@pytest.mark.parametrize("enough", [False, True, pytest.param(None, id="private")])
def test_new_review_supersedes_history_once(x, enough):
    if enough is not None:
        x.change(x.frozen["release_id"], x.public)
    source, original, receipt, _, _ = retired_proof(x)
    with x.s.db() as s:
        _, record, _ = selection(x, s)
        update_graph_workspace(x.s, s, x.pid, x.o.id, [record], review_entries={"example": {}})
    evidence, _ = x.add_doc(filename="addition.md") if enough is not False else x.add_doc("只有回查入口。", filename="addition.md")
    operation = str(uuid4())
    preview, form = x.submit(source, evidence, operation_id=operation, preflight_only=True)
    assert preview["assessment_state"]["assessment_id"] == receipt["assessment_id"] and not x.calls
    form.pop("preflight_only")
    result = _data(x.w.post(x.path + "evidence", headers=x.h, json=form))
    repeated = _data(x.w.post(x.path + "evidence", headers=x.h, json=form))
    assert repeated["review_operation_id"] == result["review_operation_id"] == operation
    assert overview(x, source)["gaps"][0] == original
    if enough is None:
        # Read access to the predecessor does not authorize a model send.
        assert result["review_notice"] and not x.calls
        for gap in (result, repeated, x.read()):
            assert gap["status"] == "待验证" and gap["assessment_state"] == preview["assessment_state"]
            assert len(gap["evidence"]) == len(preview["evidence"]) + 1
        return
    for gap in (result, repeated, x.read()):
        assert gap["gap_id"] == original["gap_id"]
        assert gap["status"] == ("已核实" if enough else "待补资料")
        state = gap["assessment_state"]
        assert state["answerability"] == ("answerable" if enough else "insufficient")
        assert state["validity"] == "current" and state.get("assessment_id") != receipt["assessment_id"]
    assert len(x.calls) == 1


def test_disconnect_rejects_broken_lineage_or_receipt(x, monkeypatch):
    from vks_api import knowledge_assessments as assessments
    from vks_api.service import DomainError

    _, original, receipt, _, _ = retired_proof(x)
    key = original["key"]
    with x.s.db() as s:
        ref, record, _ = selection(x, s)

        def recover(row=record):
            return pins.predecessor_pins(x.s, s, x.o, x.pid, row)

        assert recover()[key]["assessment_id"] == receipt["assessment_id"]
        for change in (
            {"previous_graph_ref": ref},
            {"gap_ids": {key: "e" * 64}},
            {"gap_ids": {key: original["gap_id"], "other": original["gap_id"]}},
            {"gap_judgments": {key: {}}},
            {"gap_invalidations": {key: "stale"}},
            {"gap_reviews": {key: "scope_changed"}},
        ):
            assert not recover(dict(record, **change)), change
        saved = assessments._stored_receipt(x.s, s, x.o, x.pid, receipt["assessment_id"])
        for fault in ("binding", "question", "support", "fingerprint", "excerpt", "release"):
            damaged = deepcopy(saved)
            verdict = damaged["receipt"]
            if fault == "binding":
                verdict["quotes"][0]["item_id"] = "a" * 64
            elif fault == "question":
                damaged["question"] = "a" * 64
            elif fault == "support":
                damaged["supporting"] = []
            elif fault == "fingerprint":
                verdict["input_fingerprint"] = "a" * 64
            elif fault == "excerpt":
                # Valid item binding and fingerprint cannot replace a missing original excerpt.
                context = deepcopy(damaged["used_evidence"][0])
                context["quote"] = "空" * len(context["quote"])
                damaged["used_evidence"].append(context)
                verdict["input_fingerprint"] = assessments._input_fingerprint(
                    damaged["question"], damaged["used_evidence"], verdict["evaluator_version"],
                    verdict.get("model_config_fingerprint"),
                )
            else:
                damaged["graph_release_id"] = record["release_id"]
            with monkeypatch.context() as patch:
                patch.setattr(assessments, "_stored_receipt", lambda *args, damaged=damaged: damaged)
                assert not recover(), fault

        def denied(*args):
            raise DomainError("VKS_FORBIDDEN", "无权限", 403)

        with monkeypatch.context() as patch:
            patch.setattr(assessments, "_authorize_receipt_inputs", denied)
            assert not recover()

        def ambiguous(*args):
            raise DomainError("VKS_DOCUMENT_SECTIONS_UNRESOLVED", "章节不唯一", 409)

        with monkeypatch.context() as patch:
            patch.setattr(pins, "_original_inputs", ambiguous)
            assert not recover()
        monkeypatch.setattr(pins, "_latest_pin", lambda *a, **kw: False)
        assert not recover()
    assert not x.calls
