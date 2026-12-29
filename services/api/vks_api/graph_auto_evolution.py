"""Apply evidence-backed changes through the versioned graph writer."""

import os
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import PurePosixPath
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import Depends, Header, Request
from pydantic import Field, TypeAdapter, ValidationError
from sqlalchemy import String, cast, func, or_, select

from .owner_snapshot import graph_snapshot as graph_read_snapshot
from .business_graph_contracts import BusinessGraphInput, GraphDigest, GraphKey, GraphRecord, GraphScenarioResult
from .business_graphs import BusinessGraphProjection, BusinessGraphService, graph_gap_key, graph_snapshot, missing
from .graph_reading import bulk_source, focused_table
from .graph_evolution_basis import frozen_selection, load_graph_basis
from .graph_evolution_contracts import (
    EvolutionChange,
    FactRevisionRef,
    GraphChange,
    GraphChangeGroup,
    GraphEvidenceRepairChange,
    GraphEvolutionApply,
    GraphEvolutionPreviewInput,
    GraphImpactChange,
    Passage,
)
from .graph_evolution_discovery import GraphDiscoveries, passaged, terms
from .graph_evolution_extraction import HANDOFF, SPECIFIC
from .graph_evolution_models import (
    GraphEvolutionChapter,
    GraphEvolutionFactRevision,
    GraphEvolutionProposal,
    GraphEvolutionRun,
)
from .graph_evolution_projection import EFFECT_VALUES, EffectIndex, effect_value, evidence_for, group_id
from .graph_evolution_repairs import inspect_citations, unique_passage
from .graph_evolution_runs import JOB_KIND, ScanWorker, work_rows
from .graph_evolution_scan_contracts import MAX_GRAPH_SCAN_KEYS, GraphAssertion, GraphRunInput
from .graph_evolution_schedule import _snapshot
from .graph_scan_metrics import scan_stage
from .graph_outcomes import OutcomeSources, existing_outcomes, matches_effect
from .graph_proofs import _gap_passage
from .graph_scenario_discovery import ScenarioSources, related_changes, scene_writes
from .graph_source_text import at_metadata_line, informative, routing
from .jobs import current_actor, job_timing
from .models import Entity, Job, Release, Revision, now, uid
from .prototype_contracts import PrototypeEnvelope
from .reading import chunks
from .service import Actor, DomainError, canonical, sha
from .versioning.models import GRAPH_SOURCE_RELEASE_PREFIX, ProjectCommit, ProjectHead, RetentionRoot
from .versioning.state_tree import StateTree

MAX_REVIEW = 100
CONDITION = re.compile(
    r"^(?P<condition>[^，,。；;]{2,75}?(?:(?:通过|成功|失败|超时|驳回)(?:时|后)|时|后|驳回))"
    r"\s*[，,：:]?\s*(?P<body>[^。！？]+)"
)
NEXT_STEP = re.compile(r"^(?:(?:随后|然后|再|则)?(?:转入|进入|转到|执行|启动|发起)|随后|然后|再|则)(?P<label>[^，,。！？；;]{2,44})")
EXCEPTION = re.compile(r"驳回|失败|超时|异常|回查|复核|重试|空响应")
EFFECT = re.compile(r"(?:将|把)?(?P<entity>[\w]{2,34}?(?:记录|申请|订单|账单|单据|账户|工单))的?(?P<field>状态|标记|结果)?\s*(?:由|从)(?P<before>[^，,。\s]{2,25}?)(?:更新为|改为|变为|转为|到|至)(?P<after>[^，,。！？；;\s]{2,25})")
SIMPLE_EFFECT = re.compile(r"(新增|创建|生成|写入|更新|回写|删除|移除)(?:了|一条|一笔|新的)?(?P<entity>[\w]{2,34}?(?:记录|申请|订单|账单|单据|账户|工单))")
TIME = re.compile(r"T[+＋]\d+(?:日|天)?|\d+(?:个工作日|小时|分钟|秒)内|当日|次日|实时|立即|每日|每月|提交后|审核通过后|审批通过后|退款成功后|退款完成后")
HIGH_RISK = re.compile(r"(?:金额|比例|权限|审批人|审核人|主路径|支付方式).{0,16}(?:改为|改成|调整|替换|取消|删除|变更)|(?:取消|无需|不再|跳过|绕过|删除).{0,10}(?:审批|审核|核销|退款步骤)|(?:删除|移除).{0,16}(?:节点|流程)")
AUTOMATIC_FOLLOWUP = re.compile(r"^(?:由系统|系统)?(?P<label>自动(?:重试|回查|查询|复核)[^，,。！？；;]{0,39})")
STEP_KEYS = re.compile(r"[a-z][a-z0-9_-]{2,95}", re.ASCII)
ORDERED_LIST_PREFIX = re.compile(r"^[0-9]{1,9}[.)][ \t]+")
EFFECT_ACTOR = re.compile(r"^(?:(?:则|随后)\s*)?(?:(?:由)?系统\s*)?")
EFFECT_CONTEXT = ("的", "核对", "查看", "查询", "确认", "判断", "检查", "读取", "获取", "例如", "比如", "假设", "如果", "是否")
EFFECT_REVIEW = "资料未明确说明该步骤如何改变此数据，请核对操作、结果和适用条件。"


class AutomaticPreview(GraphEvolutionPreviewInput):
    changes: list[EvolutionChange] = Field(min_length=1)


class AutomaticApply(GraphEvolutionApply):
    group_ids: list[str] = Field(min_length=1)


class AutoInput(GraphRecord):
    analysis_set_id: UUID
    graph_keys: list[GraphKey] = Field(default_factory=list, max_length=MAX_GRAPH_SCAN_KEYS)
    source: Literal["reassess", "supplement"] = "reassess"
    source_release_id: UUID | None = None
    preview: bool = False
    analyze_only: bool = False


class AutoUpdate(GraphRecord):
    graph_key: GraphKey
    scene_key: GraphKey | None = None
    step_key: GraphKey | None = None
    revision_id: UUID
    commit_id: UUID
    steps: int
    new_steps: int
    new_scenarios: int = 0
    branches: int
    rules: int
    effects: int
    relations: int
    resolved_gaps: list[str]


class AutoGraphPreview(GraphRecord):
    id: UUID
    graph_key: GraphKey
    change_count: int
    can_save: bool
    review_citations: bool = False
    blocked_reason: str | None = Field(default=None, exclude_if=lambda value: value is None)


class ScenarioCoverage(GraphRecord):
    label: str
    state: Literal["covered", "partial", "missing"]
    ready: bool
    reason: str
    steps: int = 0


class CitationContext(GraphRecord):
    action: Literal["context", "summary", "withdraw", "page"]
    affected: list[str]
    title: str
    quote: str
    before: str
    after: str


class AutoGraphPreviewScenes(GraphRecord):
    title: str
    release_id: UUID
    scenes: list[GraphScenarioResult]
    coverage: list[ScenarioCoverage] = Field(default_factory=list)
    citations: list[CitationContext] = Field(default_factory=list)
    resolved_gaps: list[str]


class AutoGraphPreviewDetail(AutoGraphPreviewScenes):
    groups: list[GraphChangeGroup]


class PreviewChangeTarget(GraphRecord):
    kind: str
    scenario_key: GraphKey | None = Field(default=None, exclude_if=lambda value: value is None)
    step_key: GraphKey | None = Field(default=None, exclude_if=lambda value: value is None)


class PreviewChangeSummary(GraphRecord):
    step_label: str
    document_label: str
    section_label: str
    change: PreviewChangeTarget
    before: str | None = Field(default=None, exclude_if=lambda value: value is None)
    after: str | None = Field(default=None, exclude_if=lambda value: value is None)


class AutoGraphPreviewSummary(AutoGraphPreviewScenes):
    groups: list[PreviewChangeSummary]


class AutoSavePreviews(GraphRecord):
    preview_ids: list[UUID] = Field(min_length=1, max_length=512)
    reviewed_preview_ids: list[UUID] = Field(default_factory=list, max_length=512)


class AutoGapFinding(GraphRecord):
    id: GraphDigest
    kind: str
    scenario_key: GraphKey
    step_label: str
    summary: str
    evidence: Passage
    document_label: str
    section_label: str
    gap_keys: list[GraphDigest]
    depends_on: list[GraphDigest]
    review_reason: str | None


class AutoGapFindings(GraphRecord):
    graph_key: GraphKey
    release_id: UUID
    can_generate: bool
    findings: list[AutoGapFinding]


class AutoGapSelection(GraphRecord):
    graph_key: GraphKey
    finding_ids: list[GraphDigest] = Field(min_length=1, max_length=10000)


class AutoGeneratePreviews(GraphRecord):
    selections: list[AutoGapSelection] = Field(min_length=1, max_length=512)


class AutoReview(GraphRecord):
    graph_key: GraphKey | None = None
    kind: Literal["conflict", "unmatched", "risk", "evidence", "limit", "failed"]
    message: str
    quotes: list[str] = Field(default_factory=list)
    choice_id: str | None = None
    choices: list[str] = Field(default_factory=list)


class AutoProgress(GraphRecord):
    total: int = Field(ge=0)
    processed: int = Field(ge=0)
    failed: int = Field(ge=0)


class AutoTiming(GraphRecord):
    started_at: str | None = None
    updated_at: str
    baseline: int = Field(ge=0)


class AutoWriteProgress(AutoProgress):
    timing: AutoTiming


class AutoStatus(GraphRecord):
    id: UUID
    state: Literal["queued", "analyzing", "updating", "analysis_ready", "preview_ready", "applied", "partial", "no_change",
                   "needs_attention", "failed", "cancelled"]
    updates: list[AutoUpdate] = Field(default_factory=list)
    previews: list[AutoGraphPreview] = Field(default_factory=list)
    preview: bool = False
    analyze_only: bool = False
    review: list[AutoReview] = Field(default_factory=list)
    graph_keys: list[GraphKey] = Field(default_factory=list)
    progress: AutoProgress | None = None
    write_progress: AutoWriteProgress | None = None
    timing: AutoTiming | None = None
    error: str | None = None


class AutoDecision(GraphRecord):
    choice_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    option: str = Field(pattern=r"^[0-9a-f]{64}$")


