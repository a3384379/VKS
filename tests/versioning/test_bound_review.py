"""Replay only the bound citation. Compare receipt fragments independently."""
from uuid import uuid4

import pytest
from vks_api.graph_review_citations import CitationIndex, ReplyRejected, bound_quotes, quote_positions, resolve
from vks_api.graph_review_comparison import _coverage

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_incremental import ANSWER, data
from tests.versioning.test_graph_review_recovery import lose_decision
from tests.versioning.test_review_citations import evidence, model

x, auto, materials, pilot = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot


@fixtures.pytestmark
def test_numbered_proof_recovers_without_model_when_another_chapter_repeats_text(x, monkeypatch):
    first, _ = x.add_doc("适用本地渠道。\n" + ANSWER)
    second, _ = x.add_doc("适用其他渠道。\n" + ANSWER)
    rid = x.snapshot("sources")
    x.change(rid, x.public)
    x.submit(rid, dict(first, claim=ANSWER), reassess=False)
    calls = model(monkeypatch, lambda item, n: [evidence(next(
        f["id"] for f in item["focus"] if f["quote"] == ANSWER
    ))])
    verified, _ = x.submit(rid, dict(second, key="other", claim="适用其他渠道。"))
    assert verified["status"] == "已核实" and len(calls) == 1
    with pytest.raises(ReplyRejected, match="多个章节"):
        resolve(calls[0], [ANSWER])
    lose_decision(x, verified["key"])
    request = {"operation_id": str(uuid4()), "gap_ids": [verified["gap_id"]]}
    for _ in range(2):
        restored = data(x.review(**request))["modules"][0]["gaps"][0]
        assert restored["status"] == "已核实"
        assert restored["verification_evidence"] == verified["verification_evidence"]
        assert restored["review_receipt"]["model_calls"] == 0
    assert len(calls) == 1


def test_bound_location_rechecks_focus_source_and_context():
    index = CitationIndex()
    focus = "渠道回查规则。" + ANSWER
    index.add("source", "a", ANSWER + "\n" + focus, claim=focus, document="doc")
    index.add("copy", "b", "另一份记录。" + ANSWER, document="doc")
    item = {"excerpts": index.excerpts, "focus": index.focus, "question": "处理方法？", "missing": "渠道规则"}
    proof = {"quotes": [ANSWER], "members": ["source"], "reason": "已核对"}
    resolved = bound_quotes(item, index, proof)
    assert quote_positions(item, resolved) == [(0, index.excerpts[0].rindex(ANSWER))]
    for rejected in (dict(proof, members=["unknown"]), dict(proof, quotes=["另一份记录。" + ANSWER]),
                     dict(proof, quotes=[""]), dict(proof, members=[])):
        with pytest.raises(ReplyRejected):
            bound_quotes(item, index, rejected)
    with pytest.raises(ReplyRejected):
        bound_quotes(dict(item, context_only=["C1"]), index, proof)
    index.originals[0] = "引用文字不连续。"
    with pytest.raises(ReplyRejected):
        bound_quotes(item, index, proof)


def test_fragment_counts_do_not_combine_spans_or_equate_identical_chapters():
    index = CitationIndex()
    for key, chapter in [("a", "one"), ("b", "one"), ("c", "two"), ("d", "three"), ("e", "four")]:
        index.add(key, chapter, ANSWER, document="doc")
    proof = {"members": ["a", "c", "d", "e"], "quotes": [ANSWER] * 4}
    spans = {("doc", "one"): [ANSWER], ("doc", "two"): [ANSWER[:6], ANSWER[6:]], ("doc", "four"): [ANSWER]}
    count, chapters, checks = _coverage(index, proof, spans, {"e"}, incomplete=False)
    assert count == 2
    assert chapters.model_dump() == {"full": 1, "partial": 1, "absent": 1, "unproven": 1}
    assert checks == ["located", "missing_span", "absent_chapter", "unproven"]
    count, chapters, checks = _coverage(index, proof, spans, {"e"}, incomplete=True)
    assert count == 2 and chapters.unproven == 2
    assert checks == ["located", "unproven", "unproven", "unproven"]
