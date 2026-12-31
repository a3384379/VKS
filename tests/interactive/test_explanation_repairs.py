"""Legacy lecture text is immutable, independently of today's reuse decision."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select
from vks_api import ai_gateway
from vks_api.association_grounding import SourceSlot
from vks_api.explanation_batches import (
    anchor_digest,
    assess_explanations,
    binding_reference,
    lecture_citations,
    readable_capabilities,
    saved_explanations,
    store_bound_explanation,
)
from vks_api.exports import canonical
from vks_api.interactive_ai import ExplanationInput, InteractiveAssistant
from vks_api.jobs import execute_job
from vks_api.knowledge_maintenance_models import KnowledgeMaintenanceRun
from vks_api.materials import MaterialService
from vks_api.models import Artifact, Revision, uid
from vks_api.prototype_edit import _artifact
from vks_api.reading import revision_policy
from vks_api.readonly_export import projection
from vks_api.service import DomainError

from tests.interactive import test_assistant
from tests.interactive.test_explanation_separation import saved_binding
from tests.interactive.test_knowledge import current, form, root
from tests.prototype.test_v3_workflow import _headers

workspace = test_assistant.workspace
interactive = test_assistant.interactive
assistant = test_assistant.assistant


@pytest.mark.parametrize("claim", [
    "- 直接退回。\n- 确认申请。[1]",
    "## 必须重新提交申请",
    "[允许自动提交](#go)",
    "```\n无需确认。[1]\n```",
    "直接退回。\n确认申请。[1]",
    "已生效[1]。无需重试。",
    "直接退回。\\[1\\]",
    "直接退回。&#91;1&#93;",
    "[直接退回。 [1]](#go)",
])
def test_cannot_borrow_or_hide_support(claim):
    assert not lecture_citations("填写申请。[1]\n\n" + claim, ["source"])


def test_visible_link_and_structure():
    assert lecture_citations("## 操作步骤\n- [填写申请](#step)[1]\n- 确认申请。[2]\n\n[返回目录](#toc)",
                             ["first", "second"]) == [["1"], ["2"]]


def seed(assistant, text):
    (web, service, owner, pid, aid, grant, package, section, _), _, _ = assistant
    section = next(x for x in service.workspace(owner, pid, aid)["entities"]
                   if x["type"] == "section" and x["stable_key"] == "charge.guide.create")
    reply = web.post(root(pid) + "/bindings", json=form(aid, package, section),
                     headers=_headers(grant, current(web, pid, aid, grant)["selection_version"], uid()))
    assert reply.is_success
    item = binding_reference(saved_binding(web, pid, aid, grant))
    with service.db() as s:
        sources = [s.get(Revision, rid) for rid in [item["point_revision_id"], *item["section_ids"]]]
        if text is None:
            source = sources[1]
            text = "核对申请范围。[1]\n\n" + SourceSlot.read(
                {"name": source.name, "revision_id": source.id, "content": source.content}
            ).blocks[0]
        data = {"section_ids": item["section_ids"], "model_id": "original", "explanation": text,
                "title": "核对范围", "unknowns": ["保留未证实事项"], "confidence": 0.92}
        row = _artifact(
            s, service, pid, s.get(Artifact, package).snapshot_id, "prototype-explanations", canonical(data),
            "generated", "application/json",
            {"anchor_digest": anchor_digest(item), "point_revision_id": item["point_revision_id"],
             "section_ids": item["section_ids"], "input_revision_provenance": [
                {"entity_id": r.entity_id, "revision_id": r.id, "sha256": r.content_sha256,
                 "artifact_id": r.artifact_id, **revision_policy(s, r)} for r in sources
             ]},
        )
        return item, data, row.id


def submit(assistant, item):
    (web, service, _owner, pid, aid, grant, *_), _, _ = assistant
    result = web.post(root(pid) + "/explanation-batches", json={"analysis_set_id": aid, "binding_ids": [item["id"]]},
                      headers=_headers(grant, current(web, pid, aid, grant)["selection_version"], uid()))
    assert result.is_success, result.text
    jid = result.json()["data"]["job_id"]
    service.process_job(jid)
    return web.get(root(pid) + "/explanation-batches/" + jid, headers=_headers(grant, 0, uid())).json()["data"]


NOTE = "**资料缺口：** 资料未说明后续操作是否完成。"


def artifacts(s):
    return list(s.scalars(select(Artifact).where(Artifact.relative_path.startswith("prototype-explanations/"))))


@pytest.mark.parametrize("background", [False, True])
def test_local_append_and_frozen_read(assistant, background):
    (web, service, owner, pid, aid, grant, *_), body, calls = assistant
    item, prior, old_id = seed(assistant, "核对申请范围。[1]\n\n" + NOTE)
    with service.db() as s:
        caps = readable_capabilities(service, s, owner, pid)
        assert not saved_explanations(service, s, pid, [item], caps)
        assert assess_explanations(service, s, pid, [item], caps)[item["id"]].status == "local"
        assert not store_bound_explanation(service, s, owner, pid, item, {**prior, "explanation": "新正文。[1]"})
    manager = MaterialService(service)
    old_release = manager.checkpoint(owner, pid, aid, "旧版", uid())["id"]
    if background:
        url = f"/api/v4/projects/{pid}/knowledge/autopilot"
        job = web.post(url, json={"operation": "check", "analysis_set_id": aid, "expected_version": 0},
                       headers=_headers(grant, 0, uid())).json()["data"]["recent"][0]
        with service.db() as s:
            policy = s.scalar(select(ai_gateway.ModelPolicy).filter_by(project_id=pid))
            policy.settings = {**policy.settings, "allow_external": False}
        execute_job(service, job["job_id"])
        with service.db() as s:
            record = s.get(KnowledgeMaintenanceRun, job["run_id"])
            assert not record.checkpoint_json.get("model_calls")
            assert any(x["action"] == "save_explanation" for x in record.checkpoint_json["steps"])
    else:
        assert submit(assistant, item)["saved"] == 1
        assert submit(assistant, item)["reused"] == 1
    new_release = manager.checkpoint(owner, pid, aid, "新版本", uid())["id"]
    updated = {**prior, "explanation": "核对申请范围。[1]", "unknowns": [*prior["unknowns"], NOTE]}
    with service.db() as s:
        assert len(artifacts(s)) == 2
        assert service.read_artifact(s.get(Artifact, old_id)) == canonical(prior)
        assert saved_explanations(service, s, pid, [item], caps)[item["id"]][1] == updated
        for rid, expected in ((new_release, updated), (old_release, prior)):
            payload, _, _ = projection(service, s, owner, pid, rid, caps)
            assert payload["bindings"][0]["saved_explanation"] == expected
    for rid, expected in ((new_release, updated), (old_release, prior)):
        result = web.post(root(pid) + "/explain", json={**body, "analysis_set_id": None, "release_id": rid},
                          headers=_headers(grant, 0, uid())).json()["data"]
        assert result["cached"] and result["explanation"] == expected["explanation"]
        assert result["unknowns"] == expected["unknowns"]
    assert not calls
    with service.db() as s:
        latest, = [row for row in artifacts(s) if row.id != old_id]
        latest.metadata_json = {**latest.metadata_json, "requires_source_read": True}
        limited = {**caps, "allowed_source": False}
        payload, _, _ = projection(service, s, owner, pid, new_release, limited)
        assert "saved_explanation" not in payload["bindings"][0]


@pytest.mark.parametrize("outcome", ["support", "paraphrase", "wrong_quote", "gap", "cancel", "permission"])
def test_repair_only_located_claim(assistant, monkeypatch, outcome):
    (_web, service, owner, pid, _aid, _grant, *_), body, calls = assistant
    old_text = "核对申请范围。[1]\n\n新增项要有唯一编码。\n\n保留原文。[1]"
    item, original, old_id = seed(assistant, old_text if outcome == "paraphrase" else None)
    changed = False

    def model(config, payload):
        nonlocal changed
        assert payload["text"]["format"]["name"] == "lecture_support"
        request = json.loads(payload["input"][1]["content"])
        calls.append(request)
        assert len(request["gaps"]) == 1 and len(request["sources"]) == 1
        quote = request["sources"][0]["passages"][0]["text"]
        answer = {"gap": 1, "source": 1, "passage": 1, "quote": quote}
        if outcome == "gap":
            answer.update(source=0, passage=0, quote="")
        if outcome == "wrong_quote":
            answer["quote"] += "！"
        if outcome == "permission":
            with service.db() as s:
                art = s.get(Artifact, old_id)
                art.metadata_json = {**art.metadata_json, "allow_external": False}
        changed = True
        result = test_assistant.response(item["section_ids"][0])
        result["output"][0]["content"][0]["text"] = json.dumps({"supports": [answer]})
        return result

    def validate(s):
        if outcome == "cancel" and changed:
            raise DomainError("VKS_CANCELLED", "已取消", 409)

    monkeypatch.setattr(ai_gateway, "request_model", model)

    def run():
        return InteractiveAssistant(service).run(owner, pid, ExplanationInput(**body),
                                                  validate_scope=validate, persist_bound=True)

    if outcome == "gap":
        result = run()
        assert result["unknowns"] == [*original["unknowns"], original["explanation"].splitlines()[-1]]
        assert result["explanation"].rstrip() == "核对申请范围。[1]"
        assert run()["cached"]
    elif outcome == "paraphrase":
        result = run()
        quote = calls[0]["sources"][0]["passages"][0]["text"]
        name = calls[0]["sources"][0]["name"]
        assert result["explanation"] == old_text.replace("新增项要有唯一编码。", f"「{name}」{quote}[1]")
        assert result["unknowns"] == [*original["unknowns"], "新增项要有唯一编码。"]
    elif outcome == "support":
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [future.result() for future in [pool.submit(run), pool.submit(run)]]
        name = calls[0]["sources"][0]["name"]
        before, claim = original["explanation"].rsplit("\n", 1)
        assert all(result["explanation"] == f"{before}\n「{name}」{claim}[1]" for result in results)
        assert all(result["unknowns"] == original["unknowns"] for result in results)
        assert sorted(x["cached"] for x in results) == [False, True]
    else:
        with pytest.raises(DomainError) as exc:
            run()
        assert exc.value.code == ("VKS_CANCELLED" if outcome == "cancel" else "VKS_LECTURE_EVIDENCE_GAP")
        if outcome == "wrong_quote":
            with pytest.raises(DomainError):
                run()
    assert len(calls) == 1
    with service.db() as s:
        assert len(artifacts(s)) == 1 + (outcome in {"support", "gap", "paraphrase"})
        assert service.read_artifact(s.get(Artifact, old_id)) == canonical(original)


@pytest.mark.parametrize(("title", "claim", "role"), [
    ("禁止操作", "跳过复核。", "document"),
    ("Only for reviewers", "Submit the request.", "document"),
    ("错误示例", "删除凭证。", "document"),
    ("演示入口", "申请已完成。", "prototype"),
    ("演示入口", "付款成功。", "prototype"),
])
def test_never_isolate_scoped_or_static_result(title, claim, role):
    from vks_api.explanation_repairs import _replacement

    slot = SourceSlot.read({"name": title, "content": f"# {title}\n\n{claim}", "revision_id": "chapter"})
    with pytest.raises(DomainError, match="缺少可逐项核对的依据"):
        _replacement(claim, slot, 1, claim, role)


@pytest.mark.parametrize("denial", ["requires_source_read", "requires_trace_read", "confidential", "allow_external",
                                    "allow_platform_llm"])
def test_permission_follows_repaired_lecture(assistant, denial):
    from vks_api.exports import allow_artifact
    from vks_api.reading import permits_project_model

    (_, service, owner, pid, *_), body, calls = assistant
    item, _, old = seed(assistant, "核对申请范围。[1]\n\n" + NOTE)
    InteractiveAssistant(service).run(owner, pid, ExplanationInput(**body), persist_bound=True)
    assert not calls
    with service.db() as s:
        parent = s.get(Artifact, old)
        if denial == "confidential":
            parent.sensitivity = "confidential"
        else:
            parent.metadata_json = {**parent.metadata_json, denial: not denial.startswith("allow_")}
    with service.db() as s:
        child, = [row for row in artifacts(s) if row.id != old]
        caps = readable_capabilities(service, s, owner, pid)
        if denial.startswith("allow_") or denial == "confidential":
            assert not permits_project_model(s, pid, child, allow_source=True)
        if not denial.startswith("allow_"):
            key = {"requires_source_read": "allowed_source", "requires_trace_read": "allowed_trace",
                   "confidential": "allowed_confidential"}[denial]
            limited = {**caps, key: False}
            assert not allow_artifact(child, limited, s)
            assert not saved_explanations(service, s, pid, [item], limited)


@pytest.mark.parametrize("text", [
    "## 禁止操作\n\n- 跳过复核。[1]",
    "以下操作只限管理员：\n\n- 跳过复核。[1]",
    "下面的操作一律不能执行。\n\n- 跳过复核。[1]",
    "管理人员专用\n\n- 跳过复核。[1]",
    "常见违规操作\n\n- 跳过复核。[1]",
    "这些行为均将受到处罚。\n\n- 跳过复核。[1]",
    "演示环境开放。\n\n1. 跳过复核。[1]",
    "试运行期间\n\n跳过复核。[1]",
    "1. 仅对试运行开放\n    - 跳过复核。[1]",
    "| 限制 | 操作 |\n| --- | --- |\n| 正式版 | 禁止跳过复核。[1] |",
    "允许跳过复核。[1]\n\n> 例外：正式版禁止跳过复核。",
    "允许跳过复核。[1]但正式版除外。",
])
def test_never_strip_qualifier_from_existing_lecture(assistant, text):
    (_, service, owner, pid, *_), body, calls = assistant
    item, original, old_id = seed(assistant, text)
    with pytest.raises(DomainError) as exc:
        InteractiveAssistant(service).run(owner, pid, ExplanationInput(**body), persist_bound=True)
    assert exc.value.code == "VKS_LECTURE_EVIDENCE_GAP"
    assert not calls
    with service.db() as s:
        assert [row.id for row in artifacts(s)] == [old_id]
        assert service.read_artifact(s.get(Artifact, old_id)) == canonical(original)
        state = assess_explanations(service, s, pid, [item], readable_capabilities(service, s, owner, pid))
        assert state[item["id"]].status == "gap"


def test_unreadable_latest_cannot_be_replaced_as_missing(assistant):
    (web, service, owner, pid, aid, *_), body, calls = assistant
    item, original, old = seed(assistant, "保留访问受限的讲解。[1]")
    grant = service.create_token(owner, pid, {"name": "editor", "scopes": ["knowledge:edit", "knowledge:read"]})
    editor = service.authenticate(grant["token"], "token")
    with service.db() as s:
        parent = s.get(Artifact, old)
        parent.metadata_json = {**parent.metadata_json, "requires_trace_read": True}
    with service.db() as s:
        caps = readable_capabilities(service, s, editor, pid)
        assert not saved_explanations(service, s, pid, [item], caps)
        assert not assess_explanations(service, s, pid, [item], caps)
        assert not store_bound_explanation(service, s, editor, pid, item, {**original, "explanation": "整篇重写。[1]"})
    response = web.post(root(pid) + "/explain", json=body,
                        headers={**_headers(grant, current(web, pid, aid, grant)["selection_version"], uid()),
                                 "X-VKS-Save-Bound-Explanation": "verify"})
    assert not response.is_success
    assert "保留访问受限" not in response.text and old not in response.text and "旧稿" not in response.text
    assert not calls
    with service.db() as s:
        assert [row.id for row in artifacts(s)] == [old]
        assert saved_explanations(service, s, pid, [item], readable_capabilities(service, s, owner, pid)) == {
            item["id"]: (old, original)
        }


def test_malformed_breaks_or_digits_are_not_claims():
    from vks_api.lecture_validation import inspect_lecture

    assert inspect_lecture("检查资料。[1]\r\r第二条说明。", ["r"]) == ([], [])
    assert not lecture_citations("确认申请。[1]\n\n123[2]", ["r", "s"])
    assert not lecture_citations("确认申请。[1]\n\n１２３[2]", ["r", "s"])
    assert lecture_citations("确认申请。[1]\r\n\r\n2026年规则。[2]", ["r", "s"])


@pytest.mark.parametrize("hidden", [False, True])
def test_evidence_review_does_not_displace_existing_lecture(assistant, hidden):
    (web, service, owner, pid, aid, grant, *_), _, calls = assistant
    MaterialService(service).open(owner, pid, aid)
    item, _, old = seed(assistant, "标题未引。\n\n核对范围。[1]")
    if hidden:
        grant = service.create_token(owner, pid, {
            "name": "editor", "scopes": ["knowledge:edit", "knowledge:read", "source:import"]
        })
        with service.db() as s:
            parent = s.get(Artifact, old)
            parent.metadata_json = {**parent.metadata_json, "requires_trace_read": True}
    version = current(web, pid, aid, grant)["selection_version"]
    response = web.post(root(pid) + "/explanation-batches/renew-evidence",
                        json={"analysis_set_id": aid, "binding_ids": [item["id"]]},
                        headers=_headers(grant, version, uid()))
    assert response.is_success, response.text
    assert response.json()["data"] == {"selection_version": version, "documents": {}, "added": 0}
    assert binding_reference(saved_binding(web, pid, aid, grant)) == item
    assert not calls and old not in response.text


def test_inherited_floor_and_legacy_lecture_policy(assistant):
    from vks_api.exports import allow_artifact
    from vks_api.reading import artifact_policy, permits_project_model

    (_, service, owner, pid, *_), body, calls = assistant
    _, _, old = seed(assistant, "核对范围。[1]\n\n" + NOTE)
    with service.db() as s:
        parent = s.get(Artifact, old)
        parent.metadata_json = {**parent.metadata_json, "requires_source_read": True, "allow_platform_llm": False}
    InteractiveAssistant(service).run(owner, pid, ExplanationInput(**body), persist_bound=True)
    assert not calls
    with service.db() as s:
        parent = s.get(Artifact, old)
        child, = [row for row in artifacts(s) if row.id != old]
        assert child.metadata_json["original_artifact_id"] == old
        assert child.metadata_json["lecture_input_sha256"] == parent.sha256
        caps = {**readable_capabilities(service, s, owner, pid), "allowed_source": False}
        parent.metadata_json = {**parent.metadata_json, "requires_source_read": False, "allow_platform_llm": True}
        assert not allow_artifact(child, caps, s)
        assert not permits_project_model(s, pid, child, allow_source=True)
        child.metadata_json = {**child.metadata_json, "lecture_input_sha256": "0" * 64}
        assert artifact_policy(s, child)["requires_trace_read"]
        # Earlier repairs had only a repaired_from link.
        child.metadata_json = {k: v for k, v in child.metadata_json.items() if k not in {
            "lecture_input_sha256", "original_artifact_id", "allow_platform_llm", "requires_source_read",
        }}
        assert allow_artifact(child, caps, s)
        parent.metadata_json = {**parent.metadata_json, "requires_source_read": True, "allow_external": False}
        assert not allow_artifact(child, caps, s)
        assert not permits_project_model(s, pid, child, allow_source=True)


def test_complete_uncited_tail_keeps_punctuation_and_stays_unverified():
    from types import SimpleNamespace

    from vks_api.explanation_repairs import Support, _patch
    from vks_api.lecture_validation import inspect_lecture

    first = "确认申请。[1]"
    tail = "请保存回单。"
    groups, gaps = inspect_lecture(first + tail, ["r"])
    assert groups == [["1"]] and len(gaps) == 1 and gaps[0].claim == tail
    prior = {"explanation": first + tail, "unknowns": [], "section_ids": ["r"]}
    patched = _patch(SimpleNamespace(candidate=prior, gaps=gaps), [], [Support(gap=1, source=0, passage=0, quote="")], {})
    assert patched["unknowns"] == [tail] and patched["explanation"] == first
    for suffix in ("请保存回单", "但正式版除外。", "请保存回单。\n\n- 开箱。[1]"):
        assert inspect_lecture(first + suffix, ["r"]) == ([], [])


@pytest.mark.parametrize("consumer_kind", ["direct", "other_actor", "batch"])
def test_cancelled_repair_shares_only_identical_authorized_decisions(assistant, monkeypatch, consumer_kind):
    from contextlib import contextmanager
    from threading import Event

    from vks_api import association_decisions
    from vks_api.ai_gateway import ModelUsage

    (_, service, owner, pid, _, grant, *_), body, calls = assistant
    batch = consumer_kind == "batch"
    other_actor = consumer_kind == "other_actor"
    if batch:
        owner = service.authenticate(grant["token"], "token")
    item, original, old_id = seed(assistant, None)
    principal = owner
    if other_actor:
        grant = service.create_token(owner, pid, {"name": "editor", "scopes": ["knowledge:edit", "knowledge:read"]})
        principal = service.authenticate(grant["token"], "token")
    first, next_form = ExplanationInput(**body), ExplanationInput(**body)
    # Context omitted from the repair prompt may differ across UI and maintenance.
    next_form.context.page_title = "另一入口"
    next_form._maintenance_usage = []
    entered, registered, cancelled = Event(), Event(), Event()
    register = association_decisions.participating

    @contextmanager
    def join(lock, current=None):
        with register(lock, current):
            if current is next_form or (batch and current is None):
                registered.set()
            yield

    def model(config, payload):
        calls.append(payload)
        entered.set()
        assert registered.wait(10)
        request = json.loads(payload["input"][1]["content"])
        quote = request["sources"][0]["passages"][0]["text"]
        result = test_assistant.response(item["section_ids"][0])
        result["output"][0]["content"][0]["text"] = json.dumps({
            "supports": [{"gap": 1, "source": 1, "passage": 1, "quote": quote}]
        })
        cancelled.set()
        return result

    def live(s):
        if cancelled.is_set():
            raise DomainError("VKS_CANCELLED", "已取消", 409)

    monkeypatch.setattr(association_decisions, "participating", join)
    monkeypatch.setattr(ai_gateway, "request_model", model)
    with ThreadPoolExecutor(2) as pool:
        producer = pool.submit(InteractiveAssistant(service).run, owner, pid, first,
                               validate_scope=live, persist_bound=True)
        assert entered.wait(10)
        if batch:
            consumer = pool.submit(submit, assistant, item)
        else:
            consumer = pool.submit(InteractiveAssistant(service).run, principal, pid, next_form, persist_bound=True)
        with pytest.raises(DomainError) as exc:
            producer.result()
        assert exc.value.code == "VKS_CANCELLED"
        result = consumer.result()
    count = 2 if other_actor else 1
    if batch:
        assert result["reused"] == 1 and not result["failed"]
    else:
        assert result["cached"] is (not other_actor)
    assert len(calls) == count and next_form._maintenance_usage == ([(100, 50)] if other_actor else [])
    assert first._overlap is next_form._overlap is None
    with service.db() as s:
        records = list(s.scalars(select(ModelUsage).where(ModelUsage.project_id == pid)))
        assert [(r.state, r.input_tokens, r.output_tokens) for r in records] == [("succeeded", 100, 50)] * count
        assert len(artifacts(s)) == 2
        assert service.read_artifact(s.get(Artifact, old_id)) == canonical(original)


@pytest.mark.parametrize("protocol", ["responses", "chat"])
def test_repair_schema_has_precisely_one_slot_per_gap(protocol):
    from types import SimpleNamespace

    from vks_api.explanation_repairs import Support, _patch, _request

    config = {"protocol": protocol, "model_id": "test", "max_output_tokens": 800}
    binding = {"target": {"route": "/", "selector": "main", "label": "入口"}}
    for count in (2, 1, 8):
        lecture = SimpleNamespace(
            candidate={"explanation": "原稿", "unknowns": [], "section_ids": ["r"]},
            gaps=[SimpleNamespace(claim="核实对象") for _ in range(count)],
        )
        body = _request(config, binding, lecture, [], {})
        schema = (body["text"]["format"] if protocol == "responses" else body["response_format"]["json_schema"])["schema"]
        items = schema["properties"]["supports"]
        assert items["minItems"] == items["maxItems"] == count
        assert schema["$defs"]["Support"]["properties"]["gap"]["maximum"] == count
        duplicate = Support(gap=1, source=0, passage=0, quote="")
        with pytest.raises(DomainError) as exc:
            _patch(lecture, [], [duplicate] * max(count, 2), {})
        assert exc.value.code == "VKS_LECTURE_EVIDENCE_GAP"


@pytest.mark.parametrize("independent", [True, False])
def test_lecture_repair_while_another_point_is_written(assistant, monkeypatch, independent):
    (web, service, owner, pid, aid, grant, package, section, _), body, calls = assistant
    item, _, _ = seed(assistant, None)

    def model(config, payload):
        request = json.loads(payload["input"][1]["content"])
        calls.append(request)
        quote = request["sources"][0]["passages"][0]["text"]
        answer = {"gap": 1, "source": 1, "passage": 1, "quote": quote}
        if independent:
            other = form(aid, package, section)
            other["target"].update(selector="#dialog", label="Code")
            saved = web.post(root(pid) + "/bindings", json=other,
                             headers=_headers(grant, current(web, pid, aid, grant)["selection_version"], uid()))
            assert saved.is_success, saved.text
        else:
            from vks_api.models import Analysis

            with service.db() as s:
                s.get(Analysis, aid).selection_version += 1
        result = test_assistant.response(item["section_ids"][0])
        result["output"][0]["content"][0]["text"] = json.dumps({"supports": [answer]})
        return result

    monkeypatch.setattr(ai_gateway, "request_model", model)
    engine = InteractiveAssistant(service)

    def run():
        return engine.run(owner, pid, ExplanationInput(**body), persist_bound=True)

    if independent:
        assert run()["explanation"] and run()["cached"]
        assert len(calls) == 1
    else:
        with pytest.raises(DomainError) as err:
            run()
        assert err.value.code == "VKS_VERSION_CONFLICT"
