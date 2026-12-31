"""Retry only on a distinct, relevant authorized source, never on a contradicted scope."""

import json
import time

import pytest
from sqlalchemy import select
from vks_api import ai_gateway, interactive_ai
from vks_api.association_expansion import expansion, refusal
from vks_api.association_inference import response_for
from vks_api.interactive import InteractiveBinding, InteractiveKnowledgeService
from vks_api.knowledge_maintenance import dispatch_events
from vks_api.knowledge_prototype_review import retry_with_proof
from vks_api.models import Job, Relation, uid
from vks_api.prototype_evidence import chapter
from vks_api.service import sha
from vks_api.vector_rag import VectorRag

from tests.interactive import test_materials
from tests.interactive.test_business_graph_gap_ai import configure
from tests.interactive.test_materials import activate, selected, stage
from tests.interactive.test_prototype_retirement import check, offline_pages, target

materials = test_materials.materials


def test_captions_come_from_the_current_template_not_outer_controls():
    item = {"package_id": "unit", "target": dict(target, selector="body")}
    body = chapter(item, ["确定", "取消", "暂无记录", "开始日期", "发货条件校验"], ["退款审核记录"], [])
    queries = []

    class Index:
        def rank(self, query, *, label):
            queries.append(label)
            return [
                {
                    "name": "发货校验",
                    "document_revision_id": "d",
                    "revision_id": "r",
                    "content": "发货条件校验必须核实收件人。",
                }
            ]

    found = interactive_ai.section_recall(Index(), "shipDesk", None, [{"revision_id": "p", "content": body}])
    assert queries == ["发货条件校验"]
    assert [r["revision_id"] for r in found] == ["r"]


def test_no_new_evidence_from_metadata_links_duplicates_or_template_copies():
    def row(key, text, title="发货条件校验"):
        return {"revision_id": key, "name": title, "content": text}

    old = row("a", "发货条件校验时需要登记单号。")
    weak = [
        row("b", "发货条件校验时需要登记单号。"),
        row("c", "## 发货条件校验\n\n其它入口仅接收已完成资料。"),
        row("d", "[发货条件校验详细条件](./a.md)"),
        row("e", "发货条件校验时需要登记收件地址。", "发货条件校验 · 原型核对 abc"),
        row("f", "```\n发货条件校验时需要登记收件地址。\n```"),
    ]
    new = [row("n" + str(i), f"发货条件校验必须核实第{i}项材料。") for i in range(5)]
    rows = [old, *weak, *new]
    assert expansion(rows, [sha("a")], {"a"}, "发货条件校验", [], authorized=rows) == [old, *new[:2]]
    # A dropped optional source reintroduced under a new ID isn't incremental.
    assert expansion(weak, [sha("a")], set(), "发货条件校验", [], authorized=rows) == []


@pytest.mark.parametrize(
    ("unknowns", "ids", "confidence", "expected"),
    [
        (["错误 SCOPE_MISMATCH"], [], 0.4, "NO_DIRECT_ANSWER"),
        (["缺少入口"], ["chapter"], 0.68, "LOW_CONFIDENCE"),
        (["SOURCE_CONFLICT"], ["chapter"], 0.9, "SOURCE_CONFLICT"),
        ([], ["chapter"], 0.71, None),
    ],
)
def test_refusal_uses_only_explicit_codes(unknowns, ids, confidence, expected):
    assert refusal({"unknowns": unknowns, "section_revision_ids": ids, "confidence": confidence}) == expected
    assert not retry_with_proof({"id": "x", "validity_status": "stale"}, {"x": "SOURCE_CONFLICT"})


@pytest.mark.parametrize(
    ("code", "novel", "count"),
    [
        ("SCOPE_MISMATCH", True, 1),
        ("SOURCE_CONFLICT", True, 1),
        ("MISSING_EVIDENCE", False, 1),
        ("MISSING_EVIDENCE", True, 2),
    ],
)
def test_maintenance_retries_once_only_on_incremental_support(materials, monkeypatch, code, novel, count):
    _, service, actor, manager, projects = materials
    pid, aid = projects[0]
    args = service, actor, manager, pid, aid
    label = "发货条件校验"
    proto = stage(*args, "prototype", offline_pages({"desk.html": '<button id="ship">' + label + "</button>"}))
    detail = "发货条件校验时必须核对收件人，收件人为空不能发货。" if novel else "库存管理时必须核对本月库存。"
    doc = stage(*args, "documents", "# 发货管理\n\n货物需要登记入库时间。\n\n## 业务规则\n\n" + detail)
    activate(*args, [proto, doc])
    links = InteractiveKnowledgeService(service)
    cat = selected(service, actor, pid, aid)
    source, more = links.document(actor, pid, cat["documents"][0]["revision_id"], aid)["sections"]
    form = InteractiveBinding(
        analysis_set_id=aid,
        package_id=proto["artifact_id"],
        target={**target, "label": label, "route": "/desk.html", "frame_path": ["actualPage"]},
        point={"title": label, "summary": "登记入库时间。[1]"},
        section_revision_ids=[source["revision_id"]],
    )
    links.save(
        actor,
        pid,
        form,
        str(cat["selection_version"]),
        uid(),
        generation={
            "origin": "model",
            "model_id": "synthetic",
            "confidence": 0.95,
            "input_revision_ids": form.section_revision_ids,
        },
    )
    configure(service, pid)
    old = links.bindings(actor, pid, aid)[0]
    with service.db() as s:
        s.get(Relation, old["id"]).validity_status = "stale"
    calls = []

    def model(config, payload):
        data = json.loads(payload["input"][1]["content"])
        calls.append([r["revision_id"] for r in data["chapters"]])
        slots = {f"s{r['number']}": "" for r in data["citation_plan"]}
        answer = {
            "title": label,
            "section_revision_ids": [],
            "confidence": 0.35,
            "unknowns": [code],
            "explanation": slots,
        }
        return response_for(answer, "responses", (100, 50), [])

    # The second document is retrieved only on hybrid expansion.
    monkeypatch.setattr(interactive_ai, "section_recall", lambda *args: [])
    monkeypatch.setattr(VectorRag, "hybrid", lambda self, actor, pid, form, chapters, *args, **kwargs: list(chapters))
    monkeypatch.setattr(ai_gateway, "request_model", model)
    result = check(service, actor, pid, aid)
    for _ in range(4):
        time.sleep(1.1)
        dispatch_events(service)
        with service.db() as s:
            jid = s.scalar(select(Job.id).where(Job.project_id == pid, Job.state == "queued"))
        if not jid:
            break
        service.process_job(jid)
    assert len(calls) == count, (result["steps"], calls)
    assert more["revision_id"] not in calls[0]
    if novel and count == 2:
        assert more["revision_id"] in calls[1] and set(calls[0]) <= set(calls[1])
    assert links.bindings(actor, pid, aid)[0]["point_revision_id"] == old["point_revision_id"]
