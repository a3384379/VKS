"""Synthetic, offline recovery against the material service and immutable previews."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from vks_api import ai_gateway, association_decisions
from vks_api.ai_gateway import ModelPolicy, ModelUsage, PolicyInput
from vks_api.association_inference import response_for
from vks_api.association_rebind import context_digest, current_plan
from vks_api.association_recovery import recover
from vks_api.interactive import InteractiveBinding
from vks_api.interactive_ai import (
    AssistanceInput,
    ExplanationInput,
    InteractiveAssistant,
    ReassociationInput,
    ReassociationOutput,
)
from vks_api.maintenance_targets import control_lock
from vks_api.models import Relation, uid
from vks_api.service import DomainError

from tests.interactive import test_materials
from tests.interactive.test_association_continuity import _OLD, _PARTS
from tests.interactive.test_materials import activate, stage

materials = test_materials.materials

_OLD_CHAPTER = "# 手册\n\n## 1. 借书\n\n按证登记。"
_NEW_CHAPTER = _OLD_CHAPTER.replace("1. 借书", "借书")
_BEFORE = _OLD_CHAPTER + "\n\n**学生**\n\n上限 2 本。\n\n**教师**\n\n上限 4 本。"
_AFTER = _NEW_CHAPTER + "\n\n### 学生\n\n上限 2 本。\n\n### 教师\n\n上限 4 本。"
_DRAFT = "借阅按证登记。[1] 旧稿专属标记。[1]"


@pytest.fixture
def migrate(materials, monkeypatch):
    _, service, actor, manager, projects = materials
    pid, aid = projects[0]
    engine = InteractiveAssistant(service)
    project = (service, actor, manager, pid, aid)
    calls = []

    def responder(config, body):
        wire = json.loads(body.get("messages", body.get("input"))[1]["content"])
        calls.append(wire)
        assert "旧稿专属标记" not in str(wire)
        if "groups" in wire or "documents" in wire:
            positions = sorted(g["position"] for doc in wire.get("documents", [wire]) for g in doc["groups"])
            assert positions == list(range(1, len(positions) + 1))
            answer = {"results": [
                {"position": i, "scope": "preserved", "quote": ""} for i in positions
            ]}
        else:
            answer = {"title": "借阅", "explanation": "依据不足", "confidence": .2,
                      "unknowns": ["MISSING_EVIDENCE"], "section_revision_ids": []}
        return response_for(answer, config["protocol"], (113, 21), [])

    monkeypatch.setattr(ai_gateway, "request_model", responder)
    with service.db() as s:
        policy = PolicyInput(enabled=True, allow_external=True, model_id="synthetic", endpoint="https://api.openai.com/v1")
        s.add(ModelPolicy(id=uid(), project_id=pid, settings=policy.model_dump()))

    def move(old=_OLD_CHAPTER, new=_NEW_CHAPTER, *, name="1. 借书", second=False, changed_target=False, companion=None,
             lecture_index=None):
        proto = stage(*project, "prototype", '<title>借阅</title><button id="go">借阅</button>')
        doc = stage(*project, "documents", old)
        extra = [stage(*project, "documents", "# 限额\n\n限借 6 本。", name="other", filename="other.md")] if second else []
        activate(*project, [proto, doc, *extra])
        ordinary = AssistanceInput(analysis_set_id=aid, package_id=proto["artifact_id"], refresh=True,
                                   target={"route": "/", "frame_path": [], "selector": "#go", "label": "借阅"})
        _, rows, _, key, version, _ = engine.prepare(actor, pid, ordinary)
        names = [name, "限额"] if second else [name]
        if companion:
            names.append(companion)
        ids = [next(r["revision_id"] for r in rows if r["name"] == n) for n in names]
        summary = _DRAFT + (" 限借 6 本。[2]" if second else "") + (" 查看流转。[2]" if companion else "")
        binding = InteractiveBinding(analysis_set_id=aid, package_id=proto["artifact_id"], target=ordinary.target,
                                     section_revision_ids=ids, point={"title": "借阅", "summary": summary})
        generation = {"origin": "model", "model_id": "synthetic", "confidence": .95,
                      "input_revision_ids": ids, "request_key": key, "context_digest": context_digest(ordinary)}
        if second:
            generation.update(citation_recovery=True, citation_groups=[[rid] for rid in ids])
        engine.links.save(actor, pid, binding, str(version), uid(), generation=generation)
        if lecture_index is not None:
            from vks_api.explanation_batches import binding_reference, store_bound_explanation

            previous = binding_reference(engine.links.bindings(actor, pid, aid)[0])
            with service.db() as s:
                assert store_bound_explanation(service, s, actor, pid, previous, {
                    "explanation": "借阅核对原件。[1]", "section_ids": [ids[lecture_index]],
                    "unknowns": ["未说明后续步骤"], "confidence": .94,
                })
        updates = [stage(*project, "documents", new, doc["package_id"])]
        if changed_target:
            updates.append(stage(*project, "prototype", '<title>新版</title><button id="go">删除借书记录</button>',
                                 proto["package_id"]))
        migration = activate(*project, updates)["migration"]

        def read():
            return engine.links.bindings(actor, pid, aid)[0]

        def request():
            row = read()
            return ReassociationInput(analysis_set_id=aid, package_id=row["package_id"], refresh=True,
                                      target=row["target"], binding_id=row["id"], binding_version=row["binding_version"],
                                      point_revision_id=row["point_revision_id"])

        return SimpleNamespace(engine=engine, actor=actor, pid=pid, aid=aid, read=read, request=request, calls=calls,
                               summary=summary, migration=migration, project=project, doc=doc, responder=responder)

    return move


def _preview(case, form=None, **kwargs):
    return case.engine.reassociate(case.actor, case.pid, form or case.request(), preview=True, **kwargs)


def _usage(case):
    with case.engine.service.db() as s:
        return [(u.state, u.input_tokens, u.output_tokens) for u in s.scalars(select(ModelUsage))]


def _candidate(case):
    form = case.request()
    current = case.read()
    with case.engine.service.db() as s:
        state = case.engine.prepare(case.actor, case.pid, form, session=s)
        plan, selected, authorized = current_plan(case.engine, s, case.actor, case.pid, form, current, state)
        return recover(case.engine, s, case.actor, case.pid, form, current, plan, selected, authorized,
                       state[3], state[4], None)


@pytest.mark.parametrize(("old", "new", "title", "sizes"), [
    ("# 手册\n\n" + _OLD["content"], "# 手册\n\n" + "\n".join(row["content"] for row in _PARTS), "1. 借阅", [4]),
    (_BEFORE, _AFTER, "1. 借书", [3]),
    (_BEFORE, _AFTER, "1. 借书", [3, 1]),
])
def test_split_preserves_numbering_and_draft_through_preview_confirmation_and_replay(migrate, old, new, title, sizes):
    case = migrate(old, new, name=title, second=len(sizes) == 2)
    before = case.read()
    assert before["validity_status"] == "stale"
    if len(sizes) == 2:
        assert [row["name"] for row in before["sections"]] == ["限额"]
    preview = _preview(case)
    assert preview["recovery"] and preview["explanation"] == case.summary
    assert case.read()["point_revision_id"] == before["point_revision_id"]
    result = case.engine.view_preview(case.actor, case.pid, preview["preview_id"])
    ReassociationOutput.model_validate(result)
    assert result["citation_groups"] == preview["citation_groups"]
    assert [len(g) for g in result["citation_groups"]] == sizes
    args = (case.actor, case.pid, [preview["preview_id"]])
    done = case.engine.confirm_reassociations(*args)
    assert done == case.engine.confirm_reassociations(*args)
    after = case.read()
    assert after["summary"] == case.summary and after["validity_status"] == "valid"
    groups = after["citation_groups"]
    assert groups == result["citation_groups"]
    if len(sizes) == 2:
        primary, other = case.calls[0]["documents"]
        assert [g["position"] for g in primary["groups"]] == [1]
        assert [g["position"] for g in other["groups"]] == [2]
        assert "限借 6 本" in str(other["chapters"]) and "限借 6 本" not in str(primary["chapters"])
    assert [r["revision_id"] for r in after["sections"]] == [g[0] for g in groups] + [r for g in groups for r in g[1:]]
    assert len(case.calls) == 1 and _usage(case) == [("succeeded", 113, 21)]


def test_same_selector_on_replaced_prototype_cannot_recover_old_draft(migrate):
    case = migrate(changed_target=True)
    assert case.read()["target"]["label"] == "删除借书记录"
    assert _candidate(case) is None
    assert not case.calls


def test_recovery_does_not_authorize_sending_the_draft_during_later_rewrites(migrate):
    case = migrate()
    preview = _preview(case)
    retry = case.request().model_copy(update={"base_preview_id": preview["preview_id"], "instruction": "补充一段"})
    with pytest.raises(DomainError) as error:
        _preview(case, retry)
    assert error.value.code == "VKS_INVALID_EVIDENCE" and len(case.calls) == 1
    case.engine.confirm_reassociations(case.actor, case.pid, [preview["preview_id"]])
    _preview(case, case.request().model_copy(update={"instruction": "再次补充一段"}))
    assert len(case.calls) == 2
    assert "groups" in case.calls[0] and "groups" not in case.calls[1]
    assert not case.calls[1].get("previous_preview") and not case.calls[1].get("existing_binding")
    assert "旧稿专属标记" not in str(case.calls)


def test_recovery_revocation_between_reservation_and_request_is_free(migrate, monkeypatch):
    case = migrate()
    reserve = case.engine.ai.reserve
    point = case.read()["point_revision_id"]

    def revoke(*args, **kwargs):
        usage_id = reserve(*args, **kwargs)
        with case.engine.service.db() as s:
            edge = s.scalar(select(Relation).where(
                Relation.from_revision_id == point, Relation.relation_type == "supported_by_section",
            ))
            edge.excluded = True
        return usage_id

    monkeypatch.setattr(case.engine.ai, "reserve", revoke)
    with pytest.raises(DomainError):
        _preview(case)
    assert not case.calls and _usage(case) == [("not_sent", 0, 0)]
    assert case.read()["point_revision_id"] == point


def test_recovery_after_foreground_cancellation_reuses_one_review_for_waiting_maintenance(migrate, monkeypatch):
    case = migrate()
    first, second = case.request(), case.request()
    second._maintenance = True
    second._maintenance_usage = []
    entered, registered, cancelled = Event(), Event(), Event()

    def reply(config, body):
        entered.set()
        assert registered.wait(10)
        cancelled.set()
        return case.responder(config, body)

    def live(_):
        if cancelled.is_set():
            raise DomainError("VKS_CANCELLED", "取消", 409)

    def maintain():
        lock = control_lock(case.engine.service, case.pid, case.aid, second.package_id, second.target.model_dump())
        with association_decisions.participating(lock):
            registered.set()
            with lock:
                return InteractiveAssistant(case.engine.service).reassociate(case.actor, case.pid, second, preview=True)

    monkeypatch.setattr(ai_gateway, "request_model", reply)
    with ThreadPoolExecutor(2) as pool:
        front = pool.submit(_preview, case, first, validate_scope=live)
        assert entered.wait(10)
        back = pool.submit(maintain)
        with pytest.raises(DomainError) as error:
            front.result(timeout=15)
        assert error.value.code == "VKS_CANCELLED"
        result = back.result(timeout=15)
    assert result["recovery"] and result["cached"] and result["explanation"] == case.summary
    assert len(case.calls) == 1 and not second._maintenance_usage
    assert [row[1:] for row in _usage(case)] == [(113, 21)]


def test_numbered_siblings_allow_renumbering_of_short_contiguous_split(migrate):
    old = _BEFORE.replace("1. 借书", "2.1 借书") + "\n\n## 2.2 还书\n\n按证还书。"
    new = _AFTER + "\n\n## 还书\n\n按证还书。"
    case = migrate(old, new, name="2.1 借书")
    result = _preview(case)
    assert result["recovery"] and [len(group) for group in result["citation_groups"]] == [3]


def test_exact_reattachment_then_equivalent_renumbering_keeps_verifiable_provenance(migrate):
    old = _OLD_CHAPTER + "\n\n## 附录\n\n第一版。"
    same = old.replace("第一版。", "第二版。")
    case = migrate(old, same)
    assert case.migration["reattached"] == 1
    updated = stage(*case.project, "documents", same.replace("1. 借书", "借书"), case.doc["package_id"])
    activate(*case.project, [updated])
    assert case.read()["validity_status"] == "stale"
    result = _preview(case)
    assert result.get("recovery") and result["explanation"] == case.summary


def test_exact_reattachment_cannot_ignore_expired_parent(migrate):
    case = migrate(_OLD_CHAPTER, _OLD_CHAPTER.replace("# 手册", "# 手册\n\n本节已作废。"))
    assert not case.migration["reattached"]
    assert case.read()["validity_status"] == "stale" and not case.calls


@pytest.mark.parametrize(("old", "new"), [(_OLD_CHAPTER, _NEW_CHAPTER), (_BEFORE, _AFTER)])
def test_maintenance_remembers_explicit_gap_without_forwarding_recovered_draft(migrate, old, new):
    case = migrate(old, new)
    preview = _preview(case)
    case.engine.confirm_reassociations(case.actor, case.pid, [preview["preview_id"]])
    after = case.read()

    def explain(*, refresh=False, caption="借阅"):
        form = ExplanationInput(analysis_set_id=case.aid, package_id=after["package_id"], target=after["target"],
                                refresh=refresh, context={"scope": "control", "section_title": caption})
        form._maintenance_usage = []
        engine = InteractiveAssistant(case.engine.service)
        return engine.run(case.actor, case.pid, form, persist_bound=True)

    assert not explain()["sections"]
    with pytest.raises(DomainError) as error:
        explain()
    assert error.value.code == "VKS_LECTURE_EVIDENCE_GAP"
    assert len(case.calls) == 2 and len(_usage(case)) == 2
    assert not explain(refresh=True)["sections"]
    assert not explain(caption="借阅条件")["sections"]
    assert len(case.calls) == 4 and len(_usage(case)) == 4
    assert case.read()["point_revision_id"] == after["point_revision_id"]
    assert "旧稿专属标记" not in str(case.calls)


def test_marked_parent_review_keeps_split_sources_and_original_draft_on_confirmation(migrate):
    navigation = "| 类型 | 规则 |\n| --- | --- |\n" + "\n".join(
        f"| 读者{i} | [借还规则{i}](#rules{i}) |" for i in range(24)
    )
    case = migrate(_BEFORE, _AFTER.replace("# 手册\n", "# 手册\n\n" + navigation + "\n"))
    preview = _preview(case)
    assert preview["recovery"] and preview["explanation"] == case.summary
    assert len(case.calls) == 1
    wire = case.calls[0]
    group, = wire["groups"]
    parent, = group["parents"]
    parts = wire["chapters"][str(parent)]
    assert not wire["changes"] and [p for p in parts if isinstance(p, dict)] == [{"新增": navigation}]
    assert len(group["members"]) == 3 and "旧稿专属标记" not in str(wire)
    case.engine.confirm_reassociations(case.actor, case.pid, [preview["preview_id"]])
    after = case.read()
    assert after["summary"] == case.summary and after["validity_status"] == "valid"
    assert after["citation_groups"] == [[r["revision_id"] for r in after["sections"]]]
    assert len(case.calls) == 1 and _usage(case) == [("succeeded", 113, 21)]


@pytest.mark.parametrize("at_start", [True, False])
def test_only_an_independent_note_can_supplement_an_intact_chapter(migrate, at_start):
    note = "**阅读提示**：先看借阅记录。"
    old = _OLD_CHAPTER + "\n\n" + "这里按编号查询借书记录。" * 12
    head, text = old.replace("1. 借书", "借书").rsplit("## 借书\n\n")
    amended = note + "\n\n" + text if at_start else text + "\n\n" + note
    case = migrate(old, head + "## 借书\n\n" + amended)
    result = _preview(case)
    assert result.get("recovery")
    assert note in str(case.calls[0]) and "按证登记。" in str(case.calls[0])
    case.engine.confirm_reassociations(case.actor, case.pid, [result["preview_id"]])
    assert case.read()["summary"] == case.summary


@pytest.mark.parametrize("note", [
    "温馨提示**：每人最多借 1 本。", "特别提示**：未缴费者不能借阅。", "阅读说明**：只对教师开放。",
    "按证登记**：已作废。", "阅读提示**：&#x7981;止借阅。", "阅读提示**：先看借阅记录。\n\n**例外**：禁止还书。",
])
def test_added_rule_is_not_a_reading_hint(migrate, note):
    before = _OLD_CHAPTER + "\n\n" + "这里按编号查询借书记录。" * 12
    after = before.replace("1. 借书", "借书") + "\n\n**" + note
    case = migrate(before, after)
    try:
        candidate = _candidate(case)
    except DomainError as exc:
        assert exc.details.get("reason_code") == "source_changed"
    else:
        assert candidate is None
    assert case.read()["validity_status"] == "stale" and not case.calls


def test_revoked_evidence_cannot_be_quoted_from_a_negative_review(migrate, monkeypatch):
    case = migrate()
    point = case.read()["point_revision_id"]

    def refuse(config, body):
        with case.engine.service.db() as s:
            edge = s.scalar(select(Relation).where(
                Relation.from_revision_id == point, Relation.relation_type == "supported_by_section",
            ))
            edge.excluded = True
        review = {"results": [{"position": 1, "scope": "conflict", "quote": "按证登记。"}]}
        return response_for(review, config["protocol"], (113, 21), [])

    monkeypatch.setattr(ai_gateway, "request_model", refuse)
    with pytest.raises(DomainError) as error:
        _preview(case)
    assert "rule_gap" not in error.value.details
    assert "按证登记" not in str(error.value.details)
    assert _usage(case) == [("succeeded", 113, 21)]


_SEQUENCE = """## 借阅流转