def queue(service, s, actor, pid, aid, *, source, key, graph_keys=(), source_release_id=None, revision_ids=(),
          decision=None, preview=False, analyze_only=False):
    from .graph_evolution_runs import require_run_enabled
    from .versioning.commits import working_analysis

    require_run_enabled()
    service.require(s, actor, pid, "knowledge:edit")
    if preview and source != "reassess":
        raise DomainError("VKS_INVALID_INPUT", "手动分析支持生成图谱预览", 422)
    if analyze_only and (preview or source != "reassess"):
        raise DomainError("VKS_INVALID_INPUT", "缺口分析与图谱预览需分别发起", 422)
    analysis = working_analysis(s, pid)
    if not analysis or analysis.id != aid:
        raise missing()
    if source_release_id and not s.scalar(select(Release.id).where(
        Release.project_id == pid, Release.id == str(source_release_id),
    )):
        raise missing()
    graph_keys = sorted(set(graph_keys))
    form = {"analysis_set_id": aid, "auto_graph": {
        "source": source, "graph_keys": graph_keys, "source_release_id": str(source_release_id) if source_release_id else None,
        "decision": decision, "revision_ids": sorted({str(value) for value in revision_ids}),
    }}
    if preview:
        form["auto_graph"]["preview"] = True
    if analyze_only:
        form["auto_graph"]["analyze_only"] = True

    relation = "reused"

    def enqueue():
        nonlocal relation
        pending = {**form["auto_graph"], "selection_version": analysis.selection_version}
        if source == "documents" or (source == "supplement" and not source_release_id and not graph_keys):
            documents = select(Job).where(
                Job.project_id == pid, Job.created_by == actor.id, Job.kind == JOB_KIND,
                Job.input_json["auto_graph"]["source"].as_string() == "documents",
                Job.input_json["analysis_set_id"].as_string() == aid,
            ).order_by(Job.created_at.desc(), Job.id.desc()).limit(1)
            if source == "documents":
                job = s.scalar(documents.where(Job.state == "queued", Job.cancel_requested.is_(False)).with_for_update())
                if job:
                    prior = job.input_json["auto_graph"]
                    pending["revision_ids"] = sorted(set(prior.get("revision_ids", ())) | set(pending["revision_ids"]))
                    relation = "coalesced"
                    job.input_json = {**job.input_json, "auto_graph": pending}
                    return {"id": job.id}
            elif job := s.scalar(documents.where(
                Job.state.in_(("queued", "running", "succeeded")),
                Job.input_json["auto_graph"]["selection_version"].as_integer() == analysis.selection_version,
            )):
                return {"id": job.id}
        # The document command can finish its sync receipt while graph analysis runs independently.
        relation = "scheduled"
        job = service._new_job(s, actor, pid, JOB_KIND, {**form, "auto_graph": pending}, linked_to_sync=False)
        return {"id": job.id}

    from .integration_sync import record

    job_id = service.idem(s, actor, pid, "graph.auto.queue", key, form, enqueue)["id"]
    # Observation only. Never include the scan in jobs that gate sync completion.
    if not preview and not analyze_only:
        record(s, pid, "graph_scan", job_id, role=relation)
    return job_id


def queue_document_change(service, s, actor, analysis, revision_ids):
    """Add only a durable dispatch record to the document transaction."""
    if os.getenv("VKS_GRAPH_EVOLUTION_RUNS", "1") == "0" or not service._can(s, actor, analysis.project_id, "knowledge:edit"):
        return
    from .materials import StudioWorkspace
    from .versioning.graphs import graph_read_root, graph_workspace
    from .versioning.models import GraphSelection

    pid = analysis.project_id
    workspace = s.get(StudioWorkspace, pid)
    if not workspace or workspace.analysis_set_id != analysis.id:
        return
    exists_key = ("graph.auto.enabled", pid, analysis.id)
    if exists_key not in s.info:
        directory = BusinessGraphService(service).directory
        root = graph_read_root(s, pid, None, analysis.id)
        s.info[exists_key] = bool(graph_workspace(StateTree(service.objects, s), pid, root) or (
            (directory / "projects" / f"{pid}.json").is_file()
            or s.scalar(select(GraphSelection.graph_key).where(GraphSelection.project_id == pid).limit(1))
        ))
    if not s.info[exists_key]:
        return
    key = sha(canonical([analysis.id, "documents", analysis.selection_version, revision_ids]))
    queue(service, s, actor, pid, analysis.id, source="documents", key=key, revision_ids=revision_ids)


def _terms(value):
    return terms(value.replace("审核", "审批").replace("驳回", "拒绝"))


def _matching_rows(targets, menus):
    return [(target, step | _terms(target.step_label), scope | _terms(target.graph_title),
             (menus[target.graph_key].menu.label, _terms(target.step_label)))
            for target, step, scope, _ in targets]


def _rank(index, assertion, context_name, *, words=None, explicit=None):
    from .graph_source_text import non_fact, statements

    if non_fact(assertion.quote) or not any(statements(assertion.quote)):
        return None
    # Never combine a menu, object and operation from unrelated table rows.
    # Row-level facts are matched separately. Explicit targets may keep a citation.
    bulk = bulk_source(assertion.quote)
    quote = assertion.quote.replace("审核", "审批")
    exclusive = re.search(r"(?:仅|只)(?:适用|用于|限于)于?([^，。；;]+)", quote)
    words = _terms(assertion.quote) if words is None else words
    explicit = set(STEP_KEYS.findall(assertion.quote)) if explicit is None else explicit
    context = words | _terms(f"{context_name} {assertion.subject or ''}")
    best = None
    best_key = None
    best_score = runner_up = 0
    text = context_name + " " + quote
    for target, step, scope, anchors in index:
        key_match = target.step_key in explicit
        if not key_match and bulk and not focused_table(assertion.quote, target.step_label):
            continue
        if exclusive and not key_match:
            # A document title cannot override the explicit scope of a rule.
            scope_text = exclusive[1]
            if not any(len(term) >= 2 and term in scope_text for term in (
                anchors[0], target.step_label, target.scenario_label, target.graph_key,
            )):
                continue
        label = target.step_label.replace("审核", "审批")
        exact = len(label) >= 3 and label in quote
        # All steps in a discovered workflow can cite one complete sequence
        # diagram. Shared words from that evidence must not attract unrelated facts.
        if target.scenario_key.startswith("scenario-") and not key_match and not (
            exact and target.scenario_label in context_name + quote
        ):
            continue
        if not key_match and not exact:
            # A shared business word in a long description (or a diagram) is
            # insufficient to attribute unrelated project-wide material.
            menu, action = anchors
            if not (len(menu) >= 2 and menu in text or target.graph_key in explicit
                    or len(target.scenario_label) >= 3 and target.scenario_label in text):
                continue
            # Tables can describe many workflows. Require several terms of
            # the actual step, not just a generic noun in a shared context.
            if len(action & words) < min(len(action), 3 if "|" in quote else 2) or not action:
                continue
        local = len(step & words)
        scoped = len(scope & context)
        if not (key_match or exact or local >= 2 or local == 1 and scoped >= 2):
            continue
        score = int(key_match) * 40 + int(exact) * 12 + local * 3 + min(scoped, 6)
        key = target.graph_key, target.scenario_key, target.step_key
        if score > best_score:
            if key != best_key:
                runner_up = best_score
            best, best_key, best_score = target, key, score
        elif key != best_key:
            runner_up = max(runner_up, score)
    return best if best_score >= 5 and best_score - runner_up >= 2 else None


def _branch_condition(text):
    return ORDERED_LIST_PREFIX.sub("", text.strip(), count=1)


def _effect_clause(quote):
    text = _branch_condition(quote.removeprefix("- ").removeprefix("* "))
    matched = CONDITION.match(text)
    body = matched["body"].strip() if matched else text
    body = EFFECT_ACTOR.sub("", body, count=1)
    if prefix := TIME.match(body):
        body = body[prefix.end():].lstrip(" ，,：:")
    return matched, body


def _effect_needs_review(change, step):
    quote = change.source.quote
    label = step.label.replace("审核", "审批")
    mentions_step = (
        step.key in STEP_KEYS.findall(quote)
        or len(label) >= 3 and label in quote.replace("审核", "审批")
    )
    matched, clause = _effect_clause(quote)
    explicit = EFFECT.match(clause)
    direct = SIMPLE_EFFECT.match(clause) if not explicit else None
    if (not mentions_step or change.label.startswith(EFFECT_CONTEXT) or re.search(r"[？?]", quote)
            or change.condition and (not matched or change.condition != matched["condition"])):
        return True
    if explicit:
        return (explicit["entity"], explicit["field"], explicit["before"], explicit["after"]) != (
            change.label, change.field, change.before, change.after,
        )
    return not (direct and direct["entity"] == change.label
                and change.operation in ("create", "delete")
                and re.match(r"^[。；;]*$", clause[direct.end():].strip()))


def _require_current_effects(graph, groups):
    from .graph_evolution_projection import project

    parents = [group for group in groups if group.change.kind == "scenario"]
    if parents:
        graph = project(graph, parents)
    steps = {step.key: step for step in graph.steps}
    for group in groups:
        change = group.change
        if change.kind == "effect":
            step = steps.get(change.step_key)
            if step and any(parent.id in group.depends_on and parent.published_scenario_key == change.scenario_key
                            for parent in parents) and (change.label, change.operation) in scene_writes(step):
                continue
            if not step or (_effect_needs_review(change, step) and not matches_effect(change)):
                raise DomainError("VKS_STATE_CONFLICT", "数据变化需要重新分析，" + EFFECT_REVIEW, 409)


def _structured(assertion, target, source, index):
    quote = source.quote
    from .graph_source_text import non_fact

    if non_fact(quote) or not informative(quote) or any(routing(line) for line in quote.splitlines()):
        return None
    common = {"source": source, "step_key": target.step_key, "scenario_key": target.scenario_key}
    if bulk_source(quote):
        if focused_table(quote, target.step_label):
            return GraphChange(kind="rule", knowledge_kind="rule", condition=assertion.condition, **common)
        return GraphChange(kind="evidence", **common)
    matched, effect_text = _effect_clause(quote)
    condition = assertion.condition or (matched["condition"] if matched else None)
    body = matched["body"] if matched else quote
    timing = assertion.applicable_time or (match[0] if (match := TIME.search(quote)) else None)
    effect = EFFECT.search(effect_text)
    simple = SIMPLE_EFFECT.search(effect_text) if not effect else None
    if effect or simple:
        if effect:
            return GraphChange(kind="effect", condition=condition, timing=timing, operation="update",
                               label=effect["entity"], field=effect["field"], before=effect["before"], after=effect["after"], **common)
        action = simple[1]
        operation = {"新增": "create", "创建": "create", "生成": "create", "删除": "delete", "移除": "delete"}.get(action, "update")
        return GraphChange(kind="effect", condition=condition, timing=timing, operation=operation,
                           label=simple["entity"], after=simple[0] if operation in ("create", "delete") else None, **common)
    if handoff := HANDOFF.search(quote):
        downstream = quote[handoff.end():]
        matches = {(other.graph_key, other.scenario_key, other.graph_title) for other, _, _, _ in index
                   if other.graph_key != target.graph_key and len(other.graph_title) > 2 and other.graph_title in downstream}
        if len(matches) != 1:
            return None
        graph, scene, title = matches.pop()
        return GraphImpactChange(kind="impact", **common, impact={
            "kind": "handoff", "label": title, "condition": condition, "timing": timing,
            "target_graph_key": graph, "target_scenario_key": scene,
        })
    following = NEXT_STEP.match(body.strip()) if condition else None
    if following and not following["label"].startswith(("不", "无需", "禁止", "必须", "应当")):
        return GraphChange(kind="branch", label=following["label"], condition=_branch_condition(condition), terminates=True, **common)
    failure = AUTOMATIC_FOLLOWUP.match(body.strip()) if condition and EXCEPTION.search(condition) else None
    if failure:
        return GraphChange(kind="branch", label=failure["label"], condition=_branch_condition(condition), terminates=True, **common)
    kind = (
        "idempotency" if re.search(r"重复|幂等|同一笔", quote) else
        "permission" if re.search(r"权限|角色|经办人", quote) else
        "input" if re.search(r"输入|传入", quote) else
        "output" if re.search(r"输出|返回", quote) else
        "purpose" if re.search(r"用于|目的是", quote) else
        "exception" if EXCEPTION.search(quote) else
        "precondition" if re.search(r"仅|前置|之前|才可|才能", quote) else "rule"
    )
    return GraphChange(kind="rule", knowledge_kind=kind, condition=condition, **common)


