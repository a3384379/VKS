import json

import pytest

from tests.versioning import test_gap_review_regression as fixtures
from tests.versioning.test_gap_review_regression import (
    ANSWER,
    Entity,
    Revision,
    ai_gateway,
    data,
    import_document,
    inline,
    response_for,
    select,
)

x, auto, materials, pilot, pytestmark = (
    fixtures.x,
    fixtures.auto,
    fixtures.materials,
    fixtures.pilot,
    fixtures.pytestmark,
)


def link(x, answer=ANSWER, name="example.md", key="inline1"):
    view = data(x.w.get(x.path + "overview", headers=x.h, params={"analysis_set_id": x.aid}))
    graph = next(m for m in view["modules"] if m["graph_key"] == "example")
    content = inline.supplement(
        {**graph, "release_id": graph["source_release_id"], "release_no": graph["source_release_no"]},
        x.read()["key"],
        "待补资料",
    ).replace("人工记录，保留待验证。", answer)
    body = inline.body(x.p, {name: content}, key=key, version=inline.workspace(x.p)[-1])
    receipt = data(inline.submit(x.p, body, inline.inline_token(x.p)))
    assert receipt["linked_gaps"] == 1
    return receipt


@pytest.mark.parametrize("kind", ["title", "step", "separate_gap", "before_review"])
def test_supplement_change(x, kind):
    rid = x.frozen["release_id"]
    x.change(rid, x.public)
    link(x)
    if kind != "before_review":
        data(x.review())
        assert x.read()["status"] == "已核实"
    saved = x.snapshot("after-link")

    def edit(g):
        if kind == "step":
            next(r for r in g["steps"] if r["key"] == "after")["label"] = "独立步骤"
        elif kind == "separate_gap":
            g["gaps"].append(
                {
                    "question": "后续步骤如何显示？",
                    "target_key": "after",
                    "missing_evidence": "显示规则",
                    "evidence_keys": ["public"],
                }
            )
        else:
            g["title"] = "改名"

    x.change(saved, edit)
    g = x.read()
    x.calls.clear()
    res = x.review(gap_ids=[g["gap_id"]])

    assert res.status_code == 200 and any(ANSWER in s for s in x.calls[-1][0]["excerpts"])
    assert x.read()["status"] == "已核实"
    if kind != "before_review":
        assert g["status"] == "已核实"


@pytest.mark.parametrize("target", ["entry_module", "example", "secret_step"])
def test_target(x, target):
    ev, _ = x.add_doc()
    rid = x.snapshot("new")

    def edit(g):
        x.public(g)
        g["gaps"][0]["target_key"] = target
        if target == "example":
            g["evidence"].append(ev)
            g["evidence_keys"].append(ev["key"])

    x.change(rid, edit)
    if target == "example":
        data(x.review())

        assert x.read()["status"] == "已核实"
    else:
        r, _ = x.submit(rid, ev)
        x.change(rid, lambda g: g.update(title="新标题"))

        assert r["status"] == x.read()["status"] == "已核实"


def test_opposite(x):
    ev, _ = x.add_doc(ANSWER + "\n超时后禁止通过渠道流水号回查原单的交易结果。")
    rid = x.snapshot("new")
    x.change(rid, x.public)
    r, _ = x.submit(rid, ev)

    assert r["status"] != "已核实"


def test_unrelated_conflict(x):
    ev, _ = x.add_doc(ANSWER + "\n导出允许打印。\n导出禁止打印。")
    rid = x.snapshot("new")
    x.change(rid, x.public)
    r, _ = x.submit(rid, ev)

    assert r["status"] == "已核实"


def test_noop(x):
    ev, _ = x.add_doc()
    rid = x.snapshot("new")
    x.change(rid, x.public)
    _r, _ = x.submit(rid, ev)
    _r2, _ = x.submit(rid, ev)

    assert len(x.calls) == 1


def test_already_closed_new_link(x):
    rid = x.frozen["release_id"]
    x.change(rid, x.public)
    link(x)
    data(x.review())
    assert x.read()["status"] == "已核实"
    link(x, "超时后禁止通过渠道流水号回查原单的交易结果。", "new.md", "inline2")
    x.calls.clear()
    x.read()
    x.review()

    assert x.calls and x.read()["status"] != "已核实"


