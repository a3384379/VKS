"""Document workers and snapshot/append requests share the same project write fence."""

import pytest
from sqlalchemy import select
from vks_api import ai_gateway
from vks_api.graph_editions import activate, folder, read, refresh, stage
from vks_api.graph_evolution_runs import ScanWorker
from vks_api.models import Idempotency, Job
from vks_api.service import DomainError

from tests.interactive.test_business_graph_authoring import authoring, writer
from tests.versioning import test_gap_incremental as fixture
from tests.versioning.test_graph_auto_evolution import import_document

x, auto, materials, pilot = fixture.x, fixture.auto, fixture.materials, fixture.pilot


def test_stable_snapshot_waits_without_consuming_key(auto):
    p, pid, aid, _, _, versions, _ = auto
    service, owner = p["service"], p["owner"]
    form = {"name": "stable", "analysis_set_id": aid, "expected_documents": []}
    first = versions.save_workspace(owner, pid, form, "completed")
    job = import_document(auto, "# 审批退款\n\n审批退款时必须核对原实收单。\n")
    assert versions.save_workspace(owner, pid, form, "completed") == first
    with pytest.raises(DomainError) as exc:
        versions.save_workspace(owner, pid, form, "wait")
    assert exc.value.status == 409 and exc.value.details["reason"] == "graph_update_pending"
    assert exc.value.details["job_id"] == job
    with service.db() as s:
        assert not s.scalar(select(Idempotency).filter_by(project_id=pid, key="wait"))
    service.process_job(job)
    result = versions.save_workspace(owner, pid, form, "wait")
    assert result == versions.save_workspace(owner, pid, form, "wait")
    assert result["release_id"] != first["release_id"]


def test_stale_worker_does_not_publish(auto, monkeypatch):
    p, _, _, _, *_ = auto
    service = p["service"]
    job = import_document(auto, "# 审批退款\n\n审批退款时必须核对原实收单。\n")
    original = ScanWorker.prepare
    inserted = []

    def advance(worker):
        result = original(worker)
        if not inserted:
            inserted.append(import_document(auto, "# 审批退款\n\n审批退款时必须核对收款人员。\n"))
        return result

    monkeypatch.setattr(ScanWorker, "prepare", advance)
    service.process_job(job)
    with service.db() as s:
        report = s.get(Job, job).result_json["auto_result"]
        assert not report["updates"] and any("资料版本已变化" in r["message"] for r in report["review"])


@fixture.pytestmark
@pytest.mark.parametrize("reassess", [True, False])
def test_local_append_across_unrelated_graph_revision(x, reassess):
    x.change(x.frozen["release_id"], x.public)
    ev, _ = x.add_doc()
    old = x.snapshot("pinned")
    newer = x.snapshot("next")
    x.change(newer, lambda g: next(r for r in g["steps"] if r["key"] == "after").update(action="通知用户复查"))
    assert authoring(x.p, x.h, old)["write_conflict"]
    check, form = x.submit(old, ev, preflight_only=True, reassess=reassess)
    assert check["source_preflight"]["new_keys"] == [ev["key"]]
    form.pop("preflight_only")
    saved = fixture.data(x.w.post(x.path + "evidence", headers=x.h, json=form))
    assert any(r["key"] == ev["key"] for r in saved["evidence"])
    replay = fixture.data(x.w.post(x.path + "evidence", headers=x.h, json=form))
    assert replay["status"] == saved["status"] == ("已核实" if reassess else "待验证")
    assert len(x.calls) == int(reassess)
    assert authoring(x.p, x.h, old)["write_conflict"]


@fixture.pytestmark
def test_local_append_rejects_changed_target(x):
    x.change(x.frozen["release_id"], x.public)
    ev, _ = x.add_doc()
    old = x.snapshot("pinned")
    _, form = x.submit(old, ev, preflight_only=True)
    newer = x.snapshot("next")
    x.change(newer, lambda g: next(r for r in g["steps"] if r["key"] == "secret_step").update(action="禁止退款"))
    for preview in (True, False):
        res = x.w.post(x.path + "evidence", headers=x.h, json=dict(form, preflight_only=preview))
        assert res.status_code == 412 and not x.calls


