import json
from types import SimpleNamespace as Obj

import pytest
from sqlalchemy import select
from vks_api import ai_gateway
from vks_api.association_inference import response_for
from vks_api.models import Artifact, Entity, Job, Revision

from tests.interactive import test_business_graph_supplements_inline as inline
from tests.interactive.test_business_graph_authoring import authoring, save, writer
from tests.interactive.test_business_graph_gap_ai import configure
from tests.versioning import test_graph_auto_evolution as fixtures
from tests.versioning.test_graph_auto_evolution import data, import_document

auto, materials, pilot = fixtures.auto, fixtures.materials, fixtures.pilot
pytestmark = pytest.mark.parametrize("auto", ["gap"], indirect=True)
ANSWER = "超时后通过渠道流水号回查原单的交易结果。"


@pytest.fixture
def x(auto, monkeypatch):
    p, pid, aid, _, _, versions, frozen = auto
    h = writer(p)
    s, w, o = p["service"], p["web"], p["owner"]
    configure(s, pid)
    path = p["prefix"] + "/gaps/"
    scope = {"analysis_set_id": aid, "graph_key": "example"}

    def read():
        view = data(w.get(path + "overview", params={"analysis_set_id": aid}, headers=h))
        return next(m for m in view["modules"] if m["graph_key"] == "example")["gaps"][0]

    def snapshot(key):
        return versions.save_workspace(o, pid, {"name": key, "analysis_set_id": aid}, key)["release_id"]

    def change(rid, modify):
        ctx = authoring(p, h, rid)
        graph = ctx["graph"]
        modify(graph)
        return data(save(p, h, ctx, graph))

    def review(**params):
        return w.post(path + "reassess", headers=h, json={**scope, **params})

    def public(graph):
        next(r for r in graph["steps"] if r["key"] == "secret_step")["evidence_keys"] = ["public"]

    def add_doc(text=ANSWER, **options):
        job, package = import_document(auto, "# 渠道处理\n\n" + text + "\n", with_package=True, **options)
        s.cancel_job(o, job, pid=pid)
        with s.db() as db:

            def rev(kind):
                return db.scalar(
                    select(Revision)
                    .join(Entity, Entity.id == Revision.entity_id)
                    .where(Entity.type == kind, Revision.project_id == pid, Revision.content.contains(text))
                )

            doc, section = rev("document"), rev("section")
            return {
                "key": "receipt",
                "document_revision_id": doc.id,
                "section_revision_id": section.id,
                "content_sha256": section.content_sha256,
                "claim": text,
            }, package

    def submit(rid, ev, **params):
        gap = read()
        ctx = authoring(p, h, rid)
        form = {
            **scope,
            "release_id": rid,
            "base_graph_version": ctx["graph_version"],
            "gap_id": gap["gap_id"],
            "gap_key": gap["key"],
            "evidence": [ev],
            **params,
        }
        return data(w.post(path + "evidence", headers=h, json=form)), form

    calls = []

    def model(config, body):
        batch = json.loads(body["input"][1]["content"])["gaps"]
        calls.append(batch)
        results = []
        for item in batch:
            ok = any(ANSWER in t for t in item["excerpts"])
            results.append(
                {
                    "key": item["key"],
                    "answerability": "answerable" if ok else "insufficient",
                    "reason": "有回查规则" if ok else "缺失回查规则",
                    "quotes": [ANSWER] if ok else [],
                }
            )
        return response_for({"decisions": results}, config["protocol"], (45, 60), ())

    monkeypatch.setattr(ai_gateway, "request_model", model)
    return Obj(**locals())


@pytest.mark.parametrize(
    "suffix", ["。已补充需求说明。", "。已补充新规则：禁止回查原单，直接撤销。", "。已补充源码依据。"]
)
def test_progress(x, suffix):
    x.s.process_job(import_document(x.auto, "# 渠道回查\n\n4. 审批退款超时时进入渠道回查原单。\n"))
    rid = x.snapshot("verified")
    before = x.read()

    def edit(g):
        g["gaps"][0]["missing_evidence"] += suffix

    x.change(rid, edit)

    assert before["status"] == "已核实"
    assert before["gap_id"] == x.read()["gap_id"]
    assert (before["key"] != x.read()["key"]) == ("禁止" in suffix)
    if "禁止" in suffix:
        assert x.read()["status"] != "已核实", "实质规则变化仍沿用旧结论"
    else:
        assert x.read()["status"] == "已核实", "普通进度文字重开缺口"


