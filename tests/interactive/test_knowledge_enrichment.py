"""Run the real maintenance queue on isolated material packages with an offline assistant."""

import pytest
from vks_api import ai_gateway, knowledge_enrichment
from vks_api.ai_gateway import ModelNotSent, ModelPolicy, PolicyInput
from vks_api.association_rebind import context_digest
from vks_api.explanation_batches import binding_reference, store_bound_explanation
from vks_api.interactive import InteractiveBinding
from vks_api.interactive_ai import AssistanceInput, InteractiveAssistant
from vks_api.knowledge_autopilot import check_enrichment, control
from vks_api.knowledge_maintenance_contracts import AutopilotCommand
from vks_api.models import Relation, uid
from vks_api.service import DomainError

from tests.documents.test_maintenance_schedule import _drain
from tests.interactive import test_materials

materials = test_materials.materials
RULE = "退货申请提交之前必须填写商品编号。"
NOTICE = "退货申请审核结束后，系统自动发送处理通知。"
DOC = "# 业务指南\n\n## 退货申请\n\n" + RULE + "\n\n## 通知处理\n\n" + NOTICE


@pytest.fixture
def workspace(materials, monkeypatch, request):
    _, service, actor, manager, projects = materials
    pid, aid = projects[0]
    engine = InteractiveAssistant(service)
    project = service, actor, manager, pid, aid
    buttons = "".join(f'<button id="b{i}">退货申请</button>' for i in range(16))
    proto = test_materials.stage(*project, "prototype", "<title>退货申请</title>" + buttons)
    doc = test_materials.stage(*project, "documents", getattr(request, "param", DOC))
    test_materials.activate(*project, [proto, doc])
    with service.db() as s:
        s.add(ModelPolicy(project_id=pid, settings=PolicyInput(
            enabled=True, allow_external=True, model_id="synthetic", endpoint="https://api.openai.com/v1"
        ).model_dump()))

    def create(selector="body", *, manual=False, lecture=False):
        options = {"analysis_set_id": aid, "package_id": proto["artifact_id"],
                   "target": {"route": "/", "frame_path": [], "selector": selector, "label": "退货申请"}}
        ordinary = AssistanceInput(**options, refresh=True)
        _, rows, _, key, version, _ = engine.prepare(actor, pid, ordinary)
        rid = next(row["revision_id"] for row in rows if row["name"] == "退货申请")
        form = InteractiveBinding(**options, section_revision_ids=[rid],
                                  point={"title": "退货申请", "summary": "## 退货申请\n\n" + RULE + " [1]"})
        generation = {"origin": "model", "model_id": "synthetic", "confidence": .95, "input_revision_ids": [rid],
                      "request_key": key, "context_digest": context_digest(ordinary)}
        result = engine.links.save(actor, pid, form, str(version), uid(), generation=None if manual else generation)
        item, = engine.links.bindings(actor, pid, aid, binding_id=result["binding_id"])
        if lecture:
            with service.db() as s:
                assert store_bound_explanation(service, s, actor, pid, binding_reference(item), {
                    "explanation": RULE + " [1]", "section_ids": [rid], "confidence": .94, "unknowns": [],
                })
        return item

    def run(*, ordinary=False, **filters):
        version = control(service, actor, pid, aid, compact=True)["version"]
        if ordinary:
            form = AutopilotCommand(operation="check", analysis_set_id=aid, expected_version=version)
            result = control(service, actor, pid, aid, form, uid())
        else:
            result = check_enrichment(service, actor, pid, aid, expected_version=version, key=uid(), **filters)
        assert not result["enabled"]
        return _drain(service, result["recent"][0]["job_id"])

    monkeypatch.setattr(ai_gateway, "request_model", lambda *_: pytest.fail("unexpected request"))
    return engine, actor, pid, aid, create, run, manager, doc


def test_existing_watch_checks_unchanged_once_and_ignores_unrelated_document(workspace, monkeypatch):
    engine, actor, pid, aid, create, run, manager, _doc = workspace
    item = create(lecture=True)
    calls = []

    def preview(self, principal, project, form, *, preview, validate_scope):
        assert preview and form._enrich and form._maintenance and not form.additional_section_revision_ids
        assert not form._verified_entry and not form.instruction
        with self.service.db() as s:
            validate_scope(s)
        calls.append(form.binding_id)
        form._maintenance_usage.append((19, 7))
        return {"enrichment": "unchanged", "can_confirm": False}

    monkeypatch.setattr(InteractiveAssistant, "reassociate", preview)
    states = run(ordinary=True)
    totals = states[-1]["totals"]
    assert calls == [item["id"]] and totals["binding_tokens"] == 26
    assert totals["enrichment_checked"] == totals["enrichment_unchanged"] == 1
    assert not any(state.get("release_id") for state in states)
    assert len(run(binding_ids=[item["id"]])) == 1
    project = engine.service, actor, manager, pid, aid
    unrelated = test_materials.stage(*project, "documents", "# 其他说明\n\n收件记录。", name="其他", filename="other.md")
    test_materials.activate(*project, [unrelated])
    assert len(run(ordinary=True)) == 1 and calls == [item["id"]]
    current, = engine.links.bindings(actor, pid, aid)
    assert current == item
    with engine.service.db() as s:
        assert not knowledge_enrichment.pending(engine, s, actor, pid, aid, [item])