def test_automatic_refresh_never_calls_model(auto, monkeypatch):
    from vks_api.business_graphs import BusinessGraphService

    p, pid, aid, *_ = auto
    graphs = BusinessGraphService(p["service"])
    actor = p["owner"]
    scene = graphs.scenario(actor, pid, None, "example", "normal", aid=aid)
    path = folder(p["service"], pid, "example", "normal")
    previous = stage(path, scene, {step.key: [] for step in scene.steps}, {})
    activate(path, scene, previous["version"])
    scene.steps[0].action = "风险范围变化"
    monkeypatch.setattr(graphs, "scenario", lambda *args, **kw: scene)
    monkeypatch.setattr(ai_gateway, "request_model", lambda *a: pytest.fail("unexpected model request"))
    assert refresh(graphs, actor, pid, aid, "example", allow_generation=False)
    assert read(path / "active.json") == previous


@fixture.pytestmark
def test_edition_usage_resumes_verified_response_and_blocks_unknown(x, monkeypatch):
    from vks_api.association_inference import response_for
    from vks_api.graph_digest import VERIFY, Verdict, gap_model_config, model
    from vks_api.graph_edition_usage import edition_scope

    config = gap_model_config(x.s, x.o, x.pid)
    sent = []

    def gateway(config, body):
        sent.append(True)
        if len(sent) == 2:
            raise TimeoutError
        return response_for({"keep": [0]}, config["protocol"], (12, 3), ())

    def request(label):
        return model(x.s, x.o, x.pid, config, {"scene": label}, schema_type=Verdict, prompt=VERIFY)

    monkeypatch.setattr(ai_gateway, "request_model", gateway)
    token = edition_scope.set((x.aid, "example", "normal"))
    try:
        assert request("a").keep == request("a").keep == [0]
        with pytest.raises(TimeoutError):
            request("b")
        with pytest.raises(DomainError) as exc:
            request("b")
        assert exc.value.details["safe_to_retry"] is False
        with x.s.db() as s:
            rows = s.scalars(select(Idempotency).filter_by(project_id=x.pid, operation="graph.edition.call")).all()
            assert len(rows) == len(sent) == 2
            assert {row.response_json["state"] for row in rows} == {"failed", "succeeded"}
            assert all(s.get(ai_gateway.ModelUsage, row.response_json["usage_id"]).state == row.response_json["state"]
                       for row in rows)
    finally:
        edition_scope.reset(token)


@fixture.pytestmark
def test_rebind_requires_identical_authorized_chapter_and_unique_quote(x):
    from vks_api.business_graph_contracts import GraphEvidence
    from vks_api.business_graphs import BusinessGraphService
    from vks_api.graph_editions import _reusable

    graphs = BusinessGraphService(x.s)
    scene = graphs.scenario(x.o, x.pid, None, "example", "normal", aid=x.aid)
    step = scene.steps[0]
    step.evidence_keys = ["receipt"]
    scene.steps = [step]

    def source(suffix, **kw):
        from vks_api.models import Entity, Revision, Selection

        job, pkg = import_document(x.auto, "# 渠道处理\n\n" + fixture.ANSWER + suffix + "\n", with_package=True, **kw)
        x.s.cancel_job(x.o, job, pid=x.pid)
        with x.s.db() as s:
            ids = dict(s.execute(
                select(Entity.type, Revision.id).join(Selection, Selection.entity_id == Entity.id)
                .join(Revision, Revision.id == Selection.entity_revision_id)
                .where(Selection.analysis_set_id == x.aid, Revision.content.contains(fixture.ANSWER))
            ).all())
        scene.evidence = [GraphEvidence(
            key="receipt", claim=fixture.ANSWER, label="渠道处理", document_label="处理说明",
            document_revision_id=ids["document"], section_revision_id=ids["section"],
        )]
        return pkg["package_id"]

    package = source("")
    old = scene.evidence[0].document_revision_id
    fact = {"key": "receipt", "quote": fixture.ANSWER, "kind": "规则", "fact": fixture.ANSWER}
    path = folder(x.s, x.pid, "example", "normal")
    edition = stage(path, scene, {step.key: [fact]}, {})
    package = source("\n\n# 另一章节\n\n无关说明。", package_id=package)
    assert scene.evidence[0].document_revision_id != old

    def reuse():
        return _reusable(graphs, x.o, x.pid, x.aid, scene, edition)

    assert reuse() == edition["items"]
    fact["quote"] = "未曾出现的引文"
    assert not reuse()
    fact["quote"] = fixture.ANSWER
    source("禁止回查，直接撤销。", package_id=package)
    assert not reuse()