def _same_change(base, change, effects):
    if change.kind == "evidence_repair":
        if change.action == "withdraw":
            return all(ref.key != change.evidence_key for ref in base.evidence)
        return any(ref.key == change.evidence_key and ref.claim == change.source.quote and
                   ref.section_revision_id == change.source.section_revision_id and
                   ref.document_revision_id == change.source.document_revision_id for ref in base.evidence)
    if change.kind == "scenario":
        from .graph_evolution_projection import scenario_key

        identity = scenario_key(base.graph_key, change.scene)
        scene = next((row for row in base.scenarios if row.key == identity), None)
        if not scene:
            return False
        steps = {row.key: row for row in base.steps}
        return len(scene.step_keys) == len(change.scene.steps) and all(
            steps[key].label == item.label and steps[key].action == (item.source or change.source).quote
            for key, item in zip(scene.step_keys, change.scene.steps, strict=True)
        )
    step = next(row for row in base.steps if row.key == change.step_key)
    if change.kind == "evidence":
        return any(effects.sources[key].claim == change.source.quote for key in step.evidence_keys)
    if change.kind == "rule":
        return any(entry.kind == change.knowledge_kind and entry.text == change.source.quote
                   and entry.condition == change.condition for entry in step.knowledge) or change.source.quote in step.action.splitlines()
    if change.kind == "branch":
        scene = next(row for row in base.scenarios if row.key == change.scenario_key)
        return any(row.key in scene.transition_keys and row.from_step == step.key
                   and (_branch_condition(row.condition), row.outcome) == (change.condition, change.label)
                   and any(effects.sources[key].claim == change.source.quote for key in row.evidence_keys)
                   for row in base.transitions)
    if change.kind == "impact":
        return any(row.target_graph_key == change.impact.target_graph_key
                   and row.target_scenario_key == change.impact.target_scenario_key
                   and any(effects.sources[key].claim == change.source.quote for key in row.evidence_keys) for row in base.impacts)
    refs = effects.by_passage.get((change.source.document_revision_id, change.source.section_revision_id, change.source.quote))
    return bool(refs) and any(refs.intersection(row.evidence_keys)
               and all(not (value := effect_value(getattr(change, name), name, change))
                       or value == effect_value(getattr(row, name), name, change) for name in EFFECT_VALUES)
               for row in effects.matching(change))


def _pin_source(s, actor, pid, commit):
    number = f"{GRAPH_SOURCE_RELEASE_PREFIX}{commit.id}"
    release = s.scalar(select(Release).where(Release.project_id == pid, Release.release_no == number))
    if release is None:
        release = Release(id=uid(), project_id=pid, release_no=number, published_by=actor.id, storage_format="state_root",
                          commit_id=commit.id, root_hash=commit.root_hash, change_note="图谱更新所用资料")
        s.add(release)
        s.add(RetentionRoot(kind="release", owner_id=release.id, root_hash=commit.root_hash))
        s.flush()
    return release


# Generic navigation and question words must not count as business evidence.
_GENERIC_GAP_WORDS = frozenset(["怎样", "如何", "什么", "是否", "哪些", "哪个", "为什么", "需要", "项目", "页面", "入口", "状态", "说明", "依据", "补充", "待补"])


def _checklist_text(text):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text)).lstrip("0123456789")


def _matching_gaps(base, groups, targeted):
    from .graph_gap_rules import substantive_quote

    matches = {group.id: [] for group in groups}
    if not matches or not base.gaps:
        return matches
    gap_targets = {gap.target_key for gap in base.gaps}
    candidates = defaultdict(list)
    for group in groups:
        change = group.change
        if change.kind not in ("rule", "branch", "effect", "impact", "evidence"):
            continue
        targets = gap_targets.intersection((change.step_key, change.scenario_key, base.graph_key))
        if targets:
            threshold = 4 if change.kind in ("rule", "evidence") else 3
            # Do not pool unrelated cells from different rows of a Markdown table.
            lines = (line.strip() for line in change.source.quote.splitlines())
            passages = [(line, _checklist_text(line), _terms(line) - _GENERIC_GAP_WORDS)
                        for line in lines if _gap_passage(line)]
            candidate = (group.id, str(change.source.section_revision_id), passages, threshold)
            for target in targets:
                candidates[target].append(candidate)
    for gap in base.gaps:
        if scoped := candidates.get(gap.target_key):
            key = graph_gap_key(base.graph_key, gap)
            specific = _terms(gap.question + " " + gap.missing_evidence)
            subject = terms(gap.question.replace("审核", "审批").replace("驳回", "拒绝")) - _GENERIC_GAP_WORDS
            # A declarative rule can legitimately be the requested fact. Only
            # reject verbatim copies of questions and requests for more evidence.
            requests = set()
            if gap.question.rstrip().endswith(("?", "？")):
                requests.add(_checklist_text(gap.question))
            needed = _checklist_text(gap.missing_evidence)
            if needed.startswith(("补", "待", "需提供", "请", "缺少", "尚缺", "资料仅说明")):
                requests.add(needed)
            for group_id, section_id, passages, threshold in scoped:
                linked = (key, section_id) in targeted
                minimum = 2 if linked else threshold
                if any(text not in requests and len(specific & words) >= minimum and
                       (linked or len(subject & words) >= 2) and substantive_quote(line, gap.question) for line, text, words in passages):
                    matches[group_id].append(key)
    return matches


def _reconcile(base, groups, targeted):
    """Locate citations only. A match never changes verification status."""
    from .graph_proofs import group_matches

    return group_matches(groups, _matching_gaps(base, groups, targeted), evidence_for)


def _verified_changes(s, base, projected, groups, targeted):
    from .graph_gap_verification import verify_projected

    return verify_projected(s, projected, _reconcile(base, groups, targeted))


def _confirmed_keys(resolved, evidence):
    from .graph_proofs import answers_supported, proof_keys

    result = []
    for key, proof in resolved.items():
        claims = [evidence[item].claim for item in proof_keys(proof)]
        if answers_supported(claims):
            result.append(key)
    return sorted(result)


def _selection(preview, ids, *, resolutions=()):
    return AutomaticApply(
        base_graph_version=preview.base_graph_version, workspace_generation=preview.workspace_generation,
        scope_fingerprint=preview.scope_fingerprint, group_ids=ids, conflict_resolutions=list(resolutions),
    )


def _store_batch_preview(evolution, s, actor, pid, run_id, preview, origin, base, groups, targeted):
    ids = [group.id for group in groups]
    _, projected = evolution._apply(s, actor, pid, None, preview, _selection(preview, ids), preview_only=True)
    resolved = _verified_changes(s, base, projected, groups, targeted)
    from .business_graph_generation import retained_gap_proofs
    from .graph_proofs import combine, proof_map

    retained = {}
    proof_graph = projected
    if resolved and (run := s.get(GraphEvolutionRun, str(run_id))):
        selection = frozen_selection(evolution, s, actor, pid, run)
        if selection:
            tree, root = selection
            ref = tree.find(pid, root, "graphs", base.graph_key)
            if ref:
                from .graph_gap_materials import preview_pair
                from .graph_review_sources import write_equivalence

                _, _, choices = evolution._release(s, actor, pid, preview.target_release_id)
                record = tree.record(ref)
                source_graph, proof_graph = preview_pair(base, projected, record)
                retained = retained_gap_proofs(
                    source_graph, proof_graph, proof_map(record), session=s, incoming=resolved,
                    equivalent=write_equivalence(evolution.graphs, s, actor, pid, choices),
                )
    evidence = {e.key: e for e in proof_graph.evidence}
    combined = combine(retained, resolved, evidence)
    confirmed = _confirmed_keys({k: combined[k] for k in resolved}, evidence)
    citations = {str(group.change.source.section_revision_id) for group in groups if group.change.source}
    by_module = {module.key: module for module in projected.modules}
    page_links = [new.page_ref for module in base.modules
                  for old, new in zip(module.prototype_refs, by_module[module.key].prototype_refs, strict=True)
                  if old.binding_id and new.page_ref]
    evolution._store_preview(s, actor, pid, preview, origin, base, batch={
        "run_id": run_id, "group_ids": ids, "graph": projected.model_dump(mode="json"),
        "resolved_gaps": resolved, "confirmed_keys": confirmed,
        "page_links": page_links,
        "targeted": sorted((gap, sid) for gap, sid in targeted if gap in resolved and sid in citations),
    })
    return AutoGraphPreview(id=preview.id, graph_key=preview.graph_key, change_count=len(ids), can_save=preview.can_apply,
                            review_citations=bool(page_links) or any(group.change.kind == "evidence_repair" for group in groups))


