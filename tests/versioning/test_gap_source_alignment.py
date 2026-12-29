"""Review a real workspace selection independently of automatic graph writes."""

import pytest
from vks_api.business_graph_gap_ai import _batches
from vks_api.service import DomainError

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_incremental import ANSWER, data, import_document, overview

x, auto, materials, pilot = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_frozen_review_resolves_the_entire_supplement_block_after_a_sibling_edit(x):
    from vks_api.business_graph_overview import gap_overview
    from vks_api.business_graphs import BusinessGraphService
    from vks_api.graph_read_facts import read_facts
    from vks_api.versioning.graphs import update_graph_workspace

    from tests.versioning.test_gap_incremental import template, two

    two(x)
    template(x, [(0, ANSWER)], "first")
    data(x.review(gap_ids=[x.read()["gap_id"]]))
    reviewed = x.read()
    assert reviewed["status"] == "已核实"
    graphs = BusinessGraphService(x.s)

    def selected(s):
        tree, root = graphs._selected_graphs(s, x.o, x.pid, None, x.aid)
        return tree.record(tree.find(x.pid, root, "graphs", "example"))

    key = reviewed["key"]
    with x.s.db() as s:
        original = selected(s)["gap_judgments"][key]
    template(x, [(1, "审核完成后通知用户。")], "second")
    with x.s.db() as s:
        record = selected(s)
        assert record["gap_judgments"][key]["supplements"] != original["supplements"]
        # Older snapshots may pin an earlier physical revision of the answer.
        # Its question heading and all its children still have to be authorized.
        record["gap_judgments"][key] = original
        record.setdefault("gap_statuses", {})[key] = reviewed["status"]
        commit = update_graph_workspace(x.s, s, x.pid, x.o.id, [record])
    # Name this historical commit directly. A new live checkpoint would
    # refresh its pins before the frozen-reader regression is exercised.
    rid = x.auto[5].save_named(
        x.o, x.pid, {"name": "pinned-block", "commit_id": commit["commit_id"]}, None, "pinned-block",
    )["release_id"]

    def snapshot(scoped):
        with graphs.reading.db() as s, read_facts(s, x.pid, enabled=scoped, actor=x.o):
            view = gap_overview(graphs, x.o, x.pid, rid, None, graph_keys={"example"},
                                session=s, expand_evidence=False)
            return next(g for m in view.modules for g in m.gaps if g.key == key)

    control = snapshot(False)
    assert control.status == "已核实" and control.verification_evidence
    assert snapshot(True) == control
    assert len(x.calls) == 1


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
@pytest.mark.parametrize("change", ["other_section", "new_condition", "removed", "distant_paragraph", "ambiguous"])
def test_reassess_against_current_revision_without_background_write(x, change):
    initial = ANSWER + "\n\n处理结束。\n\n另一个流程。"
    ref, pkg = x.add_doc(initial)
    rid = x.snapshot("original")
    x.change(rid, x.public)
    # Only the cited passage and its neighbors are stable, not the whole chapter.
    gap, _ = x.submit(rid, dict(ref, claim=ANSWER))
    assert gap["status"] == "已核实"
    version = x.snapshot("before document change")
    updated = {
        "other_section": initial + "\n\n## 另一个章节\n\n无关内容",
        "new_condition": "限已支付订单。\n\n" + initial,
        "ambiguous": initial + "\n\n" + ANSWER,
        "removed": "规则已撤销。",
        "distant_paragraph": initial + "\n\n独立流程增加编号。",
    }[change]
    job = import_document(x.auto, "# 渠道处理\n\n" + updated + "\n", package_id=pkg["package_id"])
    x.s.cancel_job(x.o, job, pid=x.pid)
    x.calls.clear()
    # A change elsewhere in the document can create a new immutable
    # revision even though this entire business chapter is identical.
    prior = x.read()
    assert prior["status"] == ("已核实" if change == "other_section" else "待验证")
    if change == "other_section":
        assert prior["verification_evidence"][0]["document_revision_id"] != ref["document_revision_id"]
    response = x.review(gap_ids=[gap["gap_id"]])
    if change in {"new_condition", "removed", "ambiguous"}:
        assert response.status_code == 412 and not x.calls
        assert x.read()["status"] == "待验证"
    else:
        assert response.status_code == 200 and len(x.calls) == 1
        assert "无关内容" not in str(x.calls)
        if change == "distant_paragraph":
            assert "独立流程增加编号" in str(x.calls)
        current = x.read()
        assert current["status"] == "已核实" and current["gap_id"] == gap["gap_id"]
        assert current["verification_evidence"][0]["document_revision_id"] != ref["document_revision_id"]
        saved = x.snapshot("after independent review")
        assert overview(x, saved)["gaps"][0]["status"] == "已核实"
        # An authored save physically rebases graph evidence to the snapshot.
        # The previous independent judgment already used this exact revision.
        x.change(saved, lambda graph: graph.update(title="仅改图名"))
        assert x.read()["status"] == "已核实"
        data(x.review(gap_ids=[gap["gap_id"]]))
        assert len(x.calls) == 2
    historical = overview(x, version)["gaps"][0]
    assert historical["status"] == "已核实"
    assert historical["verification_evidence"][0]["document_revision_id"] == ref["document_revision_id"]