@fixture.pytestmark
def test_edition_preflight_failure_allows_new_send_but_missing_receipt_does_not(x, monkeypatch):
    from vks_api.association_inference import response_for
    from vks_api.graph_digest import VERIFY, Verdict, gap_model_config, model
    from vks_api.graph_edition_usage import edition_scope

    config = gap_model_config(x.s, x.o, x.pid)
    sent = []

    def gateway(config, body):
        sent.append(True)
        if len(sent) == 1:
            raise ai_gateway.ModelNotSent("VKS_DEPENDENCY_UNAVAILABLE", "测试未发送", 503)
        return response_for({"keep": [0]}, config["protocol"], (12, 3), ())

    monkeypatch.setattr(ai_gateway, "request_model", gateway)
    token = edition_scope.set((x.aid, "example", "normal"))
    try:
        def execute():
            return model(x.s, x.o, x.pid, config, {"scene": "a"}, schema_type=Verdict, prompt=VERIFY)

        with pytest.raises(ai_gateway.ModelNotSent):
            execute()
        assert execute().keep == [0]
        response, = (x.s.data_dir / "graph-readings" / "responses").glob("*.json")
        response.write_bytes(b"{")
        for _ in range(2):
            with pytest.raises(DomainError) as exc:
                execute()
            assert exc.value.details["safe_to_retry"] is False and len(sent) == 2
            response.unlink(missing_ok=True)
    finally:
        edition_scope.reset(token)


def test_public_snapshot_always_waits_and_hides_other_authors_job(auto):
    p, pid, aid, _, csrf, versions, _ = auto
    owner, web = p["owner"], p["web"]
    job = import_document(auto, "# 审批退款\n\n退款时检查审批人。\n")
    url = f"/api/v5/projects/{pid}/versions/workspace"
    payload = {"analysis_set_id": aid, "name": "未指定文档"}
    headers = {**writer(p), "Idempotency-Key": "external-save"}
    response = web.post(url, headers=headers, json=payload)
    assert response.status_code == 409 and "graph_update_pending" in response.text and job not in response.text
    own = web.post(url, headers={"X-CSRF-Token": csrf, "Idempotency-Key": "own-save"}, json=payload)
    assert own.status_code == 409 and job in own.text
    with pytest.raises(DomainError) as exc:
        versions.save_named(owner, pid, {"name": "版本目录"}, None, "named")
    assert exc.value.details["reason"] == "graph_update_pending"
    assert versions.save_workspace(owner, pid, payload, "source", intermediate=True)["release_id"]
    p["service"].cancel_job(owner, job, pid=pid)
    assert web.post(url, headers=headers, json=payload).is_success


@fixture.pytestmark
def test_invalid_wire_reply_cannot_trigger_paid_correction_or_rate_based_retry(x, monkeypatch):
    from types import SimpleNamespace

    from vks_api import graph_digest
    from vks_api.graph_edition_usage import edition_scope

    config = graph_digest.gap_model_config(x.s, x.o, x.pid)
    sent = []

    def malformed(*args):
        sent.append(True)
        raise ValueError("invalid response")

    monkeypatch.setattr(ai_gateway, "request_model", malformed)
    monkeypatch.setattr(graph_digest, "gap_model_config", lambda *args: dict(config))
    step = SimpleNamespace(label="审批", key="a", evidence_keys=["source"])
    scene = SimpleNamespace(label="退款", steps=[step])
    material = {"source": fixture.ANSWER}
    token = edition_scope.set((x.aid, "example", "normal"))
    try:
        usage_ids = set()
        for rate in (100, 500):
            config["input_rate_micro_per_million"] = rate
            with pytest.raises(DomainError) as error:
                graph_digest.generate(x.s, x.o, x.pid, scene, [step], config, (material, material, set()))
            assert error.value.details["safe_to_retry"] is False
            usage_ids.add(error.value.details["usage_id"])
        assert len(sent) == len(usage_ids) == 1
    finally:
        edition_scope.reset(token)
