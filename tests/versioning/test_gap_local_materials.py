"""Direct evidence is scoped to a versioned question, not its author's source snapshot."""

from types import SimpleNamespace
from uuid import uuid4

from vks_api.graph_evolution_repairs import stable_fragments
from vks_api.versioning.graphs import graph_read_root
from vks_api.versioning.state_tree import StateTree

from tests.interactive.test_business_graph_authoring import authoring
from tests.versioning import test_gap_incremental as fixture
from tests.versioning.test_gap_incremental import data, overview

x, auto, materials, pilot = fixture.x, fixture.auto, fixture.materials, fixture.pilot


def state(x):
    with x.s.db() as s:
        root = graph_read_root(s, x.pid, None, x.aid)
        tree = StateTree.for_read(x.s.objects, s)
        return root, tree.record(tree.find(x.pid, root, "graphs", "example"))


@fixture.pytestmark
def test_source_preflight_and_question_only_write(x, monkeypatch):
    from vks_api import graph_gap_materials

    rid = x.frozen["release_id"]
    x.change(rid, x.public)
    ev, _ = x.add_doc()
    before, record = state(x)
    operation = str(uuid4())
    observed = []
    preflight = graph_gap_materials.preflight

    def check(graphs, s, *args, **kwargs):
        observed.append(bool(s.info.get("vks_read_only")))
        return preflight(graphs, s, *args, **kwargs)

    monkeypatch.setattr(graph_gap_materials, "preflight", check)
    preview, form = x.submit(rid, ev, operation_id=operation, preflight_only=True)
    assert observed == [True]
    assert not x.calls and state(x)[0] == before
    check = preview["source_preflight"]
    assert check["snapshot_misses"] == check["new_keys"] == [ev["key"]]
    assert not check["workspace_unresolved_keys"]
    form.pop("preflight_only")
    saved = data(x.w.post(x.path + "evidence", headers=x.h, json=form))
    assert observed == [True, False]
    assert saved["status"] == "已核实" and len(x.calls) == 1
    after, updated = state(x)
    assert after != before
    for field in ("payload_hash", "revision_id", "release_id"):
        assert record[field] == updated[field]
    assert updated["gap_materials"][saved["key"]]["evidence"] == [ev]
    ctx = authoring(x.p, x.h, rid)
    assert form["base_graph_version"] != ctx["graph_version"]
    assert not any(r["key"] == ev["key"] for r in ctx["graph"]["evidence"])
    for replay in (form, dict(form, operation_id=str(uuid4()), base_graph_version=ctx["graph_version"],
                              evidence=[dict(ev, key="alias")])):
        again = data(x.w.post(x.path + "evidence", headers=x.h, json=replay))
        assert again["review_operation_id"] == operation and len(x.calls) == 1
    assert state(x)[0] == after
    stale = dict(form, operation_id=str(uuid4()), evidence=[dict(ev, key="new", claim=ev["claim"][:-1])])
    assert x.w.post(x.path + "evidence", headers=x.h, json=stale).status_code == 412
    assert state(x)[0] == after and len(x.calls) == 1
    frozen = x.snapshot("after evidence")
    assert len(overview(x, frozen)["gaps"][0]["evidence"]) == len(saved["evidence"])
    assert not any(e["key"] == ev["key"] for e in overview(x, rid)["gaps"][0]["evidence"])


@fixture.pytestmark
def test_mixed_source_failure_is_atomic(x):
    rid = x.frozen["release_id"]
    ev, _ = x.add_doc()
    item = x.read()
    form = {**x.scope, "release_id": rid, "gap_id": item["gap_id"], "gap_key": item["key"],
            "base_graph_version": authoring(x.p, x.h, rid)["graph_version"]}
    before = state(x)
    for forged, status in [(dict(ev, key="other", content_sha256="0" * 64), 404),
                           (dict(ev, key="other", claim="伪造原句"), 422),
                           (dict(ev), 422), (dict(ev, key="public"), 422)]:
        for preview in (True, False):
            response = x.w.post(x.path + "evidence", headers=x.h,
                                json=dict(form, preflight_only=preview, evidence=[ev, forged]))
            assert response.status_code == status
            assert state(x) == before and not x.calls