```mermaid
sequenceDiagram
    participant A as 读者
    participant B as 图书馆
    A->>B: 出示借书证
    alt 有库存
        B->>A: 登记借阅
    else 无库存
        B->>A: 排队
    end
```

<a id="next"></a>"""


def test_unchanged_sequence_is_copy_only_not_citable_prose(migrate):
    from vks_api.association_grounding import SourceSlot

    case = migrate(_OLD_CHAPTER + "\n\n" + _SEQUENCE, _NEW_CHAPTER + "\n\n" + _SEQUENCE, companion="借阅流转")
    assert case.read()["validity_status"] == "stale"
    assert not SourceSlot.read({"revision_id": "id", "name": "借阅流转", "content": _SEQUENCE}).blocks
    with pytest.raises(DomainError, match="原关联") as error:
        _preview(case, case.request().model_copy(update={"instruction": "改写"}))
    assert error.value.details["reason_code"] == "source_invalid" and not case.calls
    preview = _preview(case)
    assert preview["recovery"] and preview["explanation"] == case.summary
    assert "A->>B: 出示借书证" in str(case.calls)
    case.engine.confirm_reassociations(case.actor, case.pid, [preview["preview_id"]])
    saved = case.read()
    assert saved["validity_status"] == "valid" and saved["summary"] == case.summary
    assert saved["citation_groups"] == [[r["revision_id"]] for r in saved["sections"]]
    assert saved["sections"][1]["name"] == "借阅流转"


def test_edited_sequence_cannot_be_recovered_as_a_copy(migrate):
    old = "# 手册\n\n" + _SEQUENCE
    case = migrate(old, old.replace("有库存", "无库存"), name="借阅流转")
    with pytest.raises(DomainError):
        _preview(case)
    assert case.read()["validity_status"] == "stale" and not case.calls


_RULE = "按原申请绑定的用户办理"
_CONDITION = "用户编号为空时"
_FAILURE = "候选为空会导致办理失败，请核对申请"
_TEXT = f"# 手册\n\n## 借书\n\n{_RULE}。{_CONDITION}，按项目查找候选人。{_FAILURE}。"
_NOTE = "**找不到用户时**，如果原申请的用户编号为空，查找后仍无人可用，系统会返回错误。核对原申请。不能用其他用户代替。"


@pytest.mark.parametrize("change", ["", "wrong_rule", "missing", "conflict", "wrong_condition", "wrong_failure"])
def test_failure_diagnostic_requires_independent_same_scope_quotes(migrate, monkeypatch, change):
    case = migrate(_TEXT, _TEXT + "\n\n" + _NOTE, name="借书")

    def respond(config, body):
        wire = json.loads(body.get("messages", body.get("input"))[1]["content"])
        assert _NOTE in str(wire) and "旧稿专属标记" not in str(wire)
        check = {"position": 1, "condition": _CONDITION, "rule": _RULE, "failure": _FAILURE, "impact": "existing_failure"}
        if change.startswith("wrong_"):
            check[change.removeprefix("wrong_")] = _NOTE
        if change == "conflict":
            check["impact"] = "changed"
        answer = {"results": [{"position": 1, "scope": "preserved", "quote": ""}],
                  "failure_checks": [] if change == "missing" else [check]}
        return response_for(answer, config["protocol"], (113, 21), [])

    monkeypatch.setattr(ai_gateway, "request_model", respond)
    if change:
        with pytest.raises(DomainError) as error:
            _preview(case)
        assert error.value.details["reason_code"] == "SCOPE_MISMATCH"
        assert case.read()["validity_status"] == "stale"
    else:
        preview = _preview(case)
        assert preview["recovery"]
        case.engine.confirm_reassociations(case.actor, case.pid, [preview["preview_id"]])
        assert case.read()["validity_status"] == "valid"
    assert case.read()["summary"] == case.summary


@pytest.mark.parametrize("change", [
    "different-user", "new-threshold", "new-instruction", "different-condition", "change-of-rule", "hidden",
    "prefix", "duplicate", "no-failure", "no-condition", "missing-rule", "new-authorization", "changed-body",
    "negated-outcome", "positive-lookup", "new-obligation",
])
def test_diagnostic_is_never_a_license_to_replace_a_rule(change):
    from vks_api.association_recovery import _failure_note

    text = _TEXT
    note = _NOTE
    if change == "different-user":
        note = note.replace("原申请", "原订单")
    elif change == "new-threshold":
        note += "核对至少 6 项。"
    elif change == "new-instruction":
        note += "重新办理。"
    elif change == "different-condition":
        note = note.replace("编号为空", "编号不为空")
    elif change == "change-of-rule":
        note += "检查后改用默认用户。"
    elif change == "hidden":
        note += "检查账号&#x3002;"
    elif change == "duplicate":
        text += "\n\n" + _FAILURE + "。"
    elif change == "no-failure":
        text = text.replace(_FAILURE, "执行后结束")
    elif change == "no-condition":
        text = text.replace(_CONDITION, "未查询到数据时")
    elif change == "missing-rule":
        text = text.replace(_RULE, "如有问题请核实")
    elif change == "negated-outcome":
        note = note.replace("系统会", "系统不会")
    elif change == "positive-lookup":
        note = note.replace("仍无人可用", "已有人可用")
    elif change == "new-obligation":
        note += "核对后须撤销原申请。"
    elif change == "new-authorization":
        note += "检查后允许替换。"
    current = text + "\n\n" + note
    if change == "prefix":
        current = note + "\n\n" + text
    if change == "changed-body":
        current = current.replace(_RULE, "不" + _RULE)
    assert not _failure_note({"name": "借书", "content": text}, {"name": "借书", "content": current}, note)


@pytest.mark.parametrize("change", [
    "ordinary_code", "unknown", "missing_end", "directive", "dangling", "moved", "html", "empty", "other",
])
def test_diagram_recovery_rejects_non_sequences_and_different_owners(change):
    from vks_api.association_navigation import unchanged_sequence

    text = {
        "ordinary_code": _SEQUENCE.replace("mermaid", "python"),
        "unknown": _SEQUENCE.replace("sequenceDiagram", "graph LR"),
        "missing_end": _SEQUENCE.replace("    end", ""),
        "directive": _SEQUENCE.replace("    end", "    %%{init: {}}%%\n    end"),
        "dangling": _SEQUENCE.replace("A->>B", "A->>C"),
        "html": _SEQUENCE.replace("排队", "<a>排队</a>"),
        "empty": "## 借阅流转\n\n```mermaid\nsequenceDiagram\n```",
    }.get(change, _SEQUENCE)
    item = {"content": text, "name": "借阅流转"}
    prior = SimpleNamespace(**item, entity_id="a", metadata_json={"heading_path": ["手册", "借阅流转"]})
    current = SimpleNamespace(**vars(prior))
    if change == "moved":
        current.metadata_json = {"heading_path": ["禁用", "借阅流转"]}
    elif change == "other":
        current.entity_id = "b"
    assert not unchanged_sequence(prior, current, item)


@pytest.mark.parametrize("lecture_index", [0, 1])
def test_lecture_carry_requires_unchanged_chosen_source_and_preserves_own_numbering(migrate, lecture_index):
    from vks_api.explanation_batches import assess_explanations, binding_reference, readable_capabilities
    from vks_api.models import Artifact

    companion = "\n\n## 借阅补充\n\n登记借阅凭证。"
    old = _OLD_CHAPTER + "\n\n" + "这里按编号查询借书记录。" * 12
    updated = old + "\n\n**阅读提示**：先看借阅记录。"
    case = migrate(old + companion, updated + companion, companion="借阅补充", lecture_index=lecture_index)
    preview = _preview(case)
    assert preview["recovery"]
    case.engine.confirm_reassociations(case.actor, case.pid, [preview["preview_id"]])
    ref = binding_reference(case.read())
    service = case.engine.service
    with service.db() as s:
        caps = readable_capabilities(service, s, case.actor, case.pid)
        lecture = assess_explanations(service, s, case.pid, [ref], caps).get(ref["id"])
        artifacts = list(s.scalars(select(Artifact).where(Artifact.project_id == case.pid,
                              Artifact.relative_path.startswith("prototype-explanations/")).order_by(Artifact.created_at)))
        if lecture_index == 0:  # The chosen chapter gained a note. Keep history, require a fresh assessment.
            assert not lecture and len(artifacts) == 1
            return
        assert lecture and lecture.status == "reusable"
        assert lecture.original == {"explanation": "借阅核对原件。[1]", "section_ids": [ref["section_ids"][1]],
                                     "unknowns": ["未说明后续步骤"], "confidence": .94}
        assert len(artifacts) == 2 and artifacts[1].metadata_json["original_artifact_id"] == artifacts[0].id


def test_lecture_rejects_dynamic_embed_even_with_unchanged_revision():
    from vks_api.association_lectures import _compatible_source

    service = SimpleNamespace(_visible_revision=lambda *args: True)
    section = SimpleNamespace(project_id="p", metadata_json={}, content="![[another.md]]")
    session = SimpleNamespace(get=lambda *args: section)
    assert not _compatible_source(service, session, "actor", "p", "same", "same", cited=True)


@pytest.mark.parametrize("branch,accepted", [
    ("opt 证件有效\nA->>B: 登记\nNote over A,B: 返回日期\nend", True),
    ("opt 证件有效\nNote over A,B: 登记\nend", False),
    ("opt 证件有效\nA->>B: 登记\nelse 其他\nB->>A: 拒绝\nend", False),
    ("Note over A,C: 未知参与人", False),
    ("Note over B: <script>", False),
])
def test_opaque_optional_sequence(branch, accepted):
    from vks_api.association_navigation import unchanged_sequence

    text = _SEQUENCE.replace("alt 有库存", branch + "\nalt 有库存")
    item = {"content": text, "name": "借阅流转"}
    prior = SimpleNamespace(**item, entity_id="a", metadata_json={})
    assert unchanged_sequence(prior, prior, item) is accepted
