"""A review may cite a later chapter than the graph that owns the question."""

import pytest

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_incremental import ANSWER, data, direct, import_document, overview

x, auto, materials, pilot, gap = (
    fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot, fixtures.pytestmark,
)


@gap
@pytest.mark.parametrize("change", ["sibling", "body", "hidden"])
def test_review_anchor_across_document_edits(x, change):
    _, _, _, _, package = direct(x)

    def replace(text, sibling):
        job = import_document(x.auto, f"# 渠道处理\n\n{text}\n\n## 其他章节\n\n{sibling}\n",
                              package_id=package["package_id"])
        x.s.cancel_job(x.o, job, pid=x.pid)

    replace(ANSWER, "第一次修订")
    data(x.review(gap_ids=[x.read()["gap_id"]]))
    prior = x.read()
    assert prior["status"] == "已核实"
    assert any(r["key"].startswith("anchor_") for r in prior["verification_evidence"])
    first = x.snapshot("review")
    replace(ANSWER + ("\n但冻结账户禁止回查。" if change == "body" else ""), "第二次修订")
    count = len(x.calls)
    current = x.read()
    second = x.snapshot("edited")
    for row in [current, overview(x, second)["gaps"][0], x.read()]:
        if change == "body":
            assert row["status"] == "待验证"
            assert row["assessment_state"]["validity"] == "stale"
            assert not row.get("verification_evidence")
        else:
            assert row["status"] == "已核实"
            assert row["assessment_state"] == prior["assessment_state"]
            assert row["verification_evidence"] != prior["verification_evidence"]
    assert overview(x, first)["gaps"][0]["verification_evidence"] == prior["verification_evidence"]
    assert len(x.calls) == count

    if change == "hidden":
        from vks_api.models import Artifact, Revision

        anchor = next(r for r in prior["verification_evidence"] if r["key"].startswith("anchor_"))
        with x.s.db() as db:
            section = db.get(Revision, anchor["section_revision_id"])
            art = db.get(Artifact, section.artifact_id)
            art.metadata_json = {**art.metadata_json, "requires_trace_read": True}
        token = x.s.create_token(
            x.o, x.pid, {"name": "reader", "scopes": ["knowledge:read", "knowledge:edit", "source:read"]},
        )
        restricted = {"Authorization": f"Bearer {token['token']}"}
        for params in ({"analysis_set_id": x.aid}, {"release_id": second}):
            view = data(x.w.get(x.path + "overview", headers=restricted, params=params))
            row = next(m for m in view["modules"] if m["graph_key"] == "example")["gaps"][0]
            assert not row.get("verification_evidence") and not row.get("assessment_state")
            assert row["status"] != "已核实"
        response = x.w.post(x.path + "reassess", headers=restricted, json={**x.scope, "gap_ids": [prior["gap_id"]]})
        assert response.status_code == 403
        assert len(x.calls) == count


def test_hidden_decision_does_not_fall_back_to_an_older_answer(monkeypatch):
    from types import SimpleNamespace

    from vks_api import knowledge_assessments as assessments

    gap = SimpleNamespace(key="question", assessment_state=None)
    record = {"gap_judgments": {gap.key: {"answerability": "insufficient"}}}
    target = SimpleNamespace(graph_key="graph", release=SimpleNamespace(id="release"), gaps=[gap],
                             workspace_graph=(None, record, {}))

    def latest(service, session, actor, pid, subjects, *args):
        assert not subjects
        return {}

    monkeypatch.setattr(assessments, "latest_assessments", latest)
    assessments.project_assessment_states(None, None, None, None, [target])
    assert gap.assessment_state is None


@gap
def test_incomplete_review_survives_equivalent_revision_and_new_snapshot(x):
    text = "当前只有流程图，还缺少规则详情。"
    _, _, _, _, package = direct(x, text)

    def revise(note):
        job = import_document(x.auto, f"# 渠道处理\n\n{text}\n\n## 其他章节\n\n{note}\n",
                              package_id=package["package_id"])
        x.s.cancel_job(x.o, job, pid=x.pid)

    revise("新增章节")
    data(x.review(gap_ids=[x.read()["gap_id"]]))
    original = x.read()
    assert original["status"] == "待补资料"
    calls = len(x.calls)
    previous = x.snapshot("previous")
    revise("其他章节变更")
    current = x.read()
    saved = x.snapshot("updated")
    for row in (current, overview(x, previous)["gaps"][0], overview(x, saved)["gaps"][0], x.read()):
        assert row["status"] == "待补资料"
        assert row["assessment_state"] == original["assessment_state"]
        assert row["assessment_state"]["validity"] == "current"
        assert row["assessment_state"]["answerability"] == "insufficient"
        assert not row.get("verification_evidence")
    assert len(x.calls) == calls


def test_conflict_witness_needs_exact_old_revision_and_literal_target():
    from copy import deepcopy

    from vks_api.graph_review_sources import rebind_conflict

    old = {"key": "a", "document_revision_id": "old_doc", "section_revision_id": "old_section"}
    new = {"key": "b", "document_revision_id": "new_doc", "section_revision_id": "new_section"}
    witness = {"evidence_key": "a", "document_revision_id": "old_doc", "section_revision_id": "old_section",
               "text": "不得自动执行。"}
    path = {"target_path": "steps.x", "text": "自动执行。"}
    original = {"inputs": ["a"], "conflict": {"opposing": witness, "cited": path}}
    frozen = deepcopy(original)
    updated = rebind_conflict(original, {"a": (old, new, witness["text"])})
    assert updated["conflict"]["opposing"] == {**witness, "evidence_key": "b",
                                             "document_revision_id": "new_doc", "section_revision_id": "new_section"}
    assert updated["conflict"]["cited"] == path
    assert rebind_conflict(original, {"a": (old, new, "自动执行。")}) is None
    wrong = dict(old, section_revision_id="unrelated")
    assert rebind_conflict(original, {"a": (wrong, new, witness["text"])}) is None
    assert original == frozen