def test_reason(x):
    rid = x.frozen["release_id"]
    x.change(rid, x.public)
    data(x.review())
    before = x.read()
    x.change(rid, lambda g: g.update(title="标题变更"))

    assert before.get("review_detail") == "缺失回查规则"
    assert (x.read().get("review_detail"), x.read()["status"]) == (before["review_detail"], before["status"])


def test_supplement(x):
    rid = x.frozen["release_id"]

    x.change(rid, x.public)
    view = data(x.w.get(x.path + "overview", headers=x.h, params={"analysis_set_id": x.aid}))
    graph = next(m for m in view["modules"] if m["graph_key"] == "example")
    content = inline.supplement(
        {**graph, "release_id": graph["source_release_id"], "release_no": graph["source_release_no"]},
        x.read()["key"],
        "待补资料",
    ).replace("人工记录，保留待验证。", ANSWER)
    body = inline.body(x.p, {"example.md": content}, version=inline.workspace(x.p)[-1])
    receipt = data(inline.submit(x.p, body, inline.inline_token(x.p)))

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
    for job in ids:
        x.s.process_job(job)
        with x.s.db() as db:
            assert db.get(Job, job).state == "succeeded"
    data(x.review())

    assert x.read()["status"] == "已核实"
    assert x.read()["verification_evidence"][0]["claim"] == ANSWER
    saved = x.snapshot("supplement-verified")
    hist = data(x.w.get(x.path + "overview", params={"release_id": saved}, headers=x.h))
    assert hist["gap_count"] == 0
    token = x.s.create_token(x.o, x.pid, {"name": "reader", "scopes": ["knowledge:read", "source:read"]})
    reader = {"Authorization": f"Bearer {token['token']}"}
    assert ANSWER in x.w.get(x.path + "overview", params={"release_id": saved}, headers=reader).text
    citation = x.read()["verification_evidence"][0]
    with x.s.db() as db:
        section = db.get(Revision, citation["section_revision_id"])
        artifact = db.get(Artifact, section.artifact_id)
        artifact.metadata_json = {**artifact.metadata_json, "requires_trace_read": True}
    restricted = x.w.get(x.path + "overview", params={"release_id": saved}, headers=reader)
    assert data(restricted)["gap_count"] == 1
    assert ANSWER not in restricted.text and "有回查规则" not in restricted.text
    assert "service_model" not in restricted.text
    assert receipt["linked_gaps"] == 1 and ids
    assert any(ANSWER in text for batch in x.calls for item in batch for text in item["excerpts"]), (
        "已关联答案未进入模型请求"
    )


def test_duplicate_submit(x):
    ev, _ = x.add_doc()
    rid = x.snapshot("fresh")
    x.change(rid, x.public)
    first, form = x.submit(rid, ev)
    repeat = x.w.post(x.path + "evidence", json=form, headers=x.h)
    assert repeat.status_code == 200 and first["status"] == "已核实"
    assert len(x.calls) == 1, "原样重发重复调用模型"


def test_stale(x):
    ev, pkg = x.add_doc()
    rid = x.snapshot("fresh")
    x.change(rid, x.public)
    first, _form = x.submit(rid, ev)
    saved = x.snapshot("before-revision")
    job = import_document(x.auto, "# 渠道处理\n\n超时后不允许回查原单，应停止处理。\n", package_id=pkg["package_id"])
    x.s.process_job(job)

    after = x.review()

    assert first["status"] == "已核实"
    assert after.status_code == 412
    from vks_api.business_graphs import BusinessGraphService
    from vks_api.business_graph_gap_ai import gap_model_config
    from vks_api.graph_gap_review import GapReview, source_blockers

    gap_id = x.read()["gap_id"]
    with x.s.db() as db:
        settings = gap_model_config(x.s, x.o, x.pid, session=db, background=True)
        form = GapReview(**x.scope, gap_ids=[gap_id])
        assert source_blockers(BusinessGraphService(x.s), db, x.o, x.pid, form, settings) == {gap_id}
    hist = data(x.w.get(x.path + "overview", params={"release_id": saved}, headers=x.h))
    assert hist["gap_count"] == 0
    assert x.read()["status"] != "已核实", "原文失效，当前工作区仍关闭"


def test_confidential(x):
    ev, _pkg = x.add_doc()
    rid = x.snapshot("fresh")
    result, _form = x.submit(rid, ev)

    assert not x.calls and result.get("review_notice")