def test_fragments_require_unique_boundaries_and_unchanged_intervening_conditions():
    doc = SimpleNamespace(id=uuid4())
    claim = "必须先完成授权。 结果：核对原始流水。"
    middle = "\n\n提交前核对。\n\n仅允许本人操作。\n\n保留流水。\n\n"
    text = "必须先完成授权。" + middle + "结果：核对原始流水。"
    original = SimpleNamespace(id=uuid4(), name="授权", content=text)

    def locate(value):
        current = SimpleNamespace(id=uuid4(), name="授权", content=value)
        return stable_fragments(doc, original, doc, current, claim)

    assert [p.quote for p in locate(text)] == claim.split(" ")
    assert not locate(text + "\n\n必须先完成授权。")
    assert not locate(text.replace("仅允许本人", "允许其他人"))
    assert not locate(text.replace("结果：", "例外："))
    assert not locate(text.replace(middle, " "))
    assert not locate("结果：核对原始流水。" + middle + "必须先完成授权。")


@fixture.pytestmark
def test_sibling_regression_aborts_before_dispatch(x, monkeypatch):
    from vks_api import graph_gap_review as review

    rid = x.frozen["release_id"]
    x.change(rid, x.public)
    x.change(rid, lambda g: g["gaps"].append({**g["gaps"][0], "missing_evidence": "另一项回查规则"}))
    ev, _ = x.add_doc()
    item = fixture.gaps(x)[0]
    form = {**x.scope, "release_id": rid, "gap_id": item["gap_id"], "gap_key": item["key"],
            "base_graph_version": authoring(x.p, x.h, rid)["graph_version"], "evidence": [ev]}
    before = state(x)
    read = review.overview
    injected = []

    def regress(*args, **kwargs):
        view = read(*args, **kwargs)
        gaps = [g for m in view.modules for g in m.gaps]
        if any(r.key == ev["key"] for g in gaps for r in g.evidence):
            other, = (g for g in gaps if g.gap_id != item["gap_id"])
            other.status = "已核实"
            injected.append(other.gap_id)
        return view

    monkeypatch.setattr(review, "overview", regress)
    response = x.w.post(x.path + "evidence", headers=x.h, json=form)
    assert injected and response.status_code == 412
    assert state(x) == before and not x.calls


def test_offline_materials_verify_shared_reference_once():
    import pytest
    from vks_api.graph_offline_replay import GraphReplay
    from vks_api.service import DomainError

    ref = {"key": "primary", "document_revision_id": str(uuid4()), "section_revision_id": str(uuid4()),
           "content_sha256": "f" * 64, "claim": "只有本人可以操作。"}
    selected = {"gap_materials": {key: {"evidence": [dict(ref)]} for key in ("a", "b")}}
    calls = []
    replay = SimpleNamespace(evolution=SimpleNamespace(_visible=lambda *args: calls.append(args[-1])))
    session = SimpleNamespace(get=lambda *args: SimpleNamespace(content=ref["claim"]))
    tree = SimpleNamespace(records=lambda *args: [])

    def verify():
        GraphReplay._verify_supplements(replay, session, None, "pid", tree, "root", selected)

    verify()
    assert len(calls) == len(calls[0]) == 1
    selected["gap_materials"]["b"]["evidence"][0]["claim"] = "其他人可以操作。"
    with pytest.raises(DomainError):
        verify()
    assert len(calls) == 1


@fixture.pytestmark
def test_preview_and_publish_keep_local_proof_without_changing_draft(x):
    from vks_api.graph_gap_materials import preview_pair
    from vks_api.versioning.graphs import graph_revision

    rid = x.frozen["release_id"]
    x.change(rid, x.public)
    ev, _ = x.add_doc()
    item, _ = x.submit(rid, ev)
    assert item["status"] == "已核实"
    _, record = state(x)
    with x.s.db() as s:
        graph = graph_revision(x.s, s, x.pid, record).graph
        draft = graph.model_copy(deep=True)
        before, after = preview_pair(graph, draft, record)
        assert before == after and before != graph and draft == graph
        assert ev["key"] in after.gaps[0].evidence_keys and ev["key"] not in draft.gaps[0].evidence_keys
        draft.gaps = []
        assert ev["key"] not in {row.key for row in preview_pair(graph, draft, record)[1].evidence}
    x.change(rid, lambda g: g.update(title="更新图谱标题"))
    live = x.read()
    assert live["status"] == "已核实" and live["gap_id"] == item["gap_id"]
    assert live["verification_evidence"] == item["verification_evidence"] and len(x.calls) == 1