def _summary_passage(document, chapter, original, claim):
    """Suggest a verbatim passage from the same logical chapter for review of an authored summary."""
    if chapter.name != original.name or claim in original.content:
        return None
    words = _terms(claim)
    candidates = []
    for match in re.finditer(r"[^\r\n]+", chapter.content):
        text = match[0].strip()
        if not 10 <= len(text) <= 2000 or text.startswith(("#", "<", "~~~", "```", "|---")):
            continue
        overlap = len(words & _terms(text))
        shared = original.content.count(text) == 1
        if (shared and overlap >= 2) or overlap >= max(4, len(words) // 3):
            candidates.append(((shared, overlap), text))
    for _, text in sorted(candidates, key=lambda pair: pair[0], reverse=True):
        if proof := unique_passage(document, chapter, text):
            return proof
    return None


def _retirable_proof(base, key, item, alignments):
    """Only generated annotations and their derived effects can be retired.
    Every existing step must retain independent, current evidence.
    """
    if not key.startswith("evolution-") or not item.review.previous_passage:
        return None
    independent = set()
    for affected in item.review.affected:
        if affected.kind not in ("step", "data_object", "effect"):
            return None
        other = next((k for k in affected.remaining_evidence_keys if alignments[k].current), None)
        if affected.kind == "step":
            step = next(row for row in base.steps if row.key == affected.key)
            if not other or item.original.claim in step.action:
                return None
        elif affected.remaining_evidence_keys and not other:
            return None
        if other:
            independent.add(other)
    if not independent:
        return None
    return GraphEvidenceRepairChange(
        kind="evidence_repair", evidence_key=key, action="withdraw",
        independent_evidence_keys=sorted(independent),
        reason="新版已找不到原句。确认后移除失效的自动补充内容，原版本保留。",
    )


def _citation_candidates(evolution, s, actor, pid, base, origin, release, version):
    """Only for manual previews. All proposed transfers require explicit review."""
    target = evolution._target(s, actor, pid, base, origin, release.id, version)
    alignments = inspect_citations(evolution, s, actor, pid, base, origin, target)
    for key, item in alignments.items():
        if item.current or item.hidden or not item.review:
            continue
        if item.review.state == "changed":
            doc, chapter = (s.get(Revision, str(value)) for value in (
                item.original.document_revision_id, item.original.section_revision_id,
            ))
            current_doc, current_section = (s.get(Revision, target.choices[row.entity_id]) for row in (doc, chapter))
            if item.review.previous_passage:
                replacement = unique_passage(current_doc, current_section, item.original.claim)
            elif not key.startswith("evolution-"):
                replacement = _summary_passage(current_doc, current_section, chapter, item.original.claim)
            else:
                replacement = None
            if replacement:
                yield GraphEvidenceRepairChange(
                    kind="evidence_repair", action="replace", source=replacement, evidence_key=key,
                    reason="原句唯一匹配，周边内容有变化，保存前请核对。" if item.review.previous_passage else
                           "旧引用是章节摘要，请核对新版同一章节中的候选原文。",
                )
                continue
        if item.review.state in ("changed", "removed") and (repair := _retirable_proof(base, key, item, alignments)):
            yield repair


def _citation_context(s, group):
    def excerpt(source):
        content = s.get(Revision, str(source.section_revision_id)).content
        return content[max(0, source.start - 160):source.end + 160]

    review = group.evidence_review
    proof = group.change.source
    return CitationContext(
        title=f"{group.document_label} · {group.section_label}", quote=review.quote,
        before=excerpt(review.previous_passage) if review.previous_passage else review.quote,
        after=excerpt(proof) if proof else group.change.reason,
        action="withdraw" if not proof else "summary" if not review.previous_passage else "context",
        affected=list(dict.fromkeys(item.label for item in review.affected)),
    )


def _finding_block(group, by_id):
    if group.blocked_reason:
        return group.blocked_reason
    if group.conflict_with:
        return "同一适用范围的资料有冲突。"
    if any(by_id[key].blocked_reason or by_id[key].conflict_with for key in group.depends_on):
        return "前置变更需要核对。"
    return None


def independent_changes(graphs, s, actor, pid, aid, base, groups):
    """Do not let automatically matched facts redefine a reviewed question.

    Compare the actual projections, including incident edges, peer steps and
    scenarios. An explicit preview can still adopt these facts. Changes to the
    underlying source revisions are invalidated independently at read time.
    """
    from .business_graph_generation import review_contexts
    from .graph_evolution_projection import project

    if not groups:
        return groups
    selection = graphs._selected_graphs(s, actor, pid, None, str(aid))
    if not selection:
        return groups
    tree, root = selection
    ref = tree.find(pid, root, "graphs", base.graph_key)
    judgments = tree.record(ref).get("gap_judgments", {}) if ref else {}
    protected = {k for k, d in judgments.items() if d["answerability"] == "answerable"}
    if not protected:
        return groups
    from .graph_gap_context import inheritance_view

    prior = review_contexts(base)

    def compatible(batch):
        contexts = review_contexts(inheritance_view(base, project(base, batch)))
        return all(key in prior and contexts.get(key) == prior[key] for key in protected)

    # Most batches are unrelated. Split only when a batch intersects the
    # protected scopes. Recheck the combination before committing anything.
    def select_groups(batch):
        if compatible(batch):
            return batch
        if len(batch) == 1:
            return []
        mid = len(batch) // 2
        return select_groups(batch[:mid]) + select_groups(batch[mid:])

    independent = select_groups(groups)
    if independent and len(independent) < len(groups) and not compatible(independent):
        return []
    return independent


def _apply_graph(scan, s, actor, pid, run, graph_key, changes, targeted, *, facts=None, origins=None,
                 chosen=None, conflicts=None, preview_only=False, analyze_only=False, discovery=None, menus=None,
                 linked_documents=()):
    evolution = scan.evolution
    aid = run.scope["form"]["analysis_set_id"]
    base, base_origin, revision = evolution._base(s, actor, pid, aid, graph_key)
    version = evolution._version(base, revision)
    from .graph_gap_rules import change_block, classify

    unique = {}
    questions = []
    steps = {step.key: step for step in base.steps}
    members = {(scene.key, step) for scene in base.scenarios for step in scene.step_keys}
    adopted = {ref.claim for ref in base.evidence if ref.key.startswith("evolution-")}
    effects = EffectIndex(base)
    facts = dict(facts or {})
    if (preview_only or analyze_only) and menus and graph_key in menus and base != menus[graph_key]:
        raise DomainError("VKS_VERSION_CONFLICT", "分析期间图谱有变更，请重新生成预览。", 412)
    if preview_only and discovery and discovery.changes:
        for change in discovery.changes:
            unique[group_id(change)] = change
    current_matches = None
    for change in changes:
        identity = group_id(change)
        if origins and (origin := origins.get(identity)) and origin[0] != version:
            if current_matches is None:
                live_graphs = {}
                current_matches = _matching_rows(GraphDiscoveries(scan).targets(
                    s, actor, pid, run, live=True, readable_graphs=live_graphs,
                ), live_graphs)
            _, assertion, context = origin
            target = _rank(current_matches, assertion, context)
            if not target or target.graph_key != graph_key:
                questions.append(AutoReview(graph_key=graph_key, kind="unmatched", message="当前图谱已变化，无法确认原步骤仍适用。"))
                continue
            try:
                change = _structured(assertion, target, change.source, current_matches)
            except ValidationError:
                change = None
            if change is None:
                questions.append(AutoReview(graph_key=graph_key, kind="unmatched", message="当前图谱无法确认原关系仍适用。"))
                continue
            if identity in facts:
                facts[group_id(change)] = facts[identity]
        if (change.scenario_key, change.step_key) not in members:
            questions.append(AutoReview(graph_key=graph_key, kind="unmatched", message="当前图谱中的原步骤已变化。"))
            continue
        if not chosen and change.kind != "effect" and change.source.quote in adopted:
            continue
        if (change.kind == "rule" and change.scenario_key.startswith("scenario-")
                and any(change.source.section_revision_id == effects.sources[key].section_revision_id
                        and change.source.quote in effects.sources[key].claim
                        for key in steps[change.step_key].evidence_keys)):
            continue
        step = steps[change.step_key]
        # Preserve the original passage for reassessment without asserting a
        # disputed business fact. Manual previews retain the blocked candidate.
        blocked = None
        if not (chosen or preview_only or analyze_only) and change.kind in ("rule", "branch"):
            # A linked free-text rule is already an input to the question. Do
            # not silently redefine that question's target by appending it as
            # knowledge. Explicit structured paths can evolve independently.
            if change.kind == "rule" and str(change.source.document_revision_id) in linked_documents:
                continue
            blocked = change_block(change, step.model_dump())
            if blocked:
                questions.append(AutoReview(graph_key=graph_key, kind="evidence", message=blocked))
                # A linked document already has a revision-aware citation. A
                # second step-level pointer would go stale on the next import.
                if str(change.source.document_revision_id) in linked_documents or not classify(change.source.quote).business:
                    continue
        if blocked or (change.kind == "rule" and change.source.quote in step.action.splitlines()):
            fact = facts.get(group_id(change))
            change = GraphChange(kind="evidence", source=change.source, scenario_key=change.scenario_key, step_key=change.step_key)
            if fact:
                facts[group_id(change)] = fact
        if not _same_change(base, change, effects):
            unique.setdefault(group_id(change), change)
    if not unique:
        return None, questions
    commit = s.get(ProjectCommit, run.scope["source_commit_id"])
    if not (preview_only or analyze_only):
        from .graph_stability import require_current_sources

        require_current_sources(evolution, s, actor, pid, aid, commit, run.scope.get("source_digest"))
    release = _pin_source(s, actor, pid, commit)
    if preview_only and base_origin.release.id != release.id:
        for candidate in _citation_candidates(evolution, s, actor, pid, base, base_origin, release, version):
            unique[group_id(candidate)] = candidate
    preview, origin, _ = evolution._preview(s, actor, pid, AutomaticPreview(
        graph_key=graph_key, analysis_set_id=aid, target_release_id=release.id, changes=list(unique.values()),
    ), facts=facts, expected_graph_version=version, max_changes=None)
    for group in preview.groups:
        change = group.change
        if (change.kind == "effect" and _effect_needs_review(change, steps[change.step_key])
                and not ((preview_only or analyze_only) and matches_effect(change))):
            group.blocked_reason = EFFECT_REVIEW
    safe = [group for group in preview.groups if not (group.already_present or group.blocked_reason or group.conflict_with)]
    decisions = {group.id: group for group in preview.groups}
    seen = set()
    for group in preview.groups:
        if group.blocked_reason or group.conflict_with:
            alternatives = sorted({group.id, *group.conflict_with})
            if tuple(alternatives) in seen:
                continue
            seen.add(tuple(alternatives))
            choice_id = sha(canonical([graph_key, alternatives])) if group.conflict_with and conflicts is not None else None
            if choice_id:
                conflicts[choice_id] = {"graph_key": graph_key, "changes": {
                    key: decisions[key].change.model_dump(mode="json") for key in alternatives if key in decisions
                }, "facts": {key: decisions[key].fact.model_dump(mode="json") for key in alternatives
                             if key in decisions and decisions[key].fact}}
            questions.append(AutoReview(graph_key=graph_key, kind="conflict" if group.conflict_with else "evidence",
                message=group.blocked_reason or "同一适用范围的资料有冲突。", choice_id=choice_id,
                choices=alternatives if choice_id else []))
    resolution = []
    if chosen:
        picked = decisions.get(chosen)
        if not picked or picked.blocked_reason or not picked.conflict_with:
            raise DomainError("VKS_VERSION_CONFLICT", "原候选已变化，请重新分析图谱。", 412)
        safe = [picked]
        resolution = [{"group_id": chosen, "reason": "使用者确认当前适用范围以这份资料为准。"}]
    if analyze_only:
        pending = [group for group in preview.groups if not group.already_present]
        matching = _matching_gaps(base, pending, targeted)
        gap_keys = {group_id: sorted(set(keys)) for group_id, keys in matching.items()}
        findings = [group for group in preview.groups if group.id in gap_keys and (
            group.change.kind != "evidence" or gap_keys[group.id] or _finding_block(group, decisions)
        )]
        if not findings:
            return None, questions
        evolution._store_preview(s, actor, pid, preview, origin, base, batch={
            "run_id": run.id, "findings": {group.id: gap_keys[group.id] for group in findings},
        })
        return str(preview.id), questions
    if not preview_only and not chosen and safe:
        independent = independent_changes(scan.graphs, s, actor, pid, aid, base, safe)
        if len(independent) < len(safe):
            questions.append(AutoReview(
                graph_key=graph_key, kind="evidence",
                message="部分候选会改变已核实问题的依据或适用范围，未自动写入。请生成图谱预览核对。",
            ))
        safe = independent
    if not chosen:
        # A blocked prerequisite invalidates its dependants, not independent changes.
        available = {group.id for group in preview.groups if group.already_present}
        available.update(group.id for group in safe)
        while any(set(group.depends_on) - available for group in safe):
            safe = [group for group in safe if set(group.depends_on) <= available]
            available = {group.id for group in preview.groups if group.already_present} | {group.id for group in safe}
    if not any(group.change.kind != "evidence_repair" for group in safe):
        return None, questions
    if preview_only:
        parents = [group for group in safe if group.change.kind == "scenario"]
        if parents:
            additions = list(related_changes(evolution, s, actor, pid, aid, base, parents, menus))
            preview.groups.extend(additions)
            safe.extend(additions)
        return _store_batch_preview(evolution, s, actor, pid, run.id, preview, origin, base, safe, targeted), questions
    form = _selection(preview, [group.id for group in safe], resolutions=resolution)
    evolution._store_preview(s, actor, pid, preview, origin, base)
    row = s.get(GraphEvolutionProposal, str(preview.id))
    resolved = {}
    def reconcile(old, _new, groups):
        resolved.update(_verified_changes(s, old, _new, groups, targeted))
        return resolved
    receipt = evolution._apply(s, actor, pid, row, preview, form, reconcile=reconcile)
    return _read_applied(evolution, s, actor, pid, aid, base, safe, receipt, resolved), questions


def _read_applied(evolution, s, actor, pid, aid, base, safe, receipt, resolved):
    if not receipt["changed"]:
        return None
    # Resolve the same pointer that serves the formal graph. A failed readback
    # rolls back graph, evidence, status, and receipt together.
    s.flush()
    formal, _, current = evolution._base(s, actor, pid, aid, base.graph_key)
    effects = EffectIndex(formal)
    expected = {group.change.evidence_key if group.change.kind == "evidence_repair" else evidence_for(group).key
                for group in safe if group.change.source}
    if (str(current) != receipt["revision_id"] or not expected <= {ref.key for ref in formal.evidence}
            or not all(_same_change(formal, group.change, effects) for group in safe)):
        raise DomainError("VKS_INTEGRITY_ERROR", "图谱写入后回读校验失败", 409)
    primary = next(group for group in safe if group.change.kind != "evidence_repair")
    first = primary.change
    if first.kind == "scenario":
        scene_key = primary.published_scenario_key
        step_key = next(scene.start_step for scene in formal.scenarios if scene.key == scene_key)
    else:
        scene_key, step_key = first.scenario_key, first.step_key
    from .graph_proofs import proof_keys, proof_map

    confirmed = []
    if resolved:
        tree, root = evolution.graphs._selected_graphs(s, actor, pid, None, str(aid))
        saved = proof_map(tree.record(tree.find(pid, root, "graphs", base.graph_key)))
        if any(not set(proof_keys(value)).issubset(proof_keys(saved.get(key))) for key, value in resolved.items()):
            raise DomainError("VKS_INTEGRITY_ERROR", "联合核实依据回读不一致", 409)
        confirmed = _confirmed_keys({key: saved[key] for key in resolved}, {e.key: e for e in formal.evidence})
    previous_steps = {row.key: row for row in base.steps}
    return AutoUpdate(graph_key=base.graph_key, scene_key=scene_key, step_key=step_key,
        new_scenarios=len(formal.scenarios) - len(base.scenarios),
        revision_id=current, commit_id=receipt["commit_id"],
        steps=sum(row.key in previous_steps and row != previous_steps[row.key] for row in formal.steps),
        new_steps=len({row.key for row in formal.steps} - previous_steps.keys()),
        branches=len({row.key for row in formal.transitions if row.kind != "next"} - {row.key for row in base.transitions}),
        rules=sum(group.change.kind == "rule" for group in safe), effects=sum(group.change.kind == "effect" for group in safe),
        relations=sum(group.change.kind == "impact" for group in safe), resolved_gaps=confirmed)


def _module_sources(scan, s, actor, pid, aid, choices, keys):
    from .business_graph_supplements import GraphSupplements

    supplemental = {choices.get(str(link.document_id)) for link in GraphSupplements(scan.graphs)._store(pid, s).links
                    if link.graph_key in keys}
    documents, sections, search = set(), set(), []
    for key in keys:
        graph, origin, _ = scan.evolution._base(s, actor, pid, aid, key)
        references = {str(value) for ref in graph.evidence for value in (ref.document_revision_id, ref.section_revision_id)}
        for entity, _ in scan.evolution._rows(s, actor, pid, origin.choices, references, metadata_only=True):
            if entity.type == "document":
                documents.add(choices.get(entity.id))
            elif entity.type == "section":
                sections.add(entity.id)
        labels = {unicodedata.normalize("NFKC", value.casefold()).strip()
                  for value in (graph.title, graph.menu.label) if len(value.strip()) >= 2}
        steps = _terms(" ".join(step.label for step in graph.steps))
        gaps = _terms(" ".join(gap.question + " " + gap.missing_evidence for gap in graph.gaps))
        search.append((labels, steps, gaps))
    filenames = {f"{key}{extension}".casefold() for key in keys for extension in (".md", ".markdown")}
    candidates = {choices.get(identity) for identity in s.scalars(select(Entity.id).where(
        Entity.project_id == pid, Entity.type == "document",
    ))} - {None}
    named = scan.graphs.links._rows(s, actor, pid, choices, types={"document"}, revision_ids=candidates,
                                   metadata_only=True)
    for _, document in named:
        filename = PurePosixPath(document.locator.get("relative_path") or "").name.casefold()
        if filename in filenames:
            supplemental.add(document.id)
    scope = (documents | supplemental) - {None}
    selected = []
    for document, entity, chapter in scan.evolution._sources(s, actor, pid, choices, document_revision_ids=scope):
        if entity.id in sections or document.id in supplemental:
            selected.append((document, entity, chapter))
            continue
        path = chapter.metadata_json.get("heading_path")
        labels_in_path = [label for label in path if isinstance(label, str)] if isinstance(path, list) else []
        heading = unicodedata.normalize("NFKC", " ".join([chapter.name, *labels_in_path]).casefold())
        words = _terms(heading)
        if any(any(label in heading for label in labels) or (
            len(steps & words) >= 2 and len(gaps & words) >= 2
        ) for labels, steps, gaps in search):
            selected.append((document, entity, chapter))
    return selected


def _scoped_snapshot(scan, s, actor, pid, analysis, keys):
    from .versioning.commits import locked_head

    head = locked_head(s, pid)
    choices = scan.evolution._source_scope(s, actor, pid, analysis.id, None)
    sources = _module_sources(scan, s, actor, pid, analysis.id, choices, keys)
    if not sources:
        return None, sources, {}
    selected = {document.entity_id: document.id for document, _, _ in sources}
    selected.update((entity.id, chapter.id) for _, entity, chapter in sources)
    commit = s.get(ProjectCommit, head.head_commit_id) if head else None
    if commit and commit.project_id == pid and commit.analysis_set_id == analysis.id:
        tree = StateTree(scan.service.objects, s)
        records = tree.find_many(pid, commit.root_hash, "entities", selected)
        if all(records.get(identity) and tree.record(records[identity])["id"] == revision
               for identity, revision in selected.items()):
            return commit, sources, selected
    # Older writers may change the draft without recording these revisions in its head.
    commit, _, _ = _snapshot(scan, s, actor, pid, analysis)
    return commit, sources, selected


def run_auto_job(scan, jid, attempt, pid, payload):
    from .business_graph_supplements import GraphSupplements
    from .graph_evolution_window import recover_model_flights
    from .versioning.graphs import adopt_graph_workspace
    from .versioning.service import VersionService

    evolution = scan.evolution
    if decision := payload["auto_graph"].get("decision"):
        with scan_stage("write"), evolution.authoring.generator._write_session(pid) as s:
            job = s.get(Job, jid, with_for_update=True)
            if job.attempt != attempt or job.state != "running" or job.cancel_requested:
                raise DomainError("VKS_CANCELLED", "图谱更新已停止。", 409)
            actor = current_actor(scan.service, job.created_by, pid, s, job=job)
            parent = s.get(GraphEvolutionRun, decision["run_id"])
            proof = parent.scope.get("auto_conflicts", {}).get(decision["choice_id"]) if parent else None
            if not proof or parent.actor_id != actor.id or parent.project_id != pid:
                raise missing()
            adapter = TypeAdapter(EvolutionChange)
            update, _ = _apply_graph(scan, s, actor, pid, parent, proof["graph_key"],
                [adapter.validate_python(data) for data in proof["changes"].values()], set(),
                facts={key: FactRevisionRef.model_validate(ref) for key, ref in proof.get("facts", {}).items()},
                chosen=decision["option"])
            return {"auto_result": {"updates": [update.model_dump(mode="json")] if update else [], "review": []}}
    worker = ScanWorker(scan, pid, jid, jid, attempt)
    aid = payload["analysis_set_id"]
    preview_only = bool(payload["auto_graph"].get("preview"))
    analyze_only = bool(payload["auto_graph"].get("analyze_only"))
    inspection = preview_only or analyze_only
    keys = payload["auto_graph"]["graph_keys"]
    inspection_targets = set(keys) if inspection else set()
    with scan_stage("read"), evolution.authoring.generator._write_session(pid) as s:
        job = s.get(Job, jid, with_for_update=True)
        if job.attempt != attempt or job.state != "running" or job.cancel_requested:
            raise DomainError("VKS_CANCELLED", "图谱更新已停止。", 409)
        actor = current_actor(scan.service, job.created_by, pid, s, job=job)
        analysis = evolution._analysis(s, actor, pid, aid)
        run = s.get(GraphEvolutionRun, jid)
        if run and run.scope["form"]["engine"] == "model":
            recover_model_flights(s, run.id)
            saved = run.scope.get("auto_result", {}).get("updates", {})
            return {"run_id": jid, "auto_result": {"updates": list(saved.values()), "review": [{
                "kind": "evidence", "message": "这项任务使用旧版逐章模型分析，请重新发起本地分析。",
            }]}}
        if run is None:
            s.info["vks_read_batch"] = True
            changed = set(payload["auto_graph"].get("revision_ids", ()))
            scoped_choices = None
            if keys and payload["auto_graph"]["source"] == "reassess" and not inspection:
                commit, sources, scoped_choices = _scoped_snapshot(scan, s, actor, pid, analysis, set(keys))
                if not sources:
                    return {"auto_result": {"updates": [], "review": [{
                        "kind": "evidence", "message": "所选模块暂无可分析的关联资料。请先导入该模块的补充资料。",
                    }]}}
            else:
                commit, choices, _ = _snapshot(scan, s, pid, actor, analysis)
                sources = evolution._sources(s, actor, pid, choices, document_revision_ids=changed or None)
            # Compare against the workspace's readable graphs so unlinked material
            # can be matched without attributing another module's evidence to the selection.
            run = scan.enqueue(s, actor, pid, GraphRunInput(analysis_set_id=aid, engine="rules",
                graph_keys=[] if inspection else keys), list(sources), job=job, evolve=True, source_commit_id=commit.id)
            if scoped_choices is not None:
                run.scope = {**run.scope, "source_choices": scoped_choices}
            else:
                run.scope = {**run.scope, "source_digest": sha(canonical(choices))}

    # Extract in bounded batches against one frozen source set so that the final
    # plan can detect conflicts between chapters processed in different batches.
    while True:
        worker.prepare()
        with scan.graphs.reading.db() as s:
            if not s.scalar(work_rows(s, jid).where(GraphEvolutionChapter.state == "queued").limit(1)):
                break

    with evolution.authoring.generator._write_session(pid) as s:
        _, job, _ = worker.active(s)
        job.stage = "GRAPH_UPDATING"
        job.updated_at = now()
    with scan_stage("validation"), scan.graphs.reading.db() as s:
        run, _, actor = worker.active(s, lock=False)
        s.info["vks_read_batch"] = True
        menus = {}
        index = _matching_rows(GraphDiscoveries(scan).targets(s, actor, pid, run, readable_graphs=menus), menus)
        by_term = defaultdict(set)
        by_key = defaultdict(set)
        for position, (target, words, _, _) in enumerate(index):
            by_key[target.step_key].add(position)
            for word in words:
                by_term[word].add(position)
        with scan_stage("read"):
            choices = scan.choices(s, actor, pid, run)
            chapters = list(s.scalars(work_rows(s, run.id).order_by(GraphEvolutionChapter.section_id)))
        failed = Counter(row.state for row in chapters)
        analyzed = [row for row in chapters if row.state in ("analyzed", "reused") or (
            row.state == "limited" and row.fact_keys and row.error_code in (None, "VKS_ANALYSIS_COVERAGE_LIMIT")
        )]
        revisions = {rid for row in analyzed for rid in (row.document_revision_id, row.section_revision_id)}
        with scan_stage("read"):
            sources = {(doc.id, chapter.id): (doc, chapter)
                       for doc, _, chapter in evolution._sources(s, actor, pid, choices, revisions)} if revisions else {}
        discoveries = {}
        if inspection:
            selected = [graph for key, graph in menus.items() if not inspection_targets or key in inspection_targets]
            corpus = ScenarioSources(sources, [graph.menu.label for graph in selected])
            discoveries = {graph.graph_key: corpus.discover(graph) for graph in selected}
        planned, review = defaultdict(list), []
        if inspection:
            outcomes = OutcomeSources(sources, {graph.menu.label for graph in selected})
            for graph in selected:
                if additions := existing_outcomes(graph, outcomes, menus):
                    planned[graph.graph_key].extend(additions)
        # Only readable graphs from the frozen scan can supply a base preview.
        # Even a graph without a single new matched fact has a flow to display.
        if preview_only:
            for target, *_ in index:
                if not inspection_targets or target.graph_key in inspection_targets:
                    planned.setdefault(target.graph_key, [])
        extractor_failed = sum(failed[state] for state in ("failed", "outcome_unknown", "model_inflight"))
        if extractor_failed:
            review.append(AutoReview(kind="failed", message=f"{extractor_failed} 个章节未能完成分析。"))
        if failed["limited"]:
            review.append(AutoReview(kind="limit", message=f"{failed['limited']} 个章节还有原文待核对，已继续使用可核实的内容。"))
        refs = GraphSupplements(scan.graphs)._store(pid, s).links
        targeted = {(ref.gap_key, str(ref.section_revision_id)) for ref in refs}
        linked_documents = {str(ref.document_revision_id) for ref in refs}
        repeat = payload["auto_graph"]["source"] == "reassess"
        fresh = {entry.section_id: [digest for digest in entry.fact_keys
                 if repeat or digest not in entry.prior_fact_keys]
                 for entry in analyzed}
        facts = {fact.digest: (fact.fact_id, GraphAssertion.model_validate(fact.statement))
                 for batch in chunks({digest for ids in fresh.values() for digest in ids})
                 for fact in s.scalars(select(GraphEvolutionFactRevision).where(
                     GraphEvolutionFactRevision.project_id == pid, GraphEvolutionFactRevision.digest.in_(batch),
                 ))}
        planned_facts, plan_origins = {}, {}
        for entry in chapters:
            pair = sources.get((entry.document_revision_id, entry.section_revision_id))
            if pair is None or not (relevant := fresh.get(entry.section_id)):
                continue
            document, chapter = pair
            content = chapter.content
            context = f"{document.name} {chapter.name}"
            for digest in relevant:
                if not (fact := facts.get(digest)):
                    continue
                fact_id, assertion = fact
                if assertion.level == "observation" or not (SPECIFIC.search(assertion.quote) or HANDOFF.search(assertion.quote)):
                    continue
                start, end = assertion.start, assertion.start + len(assertion.quote)
                if content[start:end] != assertion.quote:
                    start = content.find(assertion.quote)
                    if start < 0 or content.find(assertion.quote, start + 1) >= 0:
                        if len(review) < MAX_REVIEW:
                            review.append(AutoReview(kind="evidence", message="章节的原文位置已变化，无法唯一定位。"))
                        continue
                    assertion = assertion.model_copy(update={"start": start})
                if at_metadata_line(content, start):
                    continue
                words = _terms(assertion.quote)
                explicit = set(STEP_KEYS.findall(assertion.quote))
                positions = {pos for word in words for pos in by_term.get(word, ())}
                positions.update(pos for key in explicit for pos in by_key.get(key, ()))
                target = _rank((index[pos] for pos in positions), assertion, context, words=words, explicit=explicit)
                if target and inspection_targets and target.graph_key not in inspection_targets:
                    continue
                if target is None or HIGH_RISK.search(assertion.quote):
                    if index and words & _terms(document.name + chapter.name) and len(review) < MAX_REVIEW:
                        review.append(AutoReview(graph_key=target.graph_key if target else None,
                            kind="risk" if target else "unmatched", message="该条原文仍需确认适用步骤或变更范围。",
                            ))
                    continue
                try:
                    change = _structured(assertion, target, passaged(entry, assertion), index)
                except ValidationError:
                    change = None
                if change:
                    planned[target.graph_key].append(change)
                    identity = group_id(change)
                    planned_facts[identity] = FactRevisionRef(id=fact_id, digest=digest, section_id=entry.section_id)
                    plan_origins[identity] = target.graph_version, assertion, context
                elif len(review) < MAX_REVIEW:
                    review.append(AutoReview(graph_key=target.graph_key, kind="unmatched", message="未能唯一确认下游场景或结构化内容。"))
    with evolution.authoring.generator._write_session(pid) as s:
        run, job, actor = worker.active(s)
        saved = run.scope.get("auto_result", {})
        updates = dict(saved.get("updates", {}))
        previews = dict(saved.get("previews", {}))
        findings = dict(saved.get("findings", {}))
        planned = {key: values for key, values in planned.items() if key not in updates and key not in previews and key not in findings}
        if planned and not inspection and not scan.graphs._selected_graphs(s, actor, pid, None, aid):
            job.stage = "GRAPH_ADOPTING"
        adopting = not inspection and job.stage == "GRAPH_ADOPTING"
        stamp = now()
        completed = len(updates) + len(previews) + len(findings)
        write_progress = AutoWriteProgress(total=completed + len(planned), processed=completed, failed=0,
            timing=AutoTiming(started_at=stamp, updated_at=stamp, baseline=completed))
        run.scope = {**run.scope, "write_progress": write_progress.model_dump(mode="json")}
        if inspection:
            run.scope = {**run.scope, "scenario_coverage": {
                key: found.coverage for key, found in discoveries.items() if found.coverage
            }}
        conflicts = dict(run.scope.get("auto_conflicts", {}))
    if adopting:
        versions = VersionService(scan.service)
        adoption = adopt_graph_workspace(versions, actor, pid)
        adopt_graph_workspace(versions, actor, pid, fingerprint=adoption["fingerprint"], key=sha(canonical([jid, "adopt"])))

    for graph_key, changes in sorted(planned.items()):
        for attempt_index in range(2):
            try:
                with scan_stage("write"), evolution.authoring.generator._write_session(pid) as s:
                    run, _, actor = worker.active(s)
                    with s.begin_nested() as savepoint:
                        result, questions = _apply_graph(
                            scan, s, actor, pid, run, graph_key, changes, targeted, facts=planned_facts,
                            origins=plan_origins, conflicts=None if inspection else conflicts, preview_only=preview_only,
                            analyze_only=analyze_only, discovery=discoveries.get(graph_key), menus=menus,
                            linked_documents=linked_documents,
                        )
                        # A technical source version and proposal are useful only with a real graph revision.
                        if result is None:
                            savepoint.rollback()
                    if preview_only and result is None:
                        # Reference the frozen graph instead of copying it into a proposal
                        # or committing an empty change. Read access is rechecked on open.
                        result = AutoGraphPreview(id=uuid4(), graph_key=graph_key, change_count=0, can_save=False)
                    review.extend(questions)
                    if analyze_only and result:
                        findings[graph_key] = result
                    elif result:
                        (previews if preview_only else updates)[graph_key] = result.model_dump(mode="json")
                        if not preview_only:
                            scan.service.audit(s, actor, pid, "graph.auto.apply", str(result.commit_id), metadata={
                                "job_id": jid, "source_commit_id": run.scope["source_commit_id"],
                                "revision_id": str(result.revision_id), "steps": result.steps, "rules": result.rules,
                                "resolved_gap_count": len(result.resolved_gaps),
                            })
                    write_progress.processed += 1
                    write_progress.timing.updated_at = now()
                    run.scope = {**run.scope, "auto_result": {"updates": updates, "previews": previews, "findings": findings}, "auto_conflicts": conflicts,
                                 "write_progress": write_progress.model_dump(mode="json")}
                break
            except DomainError as error:
                if error.status == 412 and not attempt_index:
                    continue
                if error.status in (401, 403) or error.code == "VKS_CANCELLED" or error.retryable:
                    raise
                kind = "limit" if error.status == 413 else "evidence" if error.status in (409, 412, 422) else "failed"
                review.append(AutoReview(graph_key=graph_key, kind=kind,
                                         message=error.message))
                with evolution.authoring.generator._write_session(pid) as s:
                    run, _, _ = worker.active(s)
                    write_progress.processed += 1
                    if preview_only and error.status == 422 and error.code in ("VKS_INVALID_EVIDENCE", "VKS_INVALID_SCOPE"):
                        # Preserve access to the frozen flow when an old reference
                        # has no unique replacement. This is not a savable delta.
                        previews[graph_key] = AutoGraphPreview(
                            id=uuid4(), graph_key=graph_key, change_count=0, can_save=False,
                            blocked_reason=error.message,
                        ).model_dump(mode="json")
                    else:
                        write_progress.failed += 1
                    write_progress.timing.updated_at = now()
                    run.scope = {**run.scope, "write_progress": write_progress.model_dump(mode="json"),
                                 "auto_result": {"updates": updates, "previews": previews, "findings": findings}}
                break

    if updates and payload["auto_graph"].get("source") == "documents" and (
        scan.graphs.links.service.data_dir / "graph-readings"
    ).is_dir():
        from .graph_editions import refresh

        for key in updates:
            try:
                pending = refresh(scan.graphs, actor, pid, aid, key, allow_generation=False)
                if pending:
                    review.append(AutoReview(graph_key=key, kind="risk",
                                             message="步骤原文或适用范围变化，需手动整理讲解。后台未调用模型。"))
            except Exception:
                # The graph was committed already. Do not replay writes on a reading failure.
                review.append(AutoReview(graph_key=key, kind="risk",
                                         message="图谱已更新，节点详情未完全刷新，请查看整理预览。"))

    priorities = {"failed": 0, "conflict": 1, "limit": 2, "evidence": 3, "risk": 4, "unmatched": 5}
    ordered = sorted(review, key=lambda item: priorities[item.kind])
    return {"run_id": jid, "auto_result": {"updates": list(updates.values()), "previews": list(previews.values()),
            "findings": findings,
            "review": [item.model_dump(mode="json") for item in ordered[:MAX_REVIEW]]}}


def _authorize_auto_job(service, s, actor, pid, job):
    if not job or job.created_by != actor.id or job.project_id != pid or not job.input_json.get("auto_graph"):
        raise missing()
    authorized = current_actor(service, job.created_by, pid, s, job=job)
    original = job.input_json.get("_authorization", {}).get("scopes", ())
    if not set(original) <= set(authorized.scopes) & set(actor.scopes):
        raise missing()
    return authorized


def auto_graph_commit(service, s, actor, pid, aid, job_id, graph_key, revision_id):
    from .versioning.service import VersionService

    job = s.get(Job, job_id)
    _authorize_auto_job(service, s, actor, pid, job)
    if job.input_json.get("analysis_set_id") != aid:
        raise missing()
    updates = _auto_result(job, s.get(GraphEvolutionRun, job.id)).get("updates", ())
    if matching := next((row for row in updates
                         if row["graph_key"] == graph_key and row["revision_id"] == revision_id), None):
        return VersionService(service)._commit(s, pid, matching["commit_id"])
    raise missing()


def _auto_result(job, run):
    # While work is active, the receipt uses counts instead of reading every
    # saved graph again on each status poll.
    if job.state not in ("succeeded", "failed", "cancelling", "cancelled"):
        return {}
    data = (job.result_json or {}).get("auto_result", {})
    if not data and run:
        return {"updates": list(run.scope.get("auto_result", {}).get("updates", {}).values())}
    return data


def _batch_previews(service, s, actor, pid, identity):
    job = s.get(Job, identity)
    authorized = _authorize_auto_job(service, s, actor, pid, job)
    flags = job.input_json["auto_graph"]
    if job.state != "succeeded" or not (flags.get("preview") or flags.get("analyze_only")):
        raise missing()
    return job, authorized, _auto_result(job, None)


def _finding_batch(service, s, actor, pid, identity):
    job, authorized, data = _batch_previews(service, s, actor, pid, identity)
    if not job.input_json["auto_graph"].get("analyze_only"):
        raise missing()
    return job, authorized, data


def _require_current_gap_sources(evolution, s, actor, pid, job):
    flags = job.input_json["auto_graph"]
    if not flags.get("analyze_only") and not flags.get("preview"):
        return
    analysis = evolution._analysis(s, actor, pid, job.input_json["analysis_set_id"])
    if analysis.selection_version != flags["selection_version"]:
        raise DomainError("VKS_VERSION_CONFLICT", "当前资料已更新，请重新分析缺口后再生成或保存图谱", 412)


def _status(service, s, actor, pid, job, *, meta=None):
    authorized = _authorize_auto_job(service, s, actor, pid, job)
    chapter = GraphEvolutionChapter
    progress_rows = s.execute(
        select(GraphEvolutionRun, chapter.state, func.count(chapter.run_id))
        .outerjoin(chapter, chapter.run_id == GraphEvolutionRun.id)
        .where(GraphEvolutionRun.id == job.id)
        .group_by(GraphEvolutionRun.id, chapter.state)
    ).all()
    run = progress_rows[0][0] if progress_rows else None
    timing = job_timing(job)
    progress = None
    writing = None
    if run:
        # The manifest was frozen after filtering source access for this principal.
        # Above we recheck the effective grant ceiling before returning its counts.
        counts = {state: count for _, state, count in progress_rows}
        failed = sum(counts.get(state, 0) for state in ("failed", "limited", "outcome_unknown"))
        processed = failed + counts.get("analyzed", 0) + counts.get("reused", 0)
        total = processed + counts.get("queued", 0) + counts.get("model_inflight", 0)
        progress = AutoProgress(total=total, processed=processed, failed=failed)
        timing["baseline"] = run.scope.get("initial_processed", 0)
        if saved_progress := run.scope.get("write_progress"):
            writing = AutoWriteProgress.model_validate(saved_progress)
    data = _auto_result(job, run)
    previews = [AutoGraphPreview.model_validate(item) for item in data.get("previews", ())]
    review = [AutoReview.model_validate(row) for row in data.get("review", [])]
    updates = []
    if data.get("updates") or any(item.choice_id for item in review):
        from .graph_evolution import GraphEvolution

        graph = GraphEvolution(BusinessGraphService(service))
        tree = StateTree(service.objects, s)
        for raw in data.get("updates", []):
            update = AutoUpdate.model_validate(raw)
            commit = s.get(ProjectCommit, str(update.commit_id))
            if not commit or commit.project_id != pid:
                continue
            try:
                _, _, revision = graph._versioned_base(s, authorized, pid, (tree, commit.root_hash), update.graph_key)
            except DomainError as error:
                if error.status not in (403, 404):
                    raise
            else:
                if str(revision) == str(update.revision_id):
                    updates.append(update)
                    if meta is not None:
                        meta["graph_updates_sequence"] = max(
                            meta.get("graph_updates_sequence", 0), commit.sequence,
                        )
    if any(item.choice_id for item in review):
        proofs = run.scope.get("auto_conflicts", {}) if run else {}
        choices = graph._source_scope(s, authorized, pid, job.input_json["analysis_set_id"], None)
        citations = {key: [Passage.model_validate(change["source"]) for change in proof["changes"].values()]
                     for key, proof in proofs.items()}
        ids = {str(rid) for refs in citations.values() for ref in refs for rid in (ref.document_revision_id, ref.section_revision_id)}
        visible = {(doc.id, section.id): (doc, section)
                   for doc, _, section in graph._sources(s, authorized, pid, choices, ids)}
        for item in review:
            if refs := citations.get(item.choice_id):
                try:
                    for ref in refs:
                        graph._verified_source(visible, ref)
                except DomainError:
                    item.choice_id, item.choices = None, []
                    item.message = "冲突所用资料已改变，请重新分析。"
                else:
                    item.quotes = [ref.quote for ref in refs]
    saved_graphs = {update.graph_key for update in updates}
    analyze_only = bool(job.input_json["auto_graph"].get("analyze_only"))
    if job.state == "succeeded":
        if any(item.graph_key not in saved_graphs and (item.change_count or not updates) for item in previews):
            state = "preview_ready"
        elif analyze_only and not updates:
            state = "analysis_ready"
        elif any(item.kind == "failed" for item in review):
            state = "partial" if updates else "failed"
        else:
            state = "applied" if updates else "needs_attention" if review else "no_change"
    else:
        state = {"running": "updating" if job.stage.startswith("GRAPH_") else "analyzing", "failed": "failed",
                 "cancelled": "cancelled", "cancelling": "cancelled"}.get(job.state, "queued")
    return AutoStatus(id=job.id, state=state, updates=updates, previews=previews, review=review,
                      preview=bool(job.input_json["auto_graph"].get("preview")), analyze_only=analyze_only,
                      progress=progress, write_progress=writing,
                      graph_keys=job.input_json["auto_graph"]["graph_keys"], timing=AutoTiming(**timing),
                      error=(job.error_json or {}).get("message") if job.state == "failed" else None)


def install_auto_evolution(app, graph_service, actor, envelope):
    from .business_graph_supplements import GraphSupplements
    from .graph_evolution import GraphEvolution, stale

    service = graph_service.links.service
    evolution = GraphEvolution(graph_service)
    prefix = "/api/v5/projects/{pid}/graphs/automatic"
    principal = Annotated[Actor, Depends(actor)]

    @app.post(prefix, status_code=202, response_model=PrototypeEnvelope[AutoStatus])
    def start_auto_graph(pid: UUID, form: AutoInput, request: Request, a: principal,
                         key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=90)]):
        with service.db() as s:
            identity = queue(service, s, a, str(pid), str(form.analysis_set_id), source=form.source, key=key,
                             graph_keys=form.graph_keys, source_release_id=form.source_release_id, preview=form.preview,
                             analyze_only=form.analyze_only)
            return envelope(request, _status(service, s, a, str(pid), s.get(Job, identity)))

    @app.get(prefix, response_model=PrototypeEnvelope[AutoStatus | None])
    @graph_read_snapshot
    def latest_auto_graph(pid: UUID, analysis_set_id: UUID, request: Request, a: principal):
        from .graph_read_facts import read_facts

        with graph_service.reading.db() as s, read_facts(s, str(pid), actor=a, aid=str(analysis_set_id)):
            service.require(s, a, str(pid), "knowledge:edit")
            row = s.scalar(select(Job).where(Job.project_id == str(pid), Job.created_by == a.id, Job.kind == JOB_KIND,
                Job.input_json["auto_graph"]["source"].as_string().is_not(None),
                Job.input_json["analysis_set_id"].as_string() == str(analysis_set_id),
            ).order_by(Job.created_at.desc(), Job.id.desc()).limit(1))
            # Canvas navigation needs only the current workspace revision and
            # active work to poll. Full receipts retain their per-update checks.
            prefer = request.headers.get("prefer")
            brief = prefer == "return=receipt-summary"
            if brief and row:
                # Keep actionable results inline. Never send historical update
                # metadata until _status has checked each referenced revision.
                result = _auto_result(row, None)
                saved = {update["graph_key"] for update in result.get("updates", ())}
                brief = (
                    row.state == "succeeded" and bool(saved)
                    and not row.input_json["auto_graph"].get("analyze_only")
                    and all(item["graph_key"] in saved for item in result.get("previews", ()))
                    and not any(item.get("choice_id") or item.get("kind") == "failed"
                                for item in result.get("review", ()))
                )
            if (brief or prefer == "return=minimal") and (
                not row or row.state in {"succeeded", "failed", "cancelled"}
            ):
                if row:
                    _authorize_auto_job(service, s, a, str(pid), row)
                snapshot = graph_snapshot(s, a, str(pid), str(analysis_set_id), service)
                if snapshot:
                    if brief:
                        return envelope(request, None, graph_snapshot=snapshot, graph_receipt_available=bool(row))
                    return envelope(request, None, graph_snapshot=snapshot)
            meta = {}
            status = _status(service, s, a, str(pid), row, meta=meta) if row else None
            # Revalidate a retained management summary even when a different
            # session changed the workspace without producing a new auto job.
            if snapshot := graph_snapshot(s, a, str(pid), str(analysis_set_id), service):
                meta["graph_snapshot"] = snapshot
            return envelope(request, status, **meta)

    def coverage(s, authorized, pid, identity, module_key=None):
        from .graph_evolution_runs import GraphScanService

        run = GraphScanService(evolution).row(s, authorized, pid, identity, owned=True)
        records = {key: rows for key, rows in run.scope.get("scenario_coverage", {}).items()
                   if not module_key or module_key == key}
        if not records:
            return {}
        # The task stores only references and the assessment. Re-check both the
        # readable graph and all of its supporting chapters before returning labels.
        selection = frozen_selection(evolution, s, authorized, pid, run)
        choices = GraphScanService(evolution).choices(s, authorized, pid, run)
        ids = {row[k] for rows in records.values() for row in rows
               for k in ("section", "document", "detail", "source_doc") if k in row}
        visible = {(doc.id, chapter.id) for doc, _, chapter in evolution._sources(
            s, authorized, pid, choices, ids, metadata_only=True,
        )}
        result = {}
        for key, rows in records.items():
            load_graph_basis(evolution, s, authorized, pid, run, key, selection)
            items = [ScenarioCoverage(**{k: row[k] for k in ScenarioCoverage.model_fields if k in row})
                     for row in rows if (row["document"], row["section"]) in visible and (
                         "detail" not in row or (row["source_doc"], row["detail"]) in visible)]
            if items:
                result[key] = items
        return result

    @app.get(prefix + "/{identity}/coverage", response_model=PrototypeEnvelope[dict[str, list[ScenarioCoverage]]])
    def scenario_coverage(pid: UUID, identity: UUID, request: Request, a: principal):
        with graph_service.reading.db() as s:
            _, authorized, _ = _batch_previews(service, s, a, str(pid), str(identity))
            return envelope(request, coverage(s, authorized, str(pid), str(identity)))

    def saved_findings(s, actor, pid, identity, module_key=None):
        _, authorized, data = _finding_batch(service, s, actor, pid, identity)
        saved = {item["graph_key"] for item in data.get("updates", ())}
        findings = []
        for graph_key, proposal_id in data.get("findings", {}).items():
            if module_key is not None and graph_key != module_key:
                continue
            row, draft = evolution._load(s, authorized, pid, proposal_id, batch_run=identity)
            by_id = {group.id: group for group in draft.groups}
            choices = row.draft["batch"]["findings"]
            applied = set(data.get("saved_findings", {}).get(graph_key, ()))
            remaining = [group for group in draft.groups if group.id in choices and group.id not in applied
                         and (module_key is None or choices[group.id])]
            if not remaining:
                continue
            graph_updated = graph_key in saved
            findings.append(AutoGapFindings(graph_key=graph_key, release_id=draft.target_release_id,
                can_generate=draft.can_apply and not graph_updated, findings=[AutoGapFinding(
                    id=group.id, kind=group.change.kind, scenario_key=group.change.scenario_key,
                    step_label=group.step_label, summary=group.after, evidence=group.change.source,
                    document_label=group.document_label, section_label=group.section_label,
                    gap_keys=choices[group.id], review_reason=("图谱已更新，请重新分析剩余缺口。" if graph_updated
                                                              else _finding_block(group, by_id)),
                    depends_on=[key for key in group.depends_on if not by_id[key].already_present and key not in applied],
                ) for group in remaining]))
        return findings

    @app.get(prefix + "/findings", response_model=PrototypeEnvelope[list[AutoGapFindings]])
    def latest_module_findings(pid: UUID, analysis_set_id: UUID, graph_key: GraphKey, request: Request, a: principal):
        pid = str(pid)
        with graph_service.reading.db() as s:
            service.require(s, a, pid, "knowledge:edit")
            flags = Job.input_json["auto_graph"]
            modules = cast(flags["graph_keys"], String)
            identity = s.scalar(select(Job.id).where(
                Job.project_id == pid, Job.created_by == a.id, Job.kind == JOB_KIND, Job.state == "succeeded",
                Job.input_json["analysis_set_id"].as_string() == str(analysis_set_id),
                flags["analyze_only"].as_boolean().is_(True),
                or_(modules == "[]", modules.contains(f'"{graph_key}"', autoescape=True)),
            ).order_by(Job.created_at.desc(), Job.id.desc()).limit(1))
            findings = saved_findings(s, a, pid, identity, graph_key) if identity else []
            return envelope(request, findings)

    @app.get(prefix + "/{identity}", response_model=PrototypeEnvelope[AutoStatus])
    def read_auto_graph(pid: UUID, identity: UUID, request: Request, a: principal):
        with graph_service.reading.db() as s:
            service.require(s, a, str(pid), "knowledge:edit")
            row = s.get(Job, str(identity))
            if not row:
                raise missing()
            meta = {}
            status = _status(service, s, a, str(pid), row, meta=meta)
            return envelope(request, status, **meta)

    @app.get(prefix + "/{identity}/findings", response_model=PrototypeEnvelope[list[AutoGapFindings]])
    def read_gap_findings(pid: UUID, identity: UUID, request: Request, a: principal):
        pid, identity = str(pid), str(identity)
        with graph_service.reading.db() as s:
            return envelope(request, saved_findings(s, a, pid, identity))

    @app.post(prefix + "/{identity}/previews", response_model=PrototypeEnvelope[AutoStatus])
    def generate_gap_previews(pid: UUID, identity: UUID, form: AutoGeneratePreviews, request: Request, a: principal,
                              key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=90)]):
        pid, identity = str(pid), str(identity)
        selections = {item.graph_key: set(item.finding_ids) for item in form.selections}
        if len(selections) != len(form.selections):
            raise DomainError("VKS_INVALID_INPUT", "同一图谱只能提交一次缺口选择", 422)
        with evolution.authoring.generator._write_session(pid) as s:
            s.get(Job, identity, with_for_update=True)
            job, authorized, data = _finding_batch(service, s, a, pid, identity)
            aid = job.input_json["analysis_set_id"]
            candidates = data.get("findings", {})

            def generate():
                _require_current_gap_sources(evolution, s, authorized, pid, job)
                saved = {item["graph_key"] for item in data.get("updates", ())}
                if not selections.keys() <= candidates.keys() or selections.keys() & saved:
                    raise stale()
                refs = GraphSupplements(graph_service)._store(pid, s).links
                targeted = {(ref.gap_key, str(ref.section_revision_id)) for ref in refs}
                previews = [item for item in data.get("previews", ()) if item["graph_key"] in saved]
                for graph_key, ids in sorted(selections.items()):
                    row, draft = evolution._load(s, authorized, pid, candidates[graph_key], batch_run=identity)
                    by_id = {group.id: group for group in draft.groups}
                    if not ids <= row.draft["batch"]["findings"].keys() or any(_finding_block(by_id[x], by_id) for x in ids):
                        raise DomainError("VKS_INVALID_INPUT", "请选择已有依据且无需核对的缺口", 422)
                    if not draft.can_apply:
                        raise DomainError("VKS_STATE_CONFLICT", "请先接入版本化图谱并重新分析", 409)
                    base, origin, _ = evolution._base(s, authorized, pid, aid, graph_key)
                    generation = s.get(ProjectHead, pid).workspace_generation
                    preview = draft.model_copy(update={"id": uuid4(), "workspace_generation": generation})
                    groups = [group for group in draft.groups if group.id in ids]
                    _require_current_effects(base, groups)
                    saved_preview = _store_batch_preview(evolution, s, authorized, pid, identity, preview, origin, base,
                                                        groups, targeted)
                    previews.append(saved_preview.model_dump(mode="json"))
                job.result_json = {**job.result_json, "auto_result": {**data, "previews": previews}}
                return {"id": identity}

            service.idem(s, a, pid, "graph.auto.generate_previews", key,
                         {"job": identity, "selections": {graph: sorted(ids) for graph, ids in selections.items()}}, generate)
            return envelope(request, _status(service, s, a, pid, job))

    @app.get(prefix + "/{identity}/previews/{preview_id}",
             response_model=PrototypeEnvelope[AutoGraphPreviewDetail | AutoGraphPreviewSummary])
    def read_graph_preview(pid: UUID, identity: UUID, preview_id: UUID, request: Request, a: principal,
                           summary: bool = False):
        pid, identity = str(pid), str(identity)
        with graph_service.reading.db() as s:
            _, authorized, data = _batch_previews(service, s, a, pid, identity)
            item = next((item for item in data.get("previews", ()) if item["id"] == str(preview_id)), None)
            if item is None:
                raise missing()
            page_links = set()
            if item["change_count"] == 0:
                run = s.get(GraphEvolutionRun, identity)
                if not run or run.project_id != pid or not run.scope.get("graph_basis"):
                    raise missing()
                selection = frozen_selection(evolution, s, authorized, pid, run)
                graph, origin, _ = load_graph_basis(evolution, s, authorized, pid, run, item["graph_key"], selection)
                analysis, release, choices = origin.analysis, origin.release, origin.choices
                groups, resolved = [], []
            else:
                row, draft = evolution._load(s, authorized, pid, preview_id, batch_run=identity)
                batch = row.draft["batch"]
                graph = BusinessGraphInput.model_validate(batch["graph"])
                analysis, release, choices = evolution._release(s, authorized, pid, draft.target_release_id)
                saved_groups = set(batch["group_ids"])
                groups = [group for group in draft.groups if group.id in saved_groups]
                resolved = sorted(batch.get("confirmed_keys", batch["resolved_gaps"]))
                page_links.update(batch.get("page_links", []))
            evidence = graph_service._evidence(s, authorized, pid, choices, graph.evidence)
            if len(evidence) != len(graph.evidence):
                raise missing()
            projection = BusinessGraphProjection(graph, evidence)
            run = s.get(GraphEvolutionRun, identity)
            selection = frozen_selection(evolution, s, authorized, pid, run) if run and graph.impacts else None
            resolve, resolve_impact = graph_service.reference_resolvers(
                s, authorized, pid, analysis, release, choices, selection=selection,
            )
            scenes = [projection.scenario(scene, resolve, resolve_impact) for scene in projection.scenarios()]
            detail = {"title": graph.title, "release_id": release.id, "scenes": scenes,
                      "resolved_gaps": resolved,
                      "coverage": coverage(s, authorized, pid, identity, item["graph_key"]).get(item["graph_key"], []),
                      "citations": [_citation_context(s, group) for group in groups if group.change.kind == "evidence_repair"]}
            if page_links:
                for scene in scenes:
                    for module in scene.modules:
                        for ref in module.prototype_refs:
                            if ref.page_ref in page_links:
                                page_links.remove(ref.page_ref)
                                detail["citations"].append(CitationContext(
                                    title=ref.label, quote=ref.label, before="原页面关联已过期",
                                    after="改为打开同一原型包中路径和框架均一致的页面，保留原关联状态。",
                                    action="page", affected=[module.label],
                                ))
                if page_links:
                    raise missing()
            if not summary:
                return envelope(request, AutoGraphPreviewDetail(**detail, groups=groups))
            compact = []
            for group in groups:
                change = group.change
                structure = change.kind not in ("rule", "evidence")
                compact.append(PreviewChangeSummary(
                    step_label=group.step_label, document_label=group.document_label, section_label=group.section_label,
                    change=PreviewChangeTarget(kind=change.kind, scenario_key=group.published_scenario_key or getattr(change, "scenario_key", None),
                                               step_key=getattr(change, "step_key", None)),
                    before=group.before if structure else None, after=group.after if structure else None,
                ))
            return envelope(request, AutoGraphPreviewSummary(**detail, groups=compact))

    @app.post(prefix + "/{identity}/previews/save", response_model=PrototypeEnvelope[AutoStatus])
    def save_graph_previews(pid: UUID, identity: UUID, form: AutoSavePreviews, request: Request, a: principal,
                            key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=90)]):
        pid, identity = str(pid), str(identity)
        ids = sorted({str(value) for value in form.preview_ids})
        with evolution.authoring.generator._write_session(pid) as s:
            s.get(Job, identity, with_for_update=True)
            job, authorized, data = _batch_previews(service, s, a, pid, identity)
            aid = job.input_json["analysis_set_id"]
            previews = {item["id"]: item for item in data.get("previews", ())}
            if not set(ids) <= previews.keys():
                raise missing()
            reviewed = {str(value) for value in form.reviewed_preview_ids}
            if reviewed != {key for key in ids if previews[key].get("review_citations")}:
                raise DomainError("VKS_STATE_CONFLICT", "请先核对原引用的上下文，再保存所选图谱。", 409)
            if any(previews[key]["change_count"] == 0 for key in ids):
                raise DomainError("VKS_INVALID_INPUT", "只读预览没有新增变更，无需重复保存。", 422)

            def save():
                _require_current_gap_sources(evolution, s, authorized, pid, job)
                updates = {item["graph_key"]: item for item in data.get("updates", ())}
                saved_findings = dict(data.get("saved_findings", {}))
                refs = GraphSupplements(graph_service)._store(pid, s).links
                targeted = {(ref.gap_key, str(ref.section_revision_id)) for ref in refs}
                for preview_id in ids:
                    if previews[preview_id]["graph_key"] in updates:
                        continue
                    row, draft = evolution._load(s, authorized, pid, preview_id, batch_run=identity)
                    batch = row.draft["batch"]
                    # Each graph keeps its frozen source scope and original graph version.
                    # Other selected graphs may already have advanced the workspace head.
                    draft.workspace_generation = s.get(ProjectHead, pid).workspace_generation
                    selection = _selection(draft, batch["group_ids"])
                    base, _, _ = evolution._base(s, authorized, pid, aid, draft.graph_key)
                    groups = [group for group in draft.groups if group.id in selection.group_ids]
                    _require_current_effects(base, groups)
                    resolved = {}

                    def reconcile(old, _new, picked, batch=batch, resolved=resolved):
                        pinned = {tuple(link) for link in batch["targeted"]}
                        resolved.update(_verified_changes(s, old, _new, picked, targeted & pinned))
                        if resolved != batch["resolved_gaps"]:
                            raise stale()
                        return resolved

                    receipt = evolution._apply(s, authorized, pid, row, draft, selection, reconcile=reconcile,
                        expected_projection=BusinessGraphInput.model_validate(batch["graph"]))
                    update = _read_applied(evolution, s, authorized, pid, aid, base, groups, receipt, resolved)
                    if update is None:
                        raise stale()
                    updates[update.graph_key] = update.model_dump(mode="json")
                    if job.input_json["auto_graph"].get("analyze_only"):
                        saved_findings[update.graph_key] = batch["group_ids"]
                job.result_json = {**job.result_json, "auto_result": {**data, "updates": list(updates.values()),
                                  **({"saved_findings": saved_findings} if saved_findings else {})}}
                return {"id": identity}

            service.idem(s, a, pid, "graph.auto.save_previews", key, {"job": identity, "preview_ids": ids,
                          **({"reviewed_preview_ids": sorted(reviewed)} if reviewed else {})}, save)
            return envelope(request, _status(service, s, a, pid, job))

    @app.post(prefix + "/{identity}/resolve", status_code=202, response_model=PrototypeEnvelope[AutoStatus])
    def resolve_auto_graph(pid: UUID, identity: UUID, form: AutoDecision, request: Request, a: principal,
                           key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=90)]):
        with service.db() as s:
            row = s.get(Job, str(identity))
            if not row:
                raise missing()
            current = _status(service, s, a, str(pid), row)
            if not any(item.choice_id == form.choice_id and form.option in item.choices for item in current.review):
                raise missing()
            decision = {"run_id": row.id, **form.model_dump()}
            new = queue(service, s, a, str(pid), row.input_json["analysis_set_id"], source="decision", key=key, decision=decision)
            return envelope(request, _status(service, s, a, str(pid), s.get(Job, new)))