def test_reused_proof(x):
    ev, _pkg = x.add_doc()
    rid = x.snapshot("fresh")
    x.change(rid, x.public)
    first, _form = x.submit(rid, ev)

    x.change(rid, lambda g: g.update(title="改名"))

    assert first["status"] == x.read()["status"] == "已核实"


def test_add_evidence_and_failed(x):
    quote = "审批退款超时时进入渠道回查原单。"
    x.s.process_job(import_document(x.auto, "# 渠道回查\n\n4. " + quote + "\n"))
    ev, _pkg = x.add_doc("审批退款超时时禁止进入渠道回查原单。")
    rid = x.snapshot("new")

    result, _form = x.submit(rid, ev)

    assert not x.calls and result["status"] != "已核实", "新依据与原结论矛盾且无法核实时仍关闭"


def test_mixed_permissions(x, monkeypatch):
    from vks_api import ai_gateway

    with x.s.db() as s:
        sec = s.get(Revision, x.p["raw"]["evidence"][1]["section_revision_id"])
        art = s.get(Artifact, sec.artifact_id)
        art.sensitivity = "internal"
        art.metadata_json = {**art.metadata_json, "requires_source_read": True}
        policy = s.scalar(select(ai_gateway.ModelPolicy).where(ai_gateway.ModelPolicy.project_id == x.pid))
        policy.settings = {**policy.settings, "allow_source": True}
    rid = x.frozen["release_id"]

    def two(graph):
        graph["gaps"] = [
            {
                "target_key": "start",
                "question": "Public question",
                "missing_evidence": "public rule",
                "evidence_keys": ["public"],
            },
            {
                "target_key": "secret_step",
                "question": "Private question",
                "missing_evidence": "private rule",
                "evidence_keys": ["private"],
            },
        ]

    x.change(rid, two)
    low = writer(x.p, can_read_sources=False)

    def restricted_view():
        return data(x.w.get(x.path + "overview", params={"analysis_set_id": x.aid}, headers=low))

    def mixed(config, body):
        batch = json.loads(body["input"][1]["content"])["gaps"]

        reason = (
            "".join(t for item in batch for t in item["excerpts"] if "restricted detail" in t) or "no private material"
        )
        results = [{"key": i["key"], "answerability": "insufficient", "reason": reason, "quotes": []} for i in batch]
        return response_for({"decisions": results}, config["protocol"], (45, 60), ())

    monkeypatch.setattr(ai_gateway, "request_model", mixed)
    data(x.review())

    saved = x.snapshot("restricted-saved")
    hist = x.w.get(x.path + "overview", params={"release_id": saved}, headers=x.p["limited"])

    assert hist.status_code == 200
    assert ("restricted detail" in str(restricted_view()), "restricted detail" in hist.text) == (False, False)


def test_flag_closed_for_graph_level(x):
    ev, _pkg = x.add_doc()
    rid = x.snapshot("graphlevel")

    def target(g):
        g["gaps"][0]["target_key"] = "example"

    x.change(rid, target)
    r, _form = x.submit(rid, ev)

    x.change(rid, lambda g: g.update(title="标题"))

    assert r["status"] == x.read()["status"] == "已核实"


def test_conflicting(x, monkeypatch):
    ev, _pkg = x.add_doc()
    rid = x.snapshot("confirmed")
    x.change(rid, x.public)
    first, _ = x.submit(rid, ev)
    assert first["status"] == "已核实"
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
    rid2 = x.snapshot("recheck")

    retries = []

    def error(config, body):
        retries.append(body)
        return response_for({"decisions": []}, config["protocol"], (45, 60), ())

    monkeypatch.setattr(ai_gateway, "request_model", error)
    r, form = x.submit(rid2, ev2)
    replay = data(x.w.post(x.path + "evidence", json=form, headers=x.h))
    assert replay["status"] == "待验证" and replay.get("review_notice") and len(retries) == 1
    skipped = data(x.review())["operation_status"]
    assert skipped["gap_blockers"] == {r["gap_id"]: "already_evaluated"} and len(retries) == 1
    retry = x.review(gap_ids=[r["gap_id"]])
    assert retry.status_code == 422 and len(retries) == 2
    assert r.get("review_notice") and x.read()["status"] == "待验证"
    assert data(x.w.get(x.path + "overview", params={"analysis_set_id": x.aid}, headers=x.h))["gap_count"] == 1