def test_snapshot_after_stale(x):
    ev, pkg = x.add_doc()
    rid = x.snapshot("fresh")
    x.change(rid, x.public)
    x.submit(rid, ev)
    job = import_document(x.auto, "# 渠道处理\n\n超时后不允许回查原单，应停止处理。\n", package_id=pkg["package_id"])
    x.s.process_job(job)
    before = x.read()
    saved = x.snapshot("after-stale")
    hist = data(x.w.get(x.path + "overview", params={"release_id": saved}, headers=x.h))
    g = next(m for m in hist["modules"] if m["graph_key"] == "example")["gaps"][0]

    assert before["status"] == g["status"] and not g.get("verification_evidence")


def test_direct_then_contradiction(x):
    ev, _ = x.add_doc()
    rid = x.snapshot("fresh-direct")
    x.change(rid, x.public)
    r, _ = x.submit(rid, ev)
    assert r["status"] == "已核实"
    link(x, "超时后禁止通过渠道流水号回查原单的交易结果。")
    from vks_api.models import Job

    with x.s.db() as db:
        ids = list(
            db.scalars(
                select(Job.id).where(
                    Job.project_id == x.pid,
                    Job.kind == "graph_evolution_scan",
                    Job.input_json["auto_graph"]["source"].as_string() == "supplement",
                )
            )
        )
    assert ids
    for job in ids:
        x.s.process_job(job)
        with x.s.db() as db:
            assert db.get(Job, job).state == "succeeded"
    x.calls.clear()
    before = x.read()
    res = x.review()

    count = len(x.calls)
    result = x.review(gap_ids=[before["gap_id"]])

    assert count == 1 and result.status_code == res.status_code == 200
    assert before["status"] == x.read()["status"] == "待验证"


def test_hidden_supplement_overwrite(x):
    from vks_api.models import Artifact

    rid = x.frozen["release_id"]
    x.change(rid, x.public)
    link(x)
    data(x.review())
    assert x.read()["status"] == "已核实"
    citation = x.read()["verification_evidence"][0]
    with x.s.db() as db:
        section = db.get(Revision, citation["section_revision_id"])
        art = db.get(Artifact, section.artifact_id)
        art.metadata_json = {**art.metadata_json, "requires_trace_read": True}
    token = x.s.create_token(
        x.o, x.pid, {"name": "editor", "scopes": ["knowledge:edit", "knowledge:read", "source:read"]}
    )
    editor = {"Authorization": f"Bearer {token['token']}"}
    before = x.read()
    x.w.get(x.path + "overview", params={"analysis_set_id": x.aid}, headers=editor)
    res = x.w.post(x.path + "reassess", headers=editor, json=x.scope)

    assert res.status_code == 403 and ANSWER not in res.text
    assert before["status"] == x.read()["status"] == "已核实"


def test_same_snapshot_unrelated(x):
    rid = x.frozen["release_id"]
    x.change(rid, x.public)
    link(x)
    data(x.review())
    first = x.read()
    x.change(rid, lambda g: next(r for r in g["steps"] if r["key"] == "after").update(label="独立步骤改名"))

    assert x.read()["status"] == first["status"] == "已核实"


def test_correct_conflict_output(x, monkeypatch):
    opposite = "超时后禁止通过渠道流水号回查原单的交易结果。"
    ev, _ = x.add_doc(ANSWER + "\n" + opposite)
    rid = x.snapshot("fresh")
    x.change(rid, x.public)

    def respond(config, body):
        item = json.loads(body["input"][1]["content"])["gaps"][0]
        return response_for(
            {
                "decisions": [
                    {
                        "key": item["key"],
                        "answerability": "conflicting",
                        "reason": "存在相互矛盾的渠道规则",
                        "quotes": [ANSWER, opposite],
                    }
                ]
            },
            config["protocol"],
            (45, 60),
            (),
        )

    monkeypatch.setattr(ai_gateway, "request_model", respond)
    g, _ = x.submit(rid, ev)

    assert g.get("review_detail") == "存在相互矛盾的渠道规则"