def test_request_does_not_truncate_context_or_ignore_budget():
    config = {"protocol": "responses", "model_id": "offline", "max_output_tokens": 500, "max_input_tokens": 1500}
    long_text = "核对上下文" * 2000
    item = {"key": "k", "excerpts": [long_text, "最后一条限制"]}
    with pytest.raises(DomainError) as error:
        _batches(config, [item], structured=True)
    assert error.value.code == "VKS_LIMIT_EXCEEDED"
    _, body = _batches(dict(config, max_input_tokens=50000), [item], structured=True)[0]
    assert long_text in body["input"][1]["content"] and "最后一条限制" in body["input"][1]["content"]


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_association_budget_respects_project_settings_and_omission(x):
    from sqlalchemy import select
    from vks_api.ai_gateway import ModelPolicy
    from vks_api.business_graph_gap_ai import gap_model_config

    with x.s.db() as db:
        policy = db.scalar(select(ModelPolicy).where(ModelPolicy.project_id == x.pid))
        for limit, expected in ((None, 4000), (3000, 3000), (25000, 25000)):
            policy.settings = dict(policy.settings, max_input_tokens=4000, association_max_input_tokens=limit)
            db.flush()
            assert gap_model_config(x.s, x.o, x.pid, session=db)["max_input_tokens"] == expected


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
@pytest.mark.parametrize("flag", ["allow_platform_llm", "allow_external"])
def test_explicit_policy_denial_does_not_undo_the_evidence_write(x, flag):
    from vks_api.models import Artifact, Revision

    ref, _ = x.add_doc()
    rid = x.snapshot("original")
    x.change(rid, x.public)
    with x.s.db() as db:
        original = db.get(Revision, ref["document_revision_id"])
        artifact = db.get(Artifact, original.artifact_id)
        artifact.metadata_json = dict(artifact.metadata_json, **{flag: False})
    gap, _ = x.submit(rid, ref)
    assert not x.calls and "禁止发送" in gap["review_notice"]
    assert ref["key"] in {row["key"] for row in x.read()["evidence"]}
    response = x.review(gap_ids=[gap["gap_id"]])
    assert response.status_code == 403 and not x.calls and "禁止发送" in response.text


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_background_enrichment_requires_preview_to_change_a_reviewed_scope(x):
    from vks_api.models import Job

    from tests.interactive.test_business_graph_authoring import authoring
    from tests.versioning.test_gap_incremental import direct

    _, _, gap, _, _ = direct(x)
    assert gap["status"] == "已核实"
    old = x.snapshot("reviewed")
    rule = "审批退款时必须核对公共档案中的纸质回执。"
    jid = import_document(x.auto, "# 通用规范\n\n" + rule + "\n", filename="additional.md")
    x.s.process_job(jid)
    with x.s.db() as session:
        assert session.get(Job, jid).state == "succeeded"
    new = x.snapshot("after scan")
    for version in (old, new):
        assert overview(x, version)["gaps"][0]["status"] == "已核实"
        graph = authoring(x.p, x.h, version)["graph"]
        step = next(s for s in graph["steps"] if s["key"] == gap["target_key"])
        assert rule not in str(step)
    assert len(x.calls) == 1 and x.read()["status"] == "已核实"