def test_targeted_maintenance_filters_and_bounds_unchanged_batches(workspace, monkeypatch):
    engine, _, _, _, create, run, *_ = workspace
    module = create()
    controls = [create(f"#b{i}") for i in range(11)]
    create("#b11", manual=True)
    locked = create("#b12")
    removed = create("#b13")
    with engine.service.db() as s:
        s.get(Relation, locked["id"]).manual_lock = True
        s.get(Relation, removed["id"]).excluded = True
    calls = []

    def preview(self, principal, project, form, **kwargs):
        calls.append(form.binding_id)
        return {"enrichment": "unchanged", "cached": True}

    monkeypatch.setattr(InteractiveAssistant, "reassociate", preview)
    with pytest.raises(DomainError, match="找不到"):
        run(binding_ids=[removed["id"]])
    run(module_only=True)
    assert calls == [module["id"]]
    calls.clear()
    run(binding_ids=[controls[0]["id"]])
    assert calls == [controls[0]["id"]]
    states = run()
    assert sorted(calls) == sorted(b["id"] for b in controls)
    assert states[-1]["totals"]["enrichment_unchanged"] == 10
    assert not any(state.get("model_calls", 0) or state.get("attention") for state in states[:-1])
    assert not any(step.get("code") == "NO_PROGRESS" for state in states for step in state.get("steps", []))
    assert len(run()) == 1 and len(calls) == len(controls)


@pytest.mark.parametrize("case", ["ambiguous", "unsent", "unmarked", "locked"])
def test_maintenance_does_not_replay_or_confirm_uncertain_enrichment(workspace, monkeypatch, case):
    engine, actor, pid, aid, create, run, *_ = workspace
    item = create()
    calls = []

    def preview(self, principal, project, form, *, preview, validate_scope):
        calls.append(form.binding_id)
        if case == "ambiguous":
            raise DomainError("VKS_MODEL_ERROR", "timeout", 503, {"upstream_status": 503}, retryable=True)
        if case == "unsent":
            raise ModelNotSent("VKS_MODEL_ERROR", "preflight", 503, retryable=True)
        if case == "locked":
            with engine.service.db() as s:
                s.get(Relation, item["id"]).manual_lock = True
            with engine.service.db() as s:
                validate_scope(s)
            pytest.fail("lock was ignored")
        return {"can_confirm": True, "preview_id": uid(), "sections": item["sections"]}

    monkeypatch.setattr(InteractiveAssistant, "reassociate", preview)
    monkeypatch.setattr(InteractiveAssistant, "confirm_reassociations", lambda *_a, **_k: pytest.fail("unsafe write"))
    states = run()
    assert states[-1]["totals"]["enrichment_rejected"] == 1
    assert not any(state.get("release_id") for state in states)
    if case == "unsent":
        assert len(calls) == 4 and not any(state.get("model_calls", 0) for state in states)
        # A later explicit task can recover a proven non-send.
        monkeypatch.setattr(InteractiveAssistant, "reassociate",
                            lambda *_a, **_k: {"enrichment": "unchanged", "cached": True})
        assert run()[-1]["totals"]["enrichment_unchanged"] == 1
    else:
        run()
        assert len(calls) == 1
    assert engine.links.bindings(actor, pid, aid)[0]["summary"] == item["summary"]