def test_direct_contradicting_separate(x):
    ev, _ = x.add_doc()
    rid = x.snapshot("one")
    x.change(rid, x.public)
    _g, _ = x.submit(rid, ev)
    quote = "超时后禁止通过渠道流水号回查原单的交易结果。"
    job = import_document(x.auto, "# 渠道新规则\n\n" + quote + "\n", filename="other.md")
    x.s.cancel_job(x.o, job, pid=x.pid)
    with x.s.db() as db:

        def rev(kind):
            return db.scalar(
                select(Revision)
                .join(Entity, Entity.id == Revision.entity_id)
                .where(Entity.type == kind, Revision.project_id == x.pid, Revision.content.contains(quote))
            )

        doc, sec = rev("document"), rev("section")
        ev2 = {
            "key": "update",
            "document_revision_id": doc.id,
            "section_revision_id": sec.id,
            "content_sha256": sec.content_sha256,
            "claim": quote,
        }
    rid2 = x.snapshot("two")
    g2, _ = x.submit(rid2, ev2)

    assert g2["status"] != "已核实"


def test_reused_existing_step(x):
    ev, _ = x.add_doc()
    rid = x.snapshot("step")

    def edit(g):
        x.public(g)
        g["evidence"].append(ev)
        next(row for row in g["steps"] if row["key"] == "after")["evidence_keys"].append(ev["key"])

    x.change(rid, edit)
    _g, _ = x.submit(rid, ev)
    x.change(
        rid,
        lambda g: next(row for row in g["steps"] if row["key"] == "secret_step").update(
            action="禁止渠道回查，改为关闭交易"
        ),
    )

    assert x.read()["status"] != "已核实"


def test_two_gap_batch(x):
    rid = x.frozen["release_id"]

    def edit(g):
        g["gaps"].insert(
            0,
            {
                "question": "退款入口在哪",
                "target_key": "start",
                "missing_evidence": "入口规则",
                "evidence_keys": ["public"],
            },
        )

    x.change(rid, edit)
    first = x.read()
    many = x.review()
    count = len(x.calls)
    single = x.review(gap_ids=[first["gap_id"]])

    gaps = data(many)["modules"][0]["gaps"]
    assert sum(bool(g.get("review_notice")) for g in gaps) == 1
    assert single.status_code == 200 and count == 1 and len(x.calls) == 2


def test_negative_loss(x):
    rid = x.frozen["release_id"]
    x.change(rid, x.public)
    data(x.review())
    first = x.read()
    x.change(rid, lambda g: next(r for r in g["steps"] if r["key"] == "after").update(label="独立步骤改名"))

    assert first["review_detail"] == x.read().get("review_detail")


def test_current_idempotency(x):
    ev, _ = x.add_doc()
    rid = x.snapshot("idempotent")
    x.change(rid, x.public)
    _r, f = x.submit(rid, ev)
    replay = data(x.w.post(x.path + "evidence", json=f, headers=x.h))
    assert len(x.calls) == 1
    again, f2 = x.submit(rid, ev)

    assert len(x.calls) == 1 and again["status"] == replay["status"] == "已核实"
    assert [k for k in f if f[k] != f2[k]] == ["base_graph_version"]


def test_hidden_unrelated_step_does_not_block_public_question(x):
    from tests.interactive.test_business_graph_authoring import writer

    def edit(graph):
        graph["gaps"].append(
            {
                "question": "退款入口在哪",
                "target_key": "start",
                "missing_evidence": "入口规则",
                "evidence_keys": ["public"],
            }
        )

    x.change(x.frozen["release_id"], edit)
    editor = writer(x.p, can_read_sources=False)
    result = data(x.w.post(x.path + "reassess", headers=editor, json=x.scope))
    assert len(x.calls) == 1 and x.calls[0][0]["question"] == "退款入口在哪"
    assert result["gap_count"] == 1 and "restricted detail" not in str(result)