@pytest.mark.parametrize("field", ["heading_path", "applicability", "unknown_scope", "name", "content", "entity_id"])
def test_chapter_equivalence_keeps_business_scope_and_ignores_only_envelope(field):
    from types import SimpleNamespace

    from vks_api.graph_review_sources import same_chapter

    doc = SimpleNamespace(entity_id="d", name="规则", project_id="p")
    meta = {"heading_path": ["一般交易", "失败处理"], "ordinal": 1}
    chapter = SimpleNamespace(id="1", entity_id="c", project_id="p", name="失败处理", content=ANSWER, metadata_json=meta)
    latest = SimpleNamespace(**(vars(chapter) | {
        "id": "2", "metadata_json": dict(meta, material_package_id="pkg", ordinal=7, identity_origin="explicit"),
    }))
    assert same_chapter(doc, doc, chapter, latest)
    if field in {"name", "content", "entity_id"}:
        setattr(latest, field, "其他内容")
    else:
        latest.metadata_json[field] = "其他范围"
    assert not same_chapter(doc, doc, chapter, latest)


@pytest.mark.parametrize("change", ["none", "missing", "other_owner", "body", "metadata", "duplicate", "identity"])
def test_block_equivalence_requires_complete_unique_authorized_subtree(change):
    from types import SimpleNamespace

    from vks_api.graph_review_sources import same_question_block

    doc = SimpleNamespace(project_id="p", entity_id="d", name="rules")
    rows = {
        k: SimpleNamespace(project_id="p", entity_id=k[0], id=k, name=k[0], content="same", metadata_json={})
        for k in ("a1", "a2", "b1", "b2")
    }
    session = SimpleNamespace(get=lambda _, key: rows.get(key))
    left = {"question": ({"a1", "b1"}, "whole block")}
    right = {"question": ({"a2", "b2"}, "whole block")}
    if change == "missing":
        right.clear()
    elif change == "other_owner":
        right["other"] = right.pop("question")
    elif change == "duplicate":
        right["other"] = right["question"]
    elif change == "body":
        right["question"] = ({"a2", "b2"}, "different rule")
    elif change == "metadata":
        rows["b2"].metadata_json["applicability"] = "restricted"
    elif change == "identity":
        rows["b2"].entity_id = "new"
    assert same_question_block(session, doc, doc, rows["a1"], rows["a2"], left, right) == (change == "none")


@pytest.mark.parametrize("change", ["envelope", "hidden", "header", "child", "digest", "claim", "not_selected"])
def test_write_equivalence_for_indirect_graph_material(monkeypatch, change):
    from types import SimpleNamespace as Row
    from uuid import uuid4

    from vks_api import graph_review_sources as sources
    from vks_api.graph_material import GRAPH_MATERIAL

    rows, parts, choices = {}, {}, {}

    def revision(identity, **fields):
        row = Row(id=str(uuid4()), project_id="p", entity_id=identity, name=identity,
                  locator={}, metadata_json={}, **fields)
        rows[row.id] = row
        choices[identity] = row.id
        return row

    def source():
        doc = revision("rules")
        doc.metadata_json["material_purpose"] = GRAPH_MATERIAL
        main = revision("answer", content="操作规则", content_sha256="digest")
        child = revision("detail", content="适用对象和排除条件")
        parts[doc.id] = {"question": ({main.id, child.id}, ("header", "full block"))}
        ref = Row(key="background", claim=main.content, content_sha256=main.content_sha256,
                  document_revision_id=doc.id, section_revision_id=main.id)
        return ref, child

    old, _ = source()
    new, sibling = source()
    if change == "hidden":
        parts[old.document_revision_id].clear()
    if change == "header":
        ids, _ = parts[new.document_revision_id]["question"]
        parts[new.document_revision_id]["question"] = ids, ("new header", "full block")
    if change == "child":
        sibling.content += "（仅限已支付）"
    if change == "digest":
        new.content_sha256 = "wrong"
    if change == "claim":
        new.claim += "（不支持）"
    if change == "not_selected":
        choices["rules"] = old.document_revision_id

    session = Row(get=lambda model, rid: rows.get(rid))
    graphs = Row(links=Row(_visible_rows=lambda *args, **kwargs: []), _project_evidence=lambda s, rows, refs: refs)
    monkeypatch.setattr(sources, "question_blocks", lambda *args: parts.get)
    equivalent = sources.write_equivalence(graphs, session, object(), "p", choices)
    assert sources.same_review_input(session, "gap", old.key, old, new, {}, equivalent=equivalent) == (change == "envelope")