def test_old_enabled_watch_catches_up_once_with_existing_queue_and_budget(workspace, monkeypatch):
    from sqlalchemy import select
    from vks_api.jobs import execute_job
    from vks_api.knowledge_maintenance import dispatch_events, reconcile_watches
    from vks_api.knowledge_maintenance_models import KnowledgeMaintenanceRun as Run
    from vks_api.models import Job, KnowledgeOriginEvent, now

    engine, actor, pid, aid, create, _, *_ = workspace
    service = engine.service
    item = create()
    calls = []

    def preview(self, principal, project, form, **kwargs):
        calls.append(form.binding_id)
        form._maintenance_usage.append((26, 13))
        return {"enrichment": "unchanged"}

    monkeypatch.setattr(InteractiveAssistant, "reassociate", preview)
    form = AutopilotCommand(operation="enable", analysis_set_id=aid, expected_version=0)
    status = control(service, actor, pid, aid, form, uid())
    with service.db() as s:
        job = s.get(Job, status["recent"][0]["job_id"])
        job.state = "succeeded"
        previous = s.get(Run, job.input_json["run_id"])
        previous.checkpoint_json = {"state": "completed", "covered_version": status["selection_version"]}
        s.flush()
        for _ in range(2):
            reconcile_watches(service, s)
            s.flush()
        event = s.scalars(select(KnowledgeOriginEvent).where(KnowledgeOriginEvent.kind == "watch_catchup")).one()
        assert event.inputs_json["enrichment_catchup"] == previous.id
        eid = event.id
    for _ in range(2):
        dispatch_events(service)
        with service.db() as s:
            jid = s.scalar(select(Run.job_id).where(Run.event_id == eid))
            assert jid
        execute_job(service, jid)
        with service.db() as s:
            job = s.get(Job, jid)
            assert job.state == "succeeded", job.error_json
            state = s.get(Run, job.input_json["run_id"]).checkpoint_json
            if eid := state.get("continuation"):
                s.get(KnowledgeOriginEvent, eid).created_at = now()
    assert not eid and calls == [item["id"]]
    assert state["totals"]["binding_tokens"] == 39 and state["enrichment_version"] == 1
    with service.db() as s:
        reconcile_watches(service, s)
        s.flush()
        assert not list(s.scalars(select(KnowledgeOriginEvent).where(
            KnowledgeOriginEvent.kind == "watch_catchup", ~KnowledgeOriginEvent.processed,
        )))


@pytest.mark.parametrize("choice", [0, 1])
def test_watch_and_interactive_share_preview_and_confirmation(workspace, monkeypatch, choice):
    from vks_api.association_inference import response_for
    from vks_api.explanation_batches import readable_capabilities, saved_explanations

    engine, actor, pid, aid, create, run, *_ = workspace
    before = create(lecture=True)
    calls = []

    def model(config, payload):
        assert payload["text"]["format"]["name"] == "association_enrichment"
        calls.append(payload)
        return response_for({"choice": choice, "confidence": 0.93}, config["protocol"], (35, 6), [])

    monkeypatch.setattr(ai_gateway, "request_model", model)
    states = run(ordinary=True)
    assert len(calls) == 1, states
    totals = states[-1]["totals"]
    assert totals["binding_tokens"] == 41 and totals["enrichment_checked"] == 1
    after, = engine.links.bindings(actor, pid, aid)
    if choice:
        assert totals["enrich_binding"] == totals["refresh_binding"] == 1
        release, = [state["release_id"] for state in states if state.get("release_id")]
        saved, = engine.links.bindings(actor, pid, release_id=release)
        # A frozen relation has its own ID and row version.
        assert saved == {**after, "id": saved["id"], "binding_version": saved["binding_version"]}
        assert after["summary"].startswith(before["summary"] + "\n\n") and NOTICE + " [2]" in after["summary"]
        assert after["sections"][:1] == before["sections"] and len(after["sections"]) == 2
        with engine.service.db() as s:
            lecture = saved_explanations(engine.service, s, pid, [binding_reference(after)],
                                         readable_capabilities(engine.service, s, actor, pid))
            assert lecture[after["id"]][1]["explanation"] == RULE + " [1]"
    else:
        assert totals["enrichment_unchanged"] == 1 and not totals.get("refresh_binding")
        assert before == after and not any(state.get("release_id") for state in states)
    assert len(run(ordinary=True)) == len(run()) == 1
    assert len(calls) == 1


def test_enrichment_policy_recovery_and_effective_request_budget(workspace, monkeypatch):
    from sqlalchemy import select

    engine, actor, pid, aid, create, run, *_ = workspace
    item = create()

    def update(**changes):
        with engine.service.db() as s:
            model = s.scalar(select(ModelPolicy).where(ModelPolicy.project_id == pid))
            model.settings = {**model.settings, **changes}

    def denied(*args, **kwargs):
        raise DomainError("VKS_EVIDENCE_STALE", "not yet available", 422, {"reason_code": "draft_restricted"})

    monkeypatch.setattr(InteractiveAssistant, "reassociate", denied)
    failed = run()
    assert not any(state.get("model_calls") for state in failed)
    assert failed[-1]["totals"]["enrichment_rejected"] == 1
    monkeypatch.setattr(InteractiveAssistant, "reassociate",
                        lambda *_a, **_k: {"enrichment": "unchanged", "cached": True})
    update(association_max_input_tokens=9000)
    assert run()[-1]["totals"]["enrichment_unchanged"] == 1
    update(max_input_tokens=11000)
    assert len(run()) == 1
    update(association_max_input_tokens=11000)
    assert run()[-1]["totals"]["enrichment_unchanged"] == 1
    with engine.service.db() as s:
        assert not knowledge_enrichment.pending(engine, s, actor, pid, aid, [item])


def test_enrichment_write_and_marker_rollback_together(workspace):
    engine, actor, pid, aid, create, *_ = workspace
    item = create()
    with pytest.raises(RuntimeError), engine.service.db() as s:
        knowledge_enrichment.mark_saved(engine, s, actor, pid, aid, item["id"])
        raise RuntimeError("abort")
    with engine.service.db() as s:
        keys = knowledge_enrichment.pending(engine, s, actor, pid, aid, [item])
        assert knowledge_enrichment.reserve(engine.service, s, actor, pid, keys[item["id"]])
    # A worker can disappear after claiming and before writing a job step.
    # Assume ambiguous delivery, even on the next process's recovery attempt.
    with engine.service.db() as s:
        assert not knowledge_enrichment.reserve(engine.service, s, actor, pid, keys[item["id"]])
        assert not knowledge_enrichment.pending(engine, s, actor, pid, aid, [item])


def test_sibling_change_reopens_only_relevant_input(workspace, monkeypatch):
    from vks_api.association_inference import response_for

    engine, actor, pid, aid, create, run, manager, doc = workspace
    before = create(lecture=True)
    calls = []

    def model(config, payload):
        calls.append(payload)
        return response_for({"choice": 0, "confidence": 0.93}, config["protocol"], (9, 4), [])

    monkeypatch.setattr(ai_gateway, "request_model", model)
    run()
    assert len(calls) == 1
    project = engine.service, actor, manager, pid, aid
    changed = test_materials.stage(*project, "documents", DOC.replace("处理通知", "结果通知"), doc["package_id"])
    activation = test_materials.activate(*project, [changed])
    if jid := activation.get("job_id"):
        from vks_api.jobs import execute_job

        with pytest.raises(DomainError, match="迁移"):
            run()
        execute_job(engine.service, jid)
    current, = engine.links.bindings(actor, pid, aid)
    assert current["validity_status"] == "valid" and current["summary"] == before["summary"]
    assert current["sections"][0]["document_revision_id"] != before["sections"][0]["document_revision_id"]
    results = run()
    assert len(calls) == 2, [state.get("steps") for state in results]
    assert len(run()) == 1 and len(calls) == 2


def test_targeted_request_replay_resolves_original_job(workspace, monkeypatch):
    engine, actor, pid, aid, create, run, *_ = workspace
    item = create()
    service = engine.service
    monkeypatch.setattr(InteractiveAssistant, "reassociate",
                        lambda *_a, **_k: {"enrichment": "unchanged", "cached": True})
    options = {"binding_ids": [item["id"]], "key": uid(), "expected_version": 0}
    job = check_enrichment(service, actor, pid, aid, **options)["recent"][0]["job_id"]
    _drain(service, job)
    run()
    assert check_enrichment(service, actor, pid, aid, **options)["recent"][0]["job_id"] == job
    with pytest.raises(DomainError) as error:
        check_enrichment(service, actor, pid, aid, **options, module_only=True)
    assert error.value.code == "VKS_IDEMPOTENCY_CONFLICT"


def test_confirmed_foreground_increment_covers_next_background_pass(workspace, monkeypatch):
    from vks_api.association_inference import response_for
    from vks_api.interactive_ai import ReassociationInput

    engine, actor, pid, aid, create, run, *_ = workspace
    item = create(lecture=True)
    calls = []

    def model(config, payload):
        calls.append(payload)
        return response_for({"choice": 1, "confidence": 0.93}, config["protocol"], (11, 3), [])

    monkeypatch.setattr(ai_gateway, "request_model", model)
    form = ReassociationInput(
        analysis_set_id=aid, package_id=item["package_id"], target=item["target"], mode="documents",
        enrich=True, binding_id=item["id"], binding_version=item["binding_version"],
        point_revision_id=item["point_revision_id"],
    )
    preview = engine.reassociate(actor, pid, form, preview=True)
    assert preview["enrichment"] == "added" and preview["can_confirm"]
    assert engine.confirm_reassociations(actor, pid, [preview["preview_id"]])["saved"]
    states = run(ordinary=True)
    assert len(calls) == len(states) == 1
    assert not states[0].get("model_calls") and not states[0]["totals"].get("enrichment_checked")
