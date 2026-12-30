"""Review workspace questions independently of graph evolution candidates."""

from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Annotated, NamedTuple
from uuid import UUID

from fastapi import Depends, Request
from pydantic import Field
from sqlalchemy import select

from .ai_gateway import ModelNotSent
from .business_graph_contracts import (
    GraphDigest,
    GraphEvidenceInput,
    GraphGapOverview,
    GraphGapOverviewItem,
    GraphKey,
    GraphRecord,
    GraphReviewReceipt,
    GraphText,
)
from .business_graph_gap_ai import evaluate_gap_materials, gap_model_config
from .business_graph_overview import gap_overview
from .business_graphs import graph_gap_key, missing, review_evidence
from .chatgpt_plan import studio_plan
from .graph_gap_rules import Rule, Witness, branch_conflicts, find_conflict
from .graph_proofs import compact, proof_keys, proof_map
from .graph_review_citations import CitationIndex, ReplyRejected, bound_quotes, resolve
from .graph_review_resume import claim, pause, plan, recovery_status
from .graph_review_sources import aligned_sources, anchor_key
from .graph_review_supplements import linked_materials
from .graph_review_validation import cited_item, validate_answer
from .models import Entity, Idempotency, Revision
from .prototype_contracts import PrototypeEnvelope
from .read_metrics import observe, stage
from .service import Actor, DomainError
from .versioning.graphs import update_graph_workspace


class GapQuery(GraphRecord):
    analysis_set_id: UUID
    graph_key: GraphKey
    gap_id: GraphDigest


class EvidenceSubmission(GapQuery):
    preflight_only: bool = Field(default=False, exclude_if=lambda value: not value)
    operation_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    release_id: UUID
    base_graph_version: GraphDigest
    gap_key: GraphDigest
    evidence: list[GraphEvidenceInput] = Field(min_length=1, max_length=32)
    progress_note: GraphText | None = None
    reassess: bool = True


class GapReview(GraphRecord):
    reconcile_attempt_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    resume_token: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    status_only: bool = Field(default=False, exclude_if=lambda value: not value)
    operation_id: UUID | None = None
    analysis_set_id: UUID
    graph_key: GraphKey
    gap_ids: list[GraphDigest] = Field(default_factory=list, max_length=120)


def overview(graphs, s, actor, pid, form, *, include_checklist=True):
    from .graph_read_facts import read_facts
    from .reading import review_policy_scope

    with review_policy_scope(s), read_facts(s, pid, actor=actor, aid=str(form.analysis_set_id)):
        return gap_overview(graphs, actor, pid, None, str(form.analysis_set_id), session=s,
                            graph_keys={form.graph_key}, include_checklist=include_checklist)


def find_gap(view, form):
    matches = [g for m in view.modules if m.graph_key == form.graph_key for g in m.gaps if g.gap_id == form.gap_id]
    if len(matches) != 1:
        raise missing()
    return matches[0]


def _history_id(gap):
    state = gap.assessment_state
    if state and state.validity == "stale" and "history_only" in state.stale_reasons:
        return state.assessment_id


def _append_history(service, s, actor, pid, active, record, origin, item):
    """Pin a recovered link before new evidence moves beyond the parent snapshot."""
    from .assessment_inheritance import history_links, review_index, review_pins, with_history

    if not (rid := _history_id(item)):
        return
    tree, root = active
    index = review_index(tree, pid, root)
    if item.key in review_pins(index, record).get("assessment_pins", {}):
        return
    links = history_links(service, s, actor, pid, record, index, origin, exclude=record["gap_ids"].keys() - {item.key})
    if links.get(item.key, {}).get("assessment_id") == str(rid):
        return with_history(index, record, {item.key: links[item.key]})


def _guard_materials(before, after, form, additions):
    from .graph_review_binding import projection

    def siblings(view):
        return sorted((g.gap_id, projection(g)) for m in view.modules for g in m.gaps if g.gap_id != form.gap_id)

    old, saved = find_gap(before, form), find_gap(after, form)
    evidence = {r.key: r for r in saved.evidence}
    history = _history_id(old)
    if (old.key != saved.key or siblings(before) != siblings(after)
            or (history and _history_id(saved) != history)
            or any(evidence.get(r.key) != r for r in old.evidence)
            or any(row["key"] not in evidence for row in additions)):
        raise DomainError("VKS_VERSION_CONFLICT", "补证导致其他问题变化或原有证据丢失，已回滚", 412)


@contextmanager
def _submission_session(authoring, actor, pid, form):
    from .graph_read_facts import read_facts
    from .inference_pipeline import WRITE_SESSION
    from .integration_requests import REQUEST

    request = REQUEST.get()
    # A sync operation needs its transactional receipt even for an observation.
    if (form.preflight_only and not (request and request.sync) and not WRITE_SESSION.get()
            and authoring.graphs.links.service.engine.dialect.name == "sqlite"):
        with authoring.graphs.reading.db() as s, read_facts(s, pid, actor=actor, aid=str(form.analysis_set_id)):
            yield s
    else:
        with authoring.generator._write_session(pid) as s:
            yield s


@stage("gap_evidence")
def submit(authoring, actor, pid, form):
    from uuid import uuid4

    from .business_graph_contracts import GapSourceCheck
    from .graph_gap_materials import preflight
    from .graph_review_dispatch import billing_cursors
    from .graph_review_identity import review_selection
    from .graph_review_resume import pending
    from .integration_sync import bind_write_target
    from .service import canonical, sha
    from .versioning.graphs import graph_revision

    graphs = authoring.graphs
    service = graphs.links.service
    observe("gap_preflight_requests" if form.preflight_only else "gap_submission_requests")
    bind_write_target(form.release_id)
    payload = form.model_dump(mode="json", exclude_none=True)
    request_key = str(form.operation_id) if form.operation_id else sha(canonical(payload))
    dispatch = False
    with _submission_session(authoring, actor, pid, form) as s:
        before = overview(graphs, s, actor, pid, form, include_checklist=False)
        item = find_gap(before, form)
        target, ctx = authoring._read(s, actor, pid, form.graph_key, form.release_id)
        if not ctx.graph or item.key != form.gap_key:
            raise DomainError("VKS_VERSION_CONFLICT", "核实范围已变化，请回读问题", 412)
        aid = str(form.analysis_set_id)
        active = graphs._selected_graphs(s, actor, pid, None, aid)
        if not active:
            raise DomainError("VKS_INVALID_SCOPE", "请先将图谱接入版本管理", 409)
        tree, root = active
        ref = tree.find(pid, root, "graphs", form.graph_key)
        if not ref:
            raise missing()
        record = review_selection(service, s, pid, tree.record(ref))
        origin = graph_revision(service, s, pid, record).graph
        analysis, _ = graphs.reading.baseline(s, actor, pid, analysis_set_id=aid, graph=True)
        choices, _ = graphs.reading.selections(s, analysis, None)
        if ctx.write_conflict and not form.preflight_only:
            # A successful append changes its own proof. An exact replay can
            # only read the original operation, never authorize another send.
            prior = service._idempotency_record(
                s, actor, pid, "graph.gaps.evidence", request_key, sha(canonical(payload)),
            )
            if prior:
                return item, prior.response_json.get("operation_id"), False
        if ctx.write_conflict:
            from .graph_stability import require_same_question

            require_same_question(graphs, s, actor, pid, form, ctx, record, origin, choices)
        additions, locators, checks = preflight(graphs, s, actor, pid, form, target, ctx, origin, record, choices)
        if form.preflight_only:
            if ctx.graph_version != form.base_graph_version:
                raise DomainError("VKS_VERSION_CONFLICT", "图谱已更新，请重新读取", 412)
            item.source_preflight = GapSourceCheck(**checks)
            return item, None, False
        material = sha(canonical([str(form.analysis_set_id), form.graph_key, form.gap_id, form.gap_key,
                                 sorted(set(locators))]))

        def save():
            nonlocal dispatch
            if ctx.graph_version != form.base_graph_version:
                raise DomainError("VKS_VERSION_CONFLICT", "图谱已更新，请重新读取", 412)
            saved_version = ctx.graph_version
            if additions or (form.progress_note and form.progress_note != item.progress_note):
                proposed = deepcopy(record)
                entry = proposed.setdefault("gap_materials", {}).setdefault(
                    item.key, {"evidence": []},
                )
                entry["evidence"].extend(additions)
                if form.progress_note:
                    entry["progress_note"] = form.progress_note
                if additions:
                    proposed.setdefault("gap_statuses", {})[item.key] = "待验证"
                entries = _append_history(service, s, actor, pid, active, record, origin, item)
                if not update_graph_workspace(service, s, pid, actor.id, [proposed], kind="graph.gap_evidence",
                                              review_entries=entries):
                    raise DomainError("VKS_VERSION_CONFLICT", "工作区已变化，未保存补证", 412)
                _guard_materials(before, overview(graphs, s, actor, pid, form, include_checklist=False), form, additions)
                _, updated = authoring._read(s, actor, pid, form.graph_key, form.release_id, writing=not ctx.write_conflict)
                saved_version = updated.graph_version
            if not form.reassess:
                return {}
            if not additions:
                # A fresh base or UUID cannot turn an alias into another send.
                # Old saves without an intent have no provable delivery state.
                prior = s.scalar(select(Idempotency).filter_by(
                    project_id=pid, actor_id=actor.id, operation="graph.gaps.evidence",
                ).where(
                    Idempotency.response_json["material"].as_string() == material,
                ).order_by(Idempotency.created_at.desc()).limit(1))
                return {"operation_id": prior.response_json["operation_id"]} if prior else {}
            review = GapReview(analysis_set_id=form.analysis_set_id, graph_key=form.graph_key,
                               gap_ids=[form.gap_id], operation_id=form.operation_id or uuid4())
            key = str(review.operation_id)
            operation = "graph.gaps.review"
            body = review.model_dump(mode="json", exclude={"resume_token"})
            service._idempotency_lock(s, actor, pid, operation, key)
            if service._idempotency_record(s, actor, pid, operation, key, sha(canonical(body))):
                raise DomainError("VKS_IDEMPOTENCY_CONFLICT", "该操作编号已用于其他核实请求", 409)
            binding = {"release_id": str(form.release_id), "gap_key": form.gap_key, "graph_version": saved_version,
                       "billing_cursor": billing_cursors(s, pid, form.graph_key, [form.gap_id])[form.gap_id]}
            if ctx.write_conflict:
                binding["live_revision_id"] = record["revision_id"]
            service.idem(s, actor, pid, operation, key, body, lambda: {
                **pending(review, evidence_pending=True), "evidence_binding": binding,
            })
            dispatch = True
            return {"operation_id": key, "material": material}

        intent = service.idem(s, actor, pid, "graph.gaps.evidence", request_key, payload, save)
    with graphs.reading.db() as s:
        result = find_gap(overview(graphs, s, actor, pid, form), form)
    return result, intent.get("operation_id"), dispatch


class PreparedReview(NamedTuple):
    dependencies: dict
    record: dict
    requests_by_key: dict
    citation_indexes: dict
    supplements: dict
    blockers: dict

    @property
    def identity_by_key(self):
        return self.record["gap_ids"]


@stage("gap_prepare")
def prepare(graphs, s, actor, pid, form, config, *, view=None):
    from .graph_read_facts import read_facts
    from .reading import review_policy_scope

    with review_policy_scope(s), read_facts(s, pid, actor=actor, aid=str(form.analysis_set_id)):
        return _prepare(graphs, s, actor, pid, form, config, view=view)


def source_blockers(graphs, s, actor, pid, form, config):
    """Negative preflight only. No evidence or decision can be reused for a write."""
    from .graph_read_facts import read_facts
    from .reading import review_policy_scope

    with review_policy_scope(s), read_facts(s, pid, actor=actor, aid=str(form.analysis_set_id)):
        return _prepare(graphs, s, actor, pid, form, config, only_sources=True)


def _prepare(graphs, s, actor, pid, form, config, *, view=None, only_sources=False):
    from .graph_review_binding import semantic_prior
    service = graphs.links.service
    service.require(s, actor, pid, "knowledge:edit")
    aid = str(form.analysis_set_id)
    if view is None:
        view = overview(graphs, s, actor, pid, form)
    selected = graphs._selected_graphs(s, actor, pid, None, aid)
    if not selected:
        raise DomainError("VKS_INVALID_SCOPE", "请先将图谱接入版本管理", 409)
    tree, root = selected
    loaded = graphs._load_selection(s, actor, pid, selected, form.graph_key, narrow=True)
    if not loaded:
        raise missing()
    record = tree.record(tree.find(pid, root, "graphs", form.graph_key))
    from .graph_gap_materials import project

    projection = project(graphs, s, actor, pid, record, loaded[4])
    graph = projection.graph
    from .graph_review_identity import review_selection

    record = review_selection(service, s, pid, record)
    identities = record.get("gap_ids", {})
    analysis, _ = graphs.reading.baseline(s, actor, pid, analysis_set_id=aid, graph=True)
    choices, _ = graphs.reading.selections(s, analysis, None)
    current = graphs._evidence(s, actor, pid, choices, graph.evidence)
    graph_keys = {r.key for r in graph.evidence}
    conflicts = {edge.key for edge, _, _ in branch_conflicts(graph)}
    problems = {}
    # Validate the inputs for each question independently. An unrelated hidden
    # step cannot authorize a partial decision or prevent a complete one.
    stale = set()
    items = {g.gap_id: g for m in view.modules if m.graph_key == form.graph_key for g in m.gaps}
    if any(identities.get(g.key) != identity for identity, g in items.items()):
        raise DomainError("VKS_STATE_CONFLICT", "问题身份无法唯一核对", 409)
    if set(form.gap_ids) - items.keys():
        raise missing()
    targets = {
        g.key for g in items.values()
        if g.gap_id in form.gap_ids or not form.gap_ids and g.status != "已核实" and not g.recovery_checks and not (
            g.status == "待补资料" and record.get("gap_judgments", {}).get(g.key, {}).get("answerability") == "insufficient"
        )
    }
    from .graph_gap_context import ReviewContext

    paths = ReviewContext(graph)
    scopes = {graph_gap_key(form.graph_key, gap): paths.scope(gap) for gap in graph.gaps
              if graph_gap_key(form.graph_key, gap) in targets}
    proofs = proof_map(record)
    required = {k for key, (_, inputs) in scopes.items() for k in (*inputs, *proof_keys(proofs.get(key)))}
    candidates = {k: ref for k, ref in projection.evidence.items() if k in required and k not in current}
    fragments = {}
    moved = aligned_sources(graphs, s, actor, pid, choices, candidates, fragments=fragments) if candidates else {}
    current.update(moved)
    target_kinds = {g.key: g.target_kind for g in items.values()}
    source_context, source_problems, blockers = {}, {}, {}
    linked, blocked, unresolved = linked_materials(
        graphs, s, actor, pid, graph, targets, choices, config, record, current,
        source_context=source_context, source_problems=source_problems,
    ) if targets else ({}, set(), set())
    if not form.gap_ids:
        # A declined historical proof can be skipped without a new charge.
        # An unreadable proof must still produce a permission failure when
        # there is no independent work; never report a successful empty batch.
        blocked.update(g.key for g in items.values() if "source_unproven" in g.recovery_checks)
    for key in unresolved:
        stale.add(key)
        blockers[key] = "unresolved_association"
        problems[key] = source_problems.get(key) or "无法完整核对补充资料的问题、页面及子章节，请检查原关联和当前适用范围。"
    blocked.update(unresolved)
    changed = set()
    readable = review_evidence(graphs, s, actor, pid, choices, record, current, changed=changed)
    selected_ids = set(choices.values())
    # A note can prove continuity for one question only. Never add these
    # aliases to the graph-wide moved set or a sibling could use the note.
    notes_by_key = {}
    if candidates.keys() - moved.keys():
        from .graph_review_notes import review_note_inputs

        for gap in graph.gaps:
            key = graph_gap_key(form.graph_key, gap)
            if key not in targets or key in blocked:
                continue
            missing_refs = {n: candidates[n] for n in scopes[key][1] if n in candidates and n not in moved}
            if missing_refs:
                notes_by_key[key] = review_note_inputs(graphs, s, actor, pid, aid, choices, graph, gap, missing_refs)
    for key in targets:
        prior = record.get("gap_judgments", {}).get(key, {})
        linked_keys = {citation.key for citation, _ in linked.get(key, ())}
        anchors = {anchor_key(key, k) for k in current.keys() | notes_by_key.get(key, {}).keys()}
        linked_keys.update(anchors)
        for ref in prior.get("supplements", ()):
            # A newer readable graph input must not bypass a hidden review anchor.
            # A genuinely changed anchor can only be reassessed from the new input.
            if ref["key"] in anchors and ref["key"] not in readable and ref["key"] not in changed:
                blocked.add(key)
            if ref["document_revision_id"] in selected_ids and (
                ref["key"] not in readable or ref["key"] not in linked_keys
            ):
                blocked.add(key)
    requests, citations, supplements = {}, {}, {}
    for gap in graph.gaps:
        key = graph_gap_key(form.graph_key, gap)
        if key not in targets or key in blocked:
            continue
        if key in requests:
            raise DomainError("VKS_STATE_CONFLICT", "同一问题存在重复记录，请先合并", 409)
        context, inputs = scopes[key]
        keys = dict.fromkeys((*inputs, *proof_keys(proofs.get(key))))
        if any(k not in projection.evidence for k in keys):
            blocked.add(key)
            continue
        notes = notes_by_key.get(key, {})
        outdated = [k for k in keys if k not in current and k not in notes]
        if outdated:
            stale.add(key)
            blockers[key] = "outdated_reference"
            problems[key] = "需核对当前版本的引用 " + "、".join(outdated[:6]) + "，请在编辑稿检查旧引文与章节。"
            continue
        conflict = next((edge.key for edge in paths.paths.get(gap.target_key, ()) if edge.key in conflicts), None)
        if conflict:
            problems[key] = f"请先处理核实路径上的条件分支冲突 {conflict}。"
            continue
        from .graph_review_policy import (
            annotation_exclusion,
            contains_excluded,
            optional_annotations,
            prune_annotations,
        )

        required = set(gap.evidence_keys) | set(proof_keys(proofs.get(key)))
        required.update(record.get("gap_judgments", {}).get(key, {}).get("members", ()))
        optional = optional_annotations(context, required)
        excluded = {}
        restricted = []
        index = CitationIndex()
        for k in keys:
            ref = notes.get(k) or current[k]
            doc, section = (s.get(Revision, str(rid)) for rid in (ref.document_revision_id, ref.section_revision_id))
            exclusion = annotation_exclusion(
                s, pid, doc, section, ref, optional, context, allow_source=config["allow_source"],
                independent=gap.evidence_keys or linked.get(key),
            )
            if exclusion == "blocked":
                problems[key] = f"当前模型策略禁止发送依据 {k}，请核对资料策略。"
                blocked.add(key)
                break
            if exclusion:
                excluded[k] = ref.claim
                if exclusion == "restricted":
                    restricted.append(ref.claim)
                continue
            claim = ref.claim if k in gap.evidence_keys else None
            if k in moved or k in notes:
                alias = anchor_key(key, k)
                if alias in graph_keys:
                    raise DomainError("VKS_INVALID_EVIDENCE", "核实引用与图谱证据键重复", 422)
                pin = GraphEvidenceInput(
                    key=alias, document_revision_id=ref.document_revision_id, section_revision_id=ref.section_revision_id,
                    content_sha256=section.content_sha256, claim=ref.claim,
                )
                supplements.setdefault(key, []).append(pin.model_dump(mode="json"))
                # Both names bind the same model input. Prefer the current pin for the returned quote.
                index.add(alias, section.id, section.content, claim=claim, document=doc.id)
                claim = None
            index.add(k, section.id, section.content, claim=claim, document=doc.id)
        if key in blocked:
            continue
        for citation, excerpt in linked.get(key, []):
            if citation.key in current:
                raise DomainError("VKS_INVALID_EVIDENCE", "补充资料引用键与图谱证据重复", 422)
            if citation.key in index.inputs:
                continue
            chapter = s.get(Revision, str(citation.section_revision_id))
            index.add(citation.key, chapter.id, excerpt, original=chapter.content, document=citation.document_revision_id)
            supplements.setdefault(key, []).append(citation.model_dump(mode="json"))
        prune_annotations(context, excluded)
        # Never allow a second copy in a path, action, focus or another chapter.
        if restricted and (not index.excerpts or contains_excluded(
            [context, index.excerpts, gap.question, gap.missing_evidence], restricted
        )):
            blocked.add(key)
            continue
        context["target_kind"] = target_kinds[key]
        item = cited_item(s, gap, context, index, linked.get(key, ()), source_context.get(key, ()))
        if item is None:
            blocked.add(key)
            continue
        contextual = notes.keys() | (fragments.keys() & index.inputs.keys())
        if contextual:
            held = {f"C{index.inputs[k] + 1}" for k in contextual}
            item["context_only"] = sorted(held.union(item.get("context_only", ())), key=lambda c: int(c[1:]))
        if (key in source_context or contextual) and len(item.get("context_only", ())) == len(index.excerpts):
            stale.add(key)
            blockers[key] = "note_only" if notes else "context_only"
            problems[key] = ("当前可定位的章节仅供参考，其中的维护笔记不能代替独立的原始依据。" if notes else
                             "原关联可定位，但业务范围已扩大，旧资料仅供参考，请补充当前范围的依据。")
            continue
        citations[key] = index
        requests[key] = dict(key=key, **item)
    if only_sources:
        return {gap_id for gap_id in form.gap_ids if items[gap_id].key in blockers}
    if len(targets) == 1 and problems:
        key, message = next(iter(problems.items()))
        if key in stale:
            raise DomainError("VKS_EVIDENCE_STALE", message, 412, {"source_issue": blockers[key]})
        if key in blocked:
            raise DomainError("VKS_FORBIDDEN", message, 403)
        raise DomainError("VKS_STATE_CONFLICT", message, 409)
    if problems and not requests and not (stale or blocked):
        raise DomainError("VKS_STATE_CONFLICT", next(iter(problems.values())), 409)
    if stale and not requests:
        raise DomainError("VKS_EVIDENCE_STALE", "请先对齐当前文档修订和图谱引用", 412)
    if blocked and not requests:
        raise DomainError("VKS_FORBIDDEN", "核实依据不可完整读取或发送，本次未写入模型结论", 403)
    skipped = {k: "核实依据不可完整读取或发送，本次已跳过。" for k in blocked}
    skipped.update({k: "依据修订已变化，请更新图谱引用后重新核实。" for k in stale})
    skipped.update(problems)
    # Fence the inputs and prior result of each selected question. The workspace
    # root also advances for unrelated graphs and other questions in a batch.
    # A change in the selected document set changes the scope of the review.
    # Revision checks within that set are specific to the actual sources below.
    documents = frozenset(s.scalars(select(Entity.id).where(
        Entity.project_id == pid, Entity.type == "document",
    ))).intersection(choices)
    dependencies = {}
    by_key = {gap.key: gap for gap in items.values()}
    for key in requests:
        refs = {k: current[k] for k in citations[key].inputs if k in current}
        refs.update({k: ref for k, ref in notes_by_key.get(key, {}).items() if k in citations[key].inputs})
        dependencies[key] = (graph.title, graph.menu, graph.default_scenario_key, documents, refs,
                             semantic_prior(record, key, by_key[key]))
    return PreparedReview(dependencies, record, requests, citations, supplements, skipped)


def same_question(before, after, key):
    return (key in before[3] and key in after[3]
            and tuple(before[3][key].inputs) == tuple(after[3][key].inputs)
            and all(before[i].get(key) == after[i].get(key) for i in (0, 2, 3, 4)))


_COVERAGE_MESSAGES = {
    "scope_requirement": "需逐项引用所问适用范围内的直接依据",
    "unsupported_quote": "每条引文均须提供有效且一致的业务依据",
    "specification": "引文需覆盖问题列出的全部对象和要求的细节",
    "server_validation": "引文需明确服务端对所问业务对象执行的校验",
    "recovery": "引文需说明所问的异常后回查操作及适用的服务端处理",
    "requirement": "引文需对应所问的业务条件、操作或度量",
    "non_business": "引文中含不能支持本题的非业务内容",
}


_DIAGNOSTIC_FIELDS = (
    "missing_checks", "citation_index", "evidence_id", "fact_issue", "actual_length", "allowed_length",
    "first_issue", "correction_attempted", "correction_failure_reason", "chapter_id",
    "quote_start", "quote_end", "measurement_index", "measurement_kind", "measurement_mismatch", "coverage_issue",
)


class ReviewRun:
    """Track dispatch separately for each question, including bounded corrections."""

    def __init__(self, operation_id):
        self.operation_id = operation_id
        self.queue_only = False
        self.scope = {}
        self.bindings = {}
        self.generation = 0
        self.legacy = False
        self.evidence_binding = None
        self.intent = {}
        self.preparation_head = None
        self.preparation_cursors = {}
        self.restored = set()
        self.receipts: dict[str, GraphReviewReceipt] = {}
        self.diagnostics = {}
        self.plan = {}
        self.expected = None
        self.paused = None
        self.isolate_unsent = False
        self.reconciled_attempts = []
        self.unfinished = set()
        self.blockers = {}

    def ensure_owner(self, row):
        if not row or row.response_json.get("generation", 0) != self.generation:
            raise DomainError("VKS_STATE_CONFLICT", "本次续跑已失效，请查询原操作。", 409)

    def bind_result(self, identity, view, *, commit_id=None):
        from .graph_review_binding import projection

        binding = self.bindings.get(identity)
        if not binding:
            return
        for module in view.modules:
            for gap in module.gaps:
                if gap.gap_id == identity and gap.key == binding["gap_key"]:
                    binding["result_digest"] = projection(gap)
                    if commit_id:
                        binding["result_commit_id"] = str(commit_id)
                    return

    def isolate(self, identity, code):
        if identity:
            self.unfinished.add(identity)
            self.blockers[identity] = code
            # A locally blocked item is not part of a connection checkpoint.
            self.plan.pop(identity, None)

    def pause_fields(self):
        return {"paused": self.paused} if self.paused else {}

    def locate(self, identity, exc):
        # Only protocol IDs and server-controlled values may survive a replay.
        fields = ("citation_issue", "selected_references", "missing_scope_indexes", *_DIAGNOSTIC_FIELDS)
        self.diagnostics[identity] = {k: exc.details[k] for k in fields if k in exc.details}

    def diagnostic_fields(self, *, terminal=False):
        from .graph_review_resume import lease

        result = {"scope": self.scope, "generation": self.generation, "bindings": self.bindings}
        if self.isolate_unsent:
            result["isolate_unsent"] = True
        if self.reconciled_attempts:
            result["reconciled_attempts"] = self.reconciled_attempts
        if self.restored:
            result["restored"] = sorted(self.restored)
        if self.plan and not terminal:
            result["lease"] = lease(self.plan)
        if self.diagnostics:
            result["citation_diagnostics"] = self.diagnostics
        if self.blockers:
            result["gap_blockers"] = dict(self.blockers)
        return result

    def public_log(self):
        # Never persist a projection, source counts or model text for replay.
        return {
            key: row.model_dump(mode="json", exclude={"chapter_count", "focused_references"})
            for key, row in self.receipts.items()
        }

    def attach(self, view):
        from .graph_review_binding import matches_item

        for module in view.modules:
            for gap in module.gaps:
                if not matches_item(self.bindings, gap):
                    continue
                if self.blockers.get(gap.gap_id) == "already_evaluated":
                    gap.review_notice = "相同输入已有评估记录，未重复调用。请核对历史，确需重评时可单独选题。"
                elif self.blockers.get(gap.gap_id) == "uncertain_send":
                    gap.review_notice = "本题发送结果未确认，已隔离，请核对原操作和用量，禁止重发。"
                elif gap.gap_id in self.unfinished and not gap.review_notice:
                    gap.review_notice = "此前未完成，需单独核对。"
                if gap.gap_id in self.receipts:
                    gap.review_receipt = self.receipts[gap.gap_id]
        return view


def review_log(data):
    # Normalize older checkpoints for display only. A dispatch reservation
    # cannot prove either delivery or non-delivery.
    reviews = {}
    for key, entry in data.get("reviews", {}).items():
        if entry["model_calls"] and entry["outcome"] in ("not_sent", "unconfirmed"):
            conflict = (data.get("code") == "VKS_VERSION_CONFLICT"
                        and data.get("gap_blockers", {}).get(key) != "uncertain_send")
            entry = {**entry, "outcome": "failed" if conflict else "unconfirmed"}
        reviews[key] = entry
    return reviews


def operation_state(row):
    from .graph_review_resume import pending_intent

    data = row.response_json
    reviews = review_log(data)
    sent = any(r["model_calls"] for r in reviews.values())
    written = any(r["outcome"] == "written" for r in reviews.values())
    state = data.get("state", "unconfirmed")
    if data.get("completed"):
        outcomes = {r["outcome"] for r in reviews.values()}
        if "unconfirmed" in outcomes:
            state = "unconfirmed"
        elif not data.get("unfinished") and data.get("restored") and not written:
            state = "satisfied_by_restore"
        elif data.get("unfinished") or not written:
            state = "rejected" if outcomes == {"rejected"} else "failed"
        else:
            state = "written"
    elif data.get("rejected"):
        state, sent = "rejected", True
    elif data.get("not_sent") or data.get("code") == "VKS_VERSION_CONFLICT":
        state = "failed"
    elif state in ("running", "pending"):
        since = datetime.fromisoformat(data.get("updated_at", row.created_at))
        if datetime.now(UTC) - since >= timedelta(hours=1):
            state = "unconfirmed"
    recovery = recovery_status(data)
    duplicate = "already_evaluated" in data.get("gap_blockers", {}).values()
    prior_unknown = "uncertain_send" in data.get("gap_blockers", {}).values()
    # A resumed suffix can finish or fail independently. Neither transition
    # confirms an older delivery, even on a later version conflict.
    if state not in ("running", "pending") and any(r["outcome"] == "unconfirmed" for r in reviews.values()):
        state, action = "unconfirmed", "reconcile_usage"
    elif data.get("no_work"):
        state = "no_work"
        action = "reconcile_usage" if prior_unknown else "inspect_history" if duplicate else "none"
    elif pending_intent(data):
        state, action = "pending", "resume_unsent"
    elif recovery:
        action = "wait" if recovery["retry_after_seconds"] else "resume_unsent"
    elif state in ("running", "pending"):
        action = "wait"
    elif state == "unconfirmed":
        action = "reconcile_usage"
    elif state not in ("written", "satisfied_by_restore"):
        action = "inspect_history" if sent or duplicate else "reload_scope"
    else:
        action = "none"
    return {
        "next_action": action,
        "operation_id": row.key, "status": state, "request_received": True,
        "model_request_sent": None if state in ("running", "unconfirmed") else sent,
        "result_persisted": written, "safe_to_retry": bool(data.get("not_sent", {}).get("retryable")) and not sent,
        "retry_after_seconds": 30 if action == "wait" else None,
        "last_error": data.get("code") or data.get("not_sent", {}).get("code"),
        **{k: v for k, v in data.get("diagnostics", {}).items() if k not in _DIAGNOSTIC_FIELDS},
        **recovery,
    }


def attach_operation_status(view, row, *, bindings=None):
    from .graph_review_binding import visible_items
    from .graph_review_resume import resumable

    data = row.response_json
    status = view.operation_status = operation_state(row)
    visible = visible_items(view, data) if bindings is None else set(bindings)
    reviews = review_log(data)
    applied = reviews.keys() | set(data.get("restored", []))
    current = bool(applied) and applied <= visible
    outcomes = {k: "satisfied_by_restore" for k in data.get("restored", []) if k in visible}
    if outcomes:
        status["item_outcomes"] = outcomes
    # A matching scope makes the transport receipt visible. Only a written
    # decision or an exact restoration can be the current business result.
    effective = current and status["status"] != "unconfirmed" and bool(
        outcomes or any(r["outcome"] == "written" for r in reviews.values())
    )
    status.update(scope_match=bool(data.get("scope")), effective_now=effective)
    if data.get("evidence_binding") and status["next_action"] == "resume_unsent":
        ids = data["scope"]["gap_ids"]
        if not any(g.gap_id in ids and g.key == data["evidence_binding"]["gap_key"] for m in view.modules for g in m.gaps):
            status["next_action"] = "reload_scope"
        # Never advise a fresh operation. An explicit original operation_id
        # and the original selection are required even before any dispatch.
        status["safe_to_retry"] = False
    if not data.get("scope"):
        status.update(scope_unverified=True, next_action="inspect_history", safe_to_retry=False)
    elif applied and not current:
        status["safe_to_retry"] = False
        if status["next_action"] == "none":
            status["next_action"] = "inspect_history"
    if current:
        status.update(data.get("diagnostics", {}))
    checkpoint = resumable(data)
    if checkpoint:
        ids = [k for k in checkpoint["remaining"] if k in visible]
        if data.get("isolate_unsent"):
            # Older clients automatically consume resume_token. Only a caller
            # explicitly choosing the isolated suffix may advance this operation.
            from .graph_review_resume import isolated_suffix

            status.pop("resume_token", None)
            if ids and len(ids) == len(checkpoint["remaining"]) and isolated_suffix(data, checkpoint["remaining"]):
                status.update(isolated_resume_token=checkpoint["token"], isolated_gap_ids=ids)
        else:
            status["resume_gap_ids"] = ids
            if not ids:
                status.pop("resume_token", None)
                status.update(next_action="reload_scope", safe_to_retry=False)
    for field in ("citation_diagnostics", "gap_blockers"):
        values = {k: v for k, v in data.get(field, {}).items() if k in visible}
        if field == "citation_diagnostics" and values:
            from .graph_answer_coverage import scope_labels

            questions = {g.gap_id: g for module in view.modules for g in module.gaps}
            for identity, diagnostic in values.items():
                gap = questions.get(identity)
                if gap and (indexes := diagnostic.get("missing_scope_indexes")):
                    labels = scope_labels(gap.question, gap.missing_evidence, indexes)
                    values[identity] = {**diagnostic, "missing_scope_requirements": labels}
        if values:
            status[field] = values


def _replay(graphs, s, actor, pid, form, view, row, run):
    from .graph_review_binding import authorized_bindings

    data = row.response_json
    prepared = {}
    run.bindings = authorized_bindings(graphs, s, actor, pid, form, view, data, prepare, prepared=prepared)
    run.unfinished = set(data.get("unfinished", []))
    run.blockers = dict(data.get("gap_blockers", {}))
    run.receipts = {k: GraphReviewReceipt.model_validate(v) for k, v in review_log(data).items()}
    attach_operation_status(view, row, bindings=run.bindings)
    from .graph_review_resume import check_status

    status = view.operation_status
    if status["effective_now"]:
        from .graph_review_binding import current_authority

        if not current_authority(graphs, s, actor, pid, form, data, run.bindings, prepared):
            status.update(effective_now=False, safe_to_retry=False)
            if status["next_action"] == "none":
                status["next_action"] = "inspect_history"
    check_status(graphs, s, actor, pid, form, data, view)
    from .graph_review_usage import attach_usage

    attach_usage(graphs.links.service, s, actor, row, status, run.bindings, prepared)
    return run.attach(view)


@stage("gap_status")
def review_status(authoring, actor, pid, form):
    from .graph_read_facts import read_facts

    observe("gap_status_requests")
    if not form.operation_id:
        raise DomainError("VKS_INVALID_INPUT", "查核实状态需要 operation_id", 422)
    with authoring.graphs.reading.db() as s, read_facts(s, pid, actor=actor, aid=str(form.analysis_set_id)):
        authoring.graphs.links.service.require(s, actor, pid, "knowledge:edit")
        row = s.scalar(select(Idempotency).filter_by(
            project_id=pid, actor_id=actor.id, operation="graph.gaps.review", key=str(form.operation_id),
        ))
        from .graph_review_binding import matches_scope

        if not row or not matches_scope(row, form):
            raise missing()
        view = overview(authoring.graphs, s, actor, pid, form)
        return _replay(authoring.graphs, s, actor, pid, form, view, row, ReviewRun(form.operation_id))


def reassess(authoring, actor, pid, form, *, queue_only=False):
    from uuid import uuid4

    from .graph_review_binding import authorized_bindings, scope
    from .graph_review_resume import claim_intent, pending_intent, preparing

    if form.reconcile_attempt_id:
        if form.resume_token or not form.operation_id or form.status_only or queue_only:
            raise DomainError("VKS_INVALID_INPUT", "对账须单独指定原操作和尝试编号", 422)
        from .graph_review_usage import reconcile

        return reconcile(authoring, actor, pid, form)
    if form.resume_token and (not form.operation_id or form.status_only):
        raise DomainError("VKS_INVALID_INPUT", "续跑需要原操作编号，不能与状态查询同时使用。", 422)
    if form.status_only:
        return review_status(authoring, actor, pid, form)
    observe("gap_queue_requests" if queue_only else "gap_reassessment_requests")
    run = ReviewRun(form.operation_id or uuid4())
    run.scope = scope(form)
    run.queue_only = queue_only
    # Persist intent before any external send. Never cache a privileged projection.
    from .service import canonical, sha

    service = authoring.graphs.links.service
    operation, key = "graph.gaps.review", str(run.operation_id)
    payload = form.model_dump(mode="json", exclude={"resume_token"})
    payload["operation_id"] = key
    digest = sha(canonical(payload))
    with authoring.generator._write_session(pid) as s:
        service.require(s, actor, pid, "knowledge:edit")
        service._idempotency_lock(s, actor, pid, operation, key)
        receipt = service._idempotency_record(s, actor, pid, operation, key, digest)
        if queue_only and receipt:
            view = overview(authoring.graphs, s, actor, pid, form)
            return _replay(authoring.graphs, s, actor, pid, form, view, receipt, run)
        if form.resume_token:
            previous = receipt.response_json if receipt else {}
            run.expected = claim(receipt, form.resume_token)
            run.generation = receipt.response_json["generation"]
            run.legacy = receipt.response_json["lease"]["version"] != 2
            run.bindings = deepcopy(previous.get("bindings", {}))
            run.restored = set(previous.get("restored", []))
            run.isolate_unsent = previous.get("isolate_unsent", False)
            run.reconciled_attempts = list(previous.get("reconciled_attempts", []))
            run.unfinished = set(previous.get("unfinished", [])) - run.expected.keys()
            run.receipts = {k: GraphReviewReceipt.model_validate(row) for k, row in previous["reviews"].items()}
            run.diagnostics = previous.get("citation_diagnostics", {})
            run.blockers = dict(previous.get("gap_blockers", {}))
            from .graph_review_resume import stale_billing

            uncertain = set()
            stale = stale_billing(s, pid, form.graph_key, previous, run.expected, uncertain=uncertain)
            if stale == run.expected.keys():
                raise DomainError("VKS_STATE_CONFLICT", "原断点的发送记录已变化，请核对用量", 409)
            for item in stale:
                run.isolate(item, "uncertain_send" if item in uncertain else "billing_advanced")
            run.expected = {k: v for k, v in run.expected.items() if k not in stale}
            form = form.model_copy(update={"gap_ids": list(run.expected)})
        elif receipt and pending_intent(receipt.response_json):
            # Evidence commit reserved this operation. The project write lock
            # allows exactly one consumer to advance it to the pending state.
            run.evidence_binding = receipt.response_json.get("evidence_binding")
            run.intent = receipt.response_json
            run.preparation_head = receipt.response_json.get("preparation_head")
            run.preparation_cursors = receipt.response_json.get("preparation_cursors", {})
            claim_intent(receipt)
            run.generation = receipt.response_json["generation"]
        elif receipt and (failure := receipt.response_json.get("not_sent")):
            raise DomainError(failure["code"], "上次请求未发送，请查询原操作的续跑状态。", failure["status"],
                              {"operation_status": operation_state(receipt)})
        elif receipt:
            if failure := receipt.response_json.get("rejected"):
                view = overview(authoring.graphs, s, actor, pid, form)
                allowed = authorized_bindings(authoring.graphs, s, actor, pid, form, view, receipt.response_json, prepare)
                if not any(k in allowed and v["outcome"] == "rejected" for k, v in review_log(receipt.response_json).items()):
                    raise DomainError("VKS_VERSION_CONFLICT", "原问题或依据已变化，请回读当前范围。", 412)
                raise DomainError(
                    receipt.response_json.get("code", "VKS_INVALID_EVIDENCE"),
                    "上次模型回复未通过校验，未写入核实结论。请先检查拒绝原因与用量，不要重复提交。",
                    receipt.response_json.get("status", 422),
                    {"review_receipt": failure, "citation_issue": failure["citation_issue"],
                     **receipt.response_json.get("diagnostics", {})},
                )
            if receipt.response_json.get("code") == "VKS_VERSION_CONFLICT":
                raise DomainError("VKS_VERSION_CONFLICT", "核实版本已变化，请回读原操作并核对当前依据。", 412,
                                  {"operation_status": operation_state(receipt)})
            if not receipt.response_json.get("completed"):
                raise DomainError("VKS_STATE_CONFLICT", "核实进行中或发送结果未确认，请用 status_only 查询", 409,
                                  {"operation_status": operation_state(receipt)})
            view = overview(authoring.graphs, s, actor, pid, form)
            return _replay(authoring.graphs, s, actor, pid, form, view, receipt, run)
        if not receipt:
            from .knowledge_assessments import model_fingerprint

            view = overview(authoring.graphs, s, actor, pid, form)
            items = {g.gap_id: g for m in view.modules for g in m.gaps}
            policy = model_fingerprint(gap_model_config(service, actor, pid, session=s))
            initial = service.idem(s, actor, pid, operation, key, payload, lambda: preparing(s, pid, form, items, policy))
            run.intent = initial
            run.preparation_head = initial.get("preparation_head")
            run.preparation_cursors = initial.get("preparation_cursors", {})
    try:
        result = run.attach(_reassess(authoring, actor, pid, form, run))
        if queue_only and run.plan:
            return review_status(authoring, actor, pid, form)
    except Exception as error:
        exc = error if isinstance(error, DomainError) else DomainError(
            "VKS_INTERNAL_ERROR", "核实异常，请用原操作编号查询状态。", 500,
        )
        with authoring.generator._write_session(pid) as s:
            receipt = service._idempotency_record(s, actor, pid, operation, key, digest)
            run.ensure_owner(receipt)
            if not receipt.response_json.get("completed") or receipt.response_json.get("rejected"):
                outcome = {"reviews": run.public_log(), "unfinished": sorted(run.unfinished), "code": exc.code, "status": exc.status}
                outcome.update(run.diagnostic_fields(terminal=True))
                outcome.update(run.pause_fields())
                if exc.code == "VKS_DEPENDENCY_UNAVAILABLE":
                    outcome["diagnostics"] = {k: exc.details[k] for k in ("failure_class", "connection_attempts", "upstream_status")
                                              if k in exc.details}
                diagnostics = {k: exc.details[k] for k in _DIAGNOSTIC_FIELDS if k in exc.details}
                if diagnostics:
                    outcome["diagnostics"] = diagnostics
                if isinstance(exc, ReplyRejected):
                    outcome["rejected"] = exc.details["review_receipt"]
                elif run.paused:
                    outcome["state"] = "failed"
                    if not any(row.model_calls for row in run.receipts.values()):
                        outcome["not_sent"] = {"code": exc.code, "status": exc.status}
                elif not any(row.model_calls for row in run.receipts.values()):
                    outcome["not_sent"] = {"code": exc.code, "status": exc.status}
                    outcome["not_sent"]["retryable"] = (
                        isinstance(exc, ModelNotSent) and exc.code == "VKS_DEPENDENCY_UNAVAILABLE"
                        and (exc.retryable or not exc.details.get("failure_class"))
                    )
                elif exc.code == "VKS_VERSION_CONFLICT":
                    outcome["state"] = "failed"
                else:
                    outcome["state"] = "unconfirmed"
                receipt.response_json = outcome
                exc.details["operation_status"] = operation_state(receipt)
                if exc.details["operation_status"]["next_action"] == "reconcile_usage":
                    exc.retryable = False
                    exc.message = "发送结果未确认，请用原操作编号核对回执和用量，禁止重发。"
        if exc is error:
            raise
        raise exc from error
    with authoring.generator._write_session(pid) as s:
        receipt = service._idempotency_record(s, actor, pid, operation, key, digest)
        run.ensure_owner(receipt)
        receipt.response_json = {
            "completed": True, "reviews": run.public_log(), **run.diagnostic_fields(terminal=True), **run.pause_fields(),
            "unfinished": sorted(run.unfinished | {g.gap_id for m in result.modules for g in m.gaps if g.review_notice}),
        }
        if (not run.receipts and not run.restored and not run.plan
                and set(run.blockers.values()) <= {"already_evaluated", "uncertain_send"}):
            receipt.response_json = dict(receipt.response_json, no_work=True)
            attach_operation_status(result, receipt)
        elif run.paused or run.diagnostics or run.blockers or run.restored or receipt.response_json["unfinished"]:
            attach_operation_status(result, receipt)
    return result


@stage("gap_reassessment")
def _reassess(authoring, actor, pid, form, run):
    graphs = authoring.graphs
    service = graphs.links.service
    with graphs.reading.db() as session:
        service.require(session, actor, pid, "knowledge:edit")
    config = gap_model_config(service, actor, pid)

    from .graph_review_binding import context_digest, projection, restoration_digest, restored
    from .graph_review_recovery import historical_decision, recoverable
    from .graph_review_resume import (
        check_preparation,
        isolate_timeout,
        pending_questions,
        prepare_visible,
        prior_deliveries,
        stage_plan,
    )
    from .knowledge_assessments import model_fingerprint

    with graphs.reading.db() as s:
        if run.preparation_head:
            check_preparation(s, pid, run.preparation_head)
        view = overview(graphs, s, actor, pid, form)
        items = {gap.gap_id: gap for module in view.modules for gap in module.gaps}
        if run.expected is not None:
            for identity in run.expected.keys() - items.keys():
                run.isolate(identity, "not_available")
            visible = [k for k in run.expected if k in items]
            if not visible:
                # An empty gap_ids list means "all open questions".
                raise DomainError("VKS_VERSION_CONFLICT", "原断点没有可见的问题。", 412)
            form = form.model_copy(update={"gap_ids": visible})
        initial = prepare_visible(prepare, graphs, s, actor, pid, form, config, view, items)
        if run.evidence_binding:
            from .graph_review_dispatch import verify_evidence_binding

            verify_evidence_binding(authoring, s, actor, pid, form, initial, run.evidence_binding)
        run.plan = plan(initial, config)
        if run.expected is not None:
            check = plan(initial, config, legacy=True) if run.legacy else run.plan
            matching = {k for k, digest in check.items() if run.expected.get(k) == digest}
            if run.legacy:
                # A lone v1 checksum does not prove the original live state.
                matching = {k for k in matching if run.bindings.get(k, {}).get("scope_digest") == projection(items[k])}
            for identity in run.expected.keys() - matching - run.blockers.keys():
                binding = run.bindings.get(identity, {})
                if restored(graphs, s, actor, pid, form, binding, initial, config, items[identity]):
                    run.restored.add(identity)
                    run.receipts.pop(identity, None)
                    run.plan.pop(identity, None)
                    run.bind_result(identity, view)
                    continue
                run.isolate(identity, "legacy_checkpoint_unproven" if run.legacy else "inputs_changed")
            if not matching and run.expected.keys() & run.restored:
                return view
            if not matching or run.plan.keys() - run.expected.keys():
                raise DomainError("VKS_VERSION_CONFLICT", "断点对应的原文、核实状态或配置已变化。", 412)
        policy = model_fingerprint(config)
        if run.intent.get("prepared_policy", policy) != policy:
            raise DomainError("VKS_VERSION_CONFLICT", "原核实模型配置已变化", 412)
        cursors = run.preparation_cursors
        uncertain = pending_questions(s, pid, initial, run)
        duplicates = prior_deliveries(s, pid, initial, run)
        batch_restore = len(run.plan) > 1 and run.expected is None
        for identity, gap in items.items():
            if gap.key in initial[2] or gap.key in initial[-1]:
                run.bindings.setdefault(identity, {"gap_key": gap.key, "scope_digest": projection(gap),
                                                   "input_digest": run.plan.get(identity)})
                if identity in run.plan:
                    entry = run.bindings[identity]
                    if run.expected is None:
                        if run.evidence_binding and "billing_cursor" in run.evidence_binding:
                            entry["billing_cursor"] = run.evidence_binding["billing_cursor"]
                        elif identity in cursors and run.intent.get("prepared_keys", {}).get(identity) == gap.key:
                            entry["billing_cursor"] = cursors[identity]
                    if "billing_cursor" not in entry:
                        raise DomainError("VKS_STATE_CONFLICT", "缺少原发送依据，请核对历史用量", 409)
                    entry.update(policy=policy, input_digest=run.plan[identity])
                    run.bindings[identity]["context_digest"] = context_digest(initial, gap.key)
                if identity in uncertain:
                    run.isolate(identity, "uncertain_send")
                    initial[2].pop(gap.key)
                    initial[-1][gap.key] = "本题已有未确认请求，请先核对原操作用量。"
                    continue
                decision = None
                if ((batch_restore or identity in duplicates) and identity in run.plan
                        and recoverable(initial[1], gap.key)):
                    decision = historical_decision(graphs, s, actor, pid, form, initial, gap.key)
                    if decision:
                        run.bindings[identity]["restore_digest"] = restoration_digest(initial, config, gap.key, decision)
                if identity in duplicates:
                    if decision:
                        run.bindings[identity]["restore_only"] = True
                    else:
                        run.isolate(identity, "already_evaluated")
                        initial[2].pop(gap.key)
                        initial[-1][gap.key] = "相同输入已有评估记录，未重复调用。"
        if len(initial[2]) <= 1 and not (initial[2] and initial[-1]):
            batch = None
        else:
            batch = {}
            for module in view.modules:
                for gap in module.gaps:
                    if gap.key in initial[-1]:
                        if gap.gap_id not in run.blockers:
                            run.isolate(gap.gap_id, "preflight_blocked")
                    elif gap.key in initial[2] and gap.gap_id not in run.restored:
                        batch[gap.key] = gap.gap_id
    stage_plan(authoring, actor, pid, run)
    if run.queue_only:
        return view
    if batch is None:
        return _review_one(authoring, actor, pid, form, config, initial, run)

    notices = dict(initial[-1])
    stopped = False
    for key, identity in batch.items():
        if identity in run.blockers:
            notices[key] = "断点对应的核实依据已变化，未发送。"
            continue
        if stopped:
            notices[key] = "核实已中断，本题尚未执行。"
            continue
        single = form.model_copy(update={"gap_ids": [identity], "operation_id": None})
        try:
            with graphs.reading.db() as s:
                current = prepare(graphs, s, actor, pid, single, config)
            if not same_question(initial, current, key):
                run.isolate(identity, "inputs_changed")
                notices[key] = "核实依据已变化，请重新读取。"
                continue
            _review_one(authoring, actor, pid, single, config, current, run)
        except DomainError as error:
            notices[key] = error.message if isinstance(error, ReplyRejected) else "本题核实未完成，请检查依据后单独重试。"
            # Only deterministic question-local failures permit another send.
            local = isinstance(error, ReplyRejected) or error.code in {
                "VKS_EVIDENCE_STALE", "VKS_INVALID_EVIDENCE",
            }
            receipt = run.receipts.get(identity)
            if error.code == "VKS_VERSION_CONFLICT" and error.details.get("reason") == "question_changed" and (
                receipt is None or (not receipt.model_calls and receipt.outcome == "not_sent")
            ):
                notices[key] = "本题发送前版本已变化，已隔离，请回读后再核实。"
                local = True
            unknown = receipt is not None and receipt.outcome == "unconfirmed"
            if unknown:
                notices[key] = "本题发送结果未确认，请核对原操作用量，禁止重发。"
                isolate_timeout(run, identity, error)
            stopped = (unknown or not local or error.status in (401, 403) or error.status >= 500
                       or error.code == "VKS_LIMIT_EXCEEDED")
            if not stopped:
                run.isolate(identity, error.code)
                if error.details.get("correction_not_sent"):
                    stopped = True
    with graphs.reading.db() as s:
        view = overview(graphs, s, actor, pid, form)
    for module in view.modules:
        for gap in module.gaps:
            if gap.key in notices:
                gap.review_notice = notices[gap.key]
    return view


@contextmanager
def review_slot(authoring, actor, pid, form, question, identity, item, config, run):
    """Serialize a question across callers without holding a transaction over the model call."""
    from .graph_review_dispatch import claim_slot, release_slot

    with authoring.generator._write_session(pid) as s:
        authoring.graphs.links.service.require(s, actor, pid, "knowledge:edit")
        row = s.scalar(select(Idempotency).filter_by(
            project_id=pid, actor_id=actor.id, operation="graph.gaps.review", key=str(run.operation_id),
        ))
        run.ensure_owner(row)
        slot_id = claim_slot(s, actor, pid, form, question, identity, item,
                             service=authoring.graphs.links.service, config=config, run=run)
    try:
        yield slot_id
    finally:
        with authoring.generator._write_session(pid) as s:
            release_slot(s, slot_id)


def _review_one(authoring, actor, pid, form, config, original, run):
    if not original[2]:
        with authoring.graphs.reading.db() as s:
            return overview(authoring.graphs, s, actor, pid, form)
    question, = original[2]
    identity = original[1].get("gap_ids", {}).get(question)
    if not identity or identity not in run.plan:
        raise DomainError("VKS_STATE_CONFLICT", "缺少可验证的核实计划", 409)
    item = original[2][question]
    with review_slot(authoring, actor, pid, form, question, identity, item, config, run) as slot_id:
        receipt = GraphReviewReceipt(
            operation_id=run.operation_id, model_calls=0, outcome="not_sent",
            focused_references=len(item["focus"]), chapter_count=len(item["excerpts"]),
        )
        run.receipts[identity] = receipt
        try:
            view = _evaluate_one(authoring, actor, pid, form, config, original, slot_id, identity, run)
        except DomainError as exc:
            if isinstance(exc, ModelNotSent) or (isinstance(exc, ReplyRejected) and exc.details.get("correction_not_sent")):
                receipt.model_calls = max(0, receipt.model_calls - 1)
            if isinstance(exc, ReplyRejected):
                run.locate(identity, exc)
                receipt.citation_issue = exc.details["citation_issue"]
                receipt.outcome = "rejected"
                if exc.details.get("correction_not_sent") and isinstance(exc.__cause__, ModelNotSent):
                    # Already billed once. Do not put the rejected question back on the queue.
                    pause(run, identity, exc.__cause__, include_current=False)
            elif not receipt.model_calls:
                receipt.outcome = "not_sent"
                if isinstance(exc, ModelNotSent):
                    pause(run, identity, exc)
            elif exc.code == "VKS_VERSION_CONFLICT":
                receipt.outcome = "failed"
            else:
                receipt.outcome = "unconfirmed"
            if receipt.outcome != "unconfirmed":
                from .graph_review_dispatch import finish_attempt

                outcome = "not_sent" if exc.details.get("correction_not_sent") else receipt.outcome
                with authoring.generator._write_session(pid) as s:
                    finish_attempt(s, slot_id, outcome)
                    # A process exit before the HTTP response must not lose a known outcome.
                    row = s.scalar(select(Idempotency).filter_by(
                        project_id=pid, actor_id=actor.id, operation="graph.gaps.review", key=str(run.operation_id),
                    ))
                    run.ensure_owner(row)
                    reviews = run.public_log()
                    complete = all(reviews.get(k, {}).get("outcome") in {"rejected", "failed", "written"}
                                   for k in run.plan)
                    checkpoint = dict(row.response_json, reviews=reviews, completed=complete,
                                      **run.diagnostic_fields(terminal=complete))
                    checkpoint.update(run.pause_fields())
                    if complete:
                        checkpoint.pop("lease", None)
                        checkpoint["unfinished"] = sorted(run.unfinished | {identity})
                        if receipt.outcome == "failed":
                            checkpoint.update(code=exc.code, status=exc.status)
                        if isinstance(exc, ReplyRejected) and len(reviews) == 1:
                            checkpoint.update(rejected=reviews[identity], code=exc.code, status=exc.status)
                    row.response_json = checkpoint
            # The caller may have lost access since preflight.
            receipt.chapter_count = receipt.focused_references = None
            exc.details["review_receipt"] = receipt.model_dump(mode="json")
            raise
        receipt.outcome = "written"
        return view


def _evaluate_one(authoring, actor, pid, form, config, original, slot_id, identity, run):
    graphs = authoring.graphs
    service = graphs.links.service

    receipt = run.receipts[identity]
    _, _, requests, citations, _, skipped = original

    def check(latest):
        if any(not same_question(original, latest, key) for key in requests):
            raise DomainError("VKS_VERSION_CONFLICT", "核实期间图谱或资料已更新，请重新核实", 412,
                              {"reason": "question_changed"})

    from .graph_review_dispatch import bind_usage, finish_attempt, reserve_attempt

    def checkpoint(s, *, written=False):
        if written:
            finish_attempt(s, slot_id)
        else:
            reserve_attempt(s, slot_id, run.operation_id, identity, attempt=receipt.model_calls + 1)
        if not run.operation_id:
            return
        row = s.scalar(select(Idempotency).filter_by(
            project_id=pid, actor_id=actor.id, operation="graph.gaps.review", key=str(run.operation_id),
        ))
        if not row or row.response_json.get("completed") or not s.get(Idempotency, slot_id):
            raise DomainError("VKS_STATE_CONFLICT", "核实任务已失效", 409)
        run.ensure_owner(row)
        reviews = run.public_log()
        # Stage dispatch and writeback in the transaction. The in-memory
        # failure log must reflect only checkpoints that actually committed.
        if written:
            reviews[identity]["outcome"] = "written"
        else:
            reviews[identity].update(model_calls=receipt.model_calls + 1, outcome="unconfirmed")
        # A crash between the final per-question commit and the outer
        # response must not leave a completed batch with no resumable suffix.
        complete = written and (form.operation_id is not None or (
            bool(run.plan) and all(reviews.get(k, {}).get("outcome") == "written" for k in run.plan)
        ))
        row.response_json = {"state": "running", "updated_at": datetime.now(UTC).isoformat(),
                             "completed": complete, "reviews": reviews, "unfinished": sorted(run.unfinished),
                             **run.diagnostic_fields(terminal=complete)}

    def retry_check():
        with graphs.reading.db() as s:
            if not s.get(Idempotency, slot_id):
                raise DomainError("VKS_STATE_CONFLICT", "核实任务已失效", 409)
            check(prepare(graphs, s, actor, pid, form, config))

    def preflight():
        with authoring.generator._write_session(pid) as s:
            check(prepare(graphs, s, actor, pid, form, config))
            checkpoint(s)
        receipt.model_calls += 1
        receipt.outcome = "unconfirmed"

    from .graph_review_recovery import historical_decision, recoverable

    key, = requests
    recovered = None
    if recoverable(original[1], key):
        with graphs.reading.db() as s:
            recovered = historical_decision(graphs, s, actor, pid, form, original, key)
    if not recovered and run.bindings[identity].get("restore_only"):
        raise DomainError("VKS_STATE_CONFLICT", "历史核实依据已变化，未再次发送。", 409)

    try:
        decisions = {key: recovered} if recovered else evaluate_gap_materials(
            service, actor, pid, list(requests.values()), structured=True,
            expected_config=config, preflight=preflight, retry_check=retry_check,
            on_reserved=lambda s, usage_id: bind_usage(s, slot_id, usage_id), review_slot_id=slot_id,
            on_correction=lambda issue: setattr(receipt, "first_issue", issue),
        )
    except ReplyRejected as exc:
        # Invalid output is never proof of missing business material. Only
        # record uncertainty on an open question, preserving prior judgments.
        key, = requests
        prior = original[1].get("gap_judgments", {}).get(key)
        issue = exc.details["citation_issue"]
        if (receipt.model_calls != 2 or not exc.details.get("correction_attempted")
                or not requests[key]["focus"] or key in proof_map(original[1])):
            raise
        checked = []
        if receipt.first_issue == "missing_fact_check" and exc.checked_references is not None:
            if prior and prior["answerability"] in {"answerable", "conflicting"}:
                raise
            checked = exc.checked_references
            location = ""
            if "citation_index" in exc.details:
                ref = exc.details["evidence_id"]
                source = citations[key].selected.get(ref)
                label = f"{ref} / {source}" if source else ref
                location = f"第 {exc.details['citation_index']} 条引文（{label}）："
            reason = f"反向核对未完成。{location}{exc.message} 本次不能确认资料缺失，请用已有依据重新核实。"
        elif receipt.first_issue == issue == "length" and not prior:
            detail = f"第 {exc.details['citation_index']} 条引文有 {exc.details['actual_length']} 字符"
            reason = f"模型纠正后{detail}，无法核对。请按重点证据编号重新核实，无需重复补证。"
        else:
            raise
        receipt.citation_issue = issue
        run.locate(identity, exc)
        decisions = {key: {
            "answerability": "unknown", "quotes": [q for _, _, q in checked], "_resolved": checked,
            "reason": reason,
        }}
    with authoring.generator._write_session(pid) as s:
        if not s.get(Idempotency, slot_id):
            raise DomainError("VKS_STATE_CONFLICT", "本次核实已失效，请回读当前结果", 409)
        latest = prepare(graphs, s, actor, pid, form, config)
        check(latest)
        if recovered and historical_decision(graphs, s, actor, pid, form, latest, key) != recovered:
            raise DomainError("VKS_VERSION_CONFLICT", "历史核实依据已变化，未恢复结论", 412)
        view = apply_decisions(graphs, s, actor, pid, form, config, original, latest, identity, run, decisions,
                               recovered=recovered)
        checkpoint(s, written=True)
        for module in view.modules:
            for gap in module.gaps:
                if gap.key in skipped:
                    gap.review_notice = skipped[gap.key]
        return view


def apply_decisions(graphs, s, actor, pid, form, config, original, latest, identity, run, decisions, *, recovered=None):
    """The same validation and write path for a live or journaled response under the project lock."""
    service = graphs.links.service
    receipt = run.receipts[identity]
    _, _, requests, citations, supplements, _ = original
    key, = requests
    # Always merge into the fresh record under the project write lock.
    record = deepcopy(latest[1])
    if gap_model_config(service, actor, pid, session=s) != config:
        raise DomainError("VKS_VERSION_CONFLICT", "模型设置已变化", 412)
    for key, decision in decisions.items():
        from .graph_review_history import archive
        if ((decision.pop("_unresolved_denial", False) or (decision["answerability"] == "unknown"
                and receipt.first_issue == "missing_fact_check"))
                and (key in proof_map(record)
                     or record.get("gap_judgments", {}).get(key, {}).get("answerability") == "answerable")):
            raise ReplyRejected("missing_fact_check", "反向核对仍不能确认缺项，原核实依据已保留。")
        if previous := record.get("gap_judgments", {}).get(key):
            archive(record, key, previous, "reassessed")
        for field in ("auto_resolved_gaps", "gap_proof_sets", "gap_reviews", "gap_statuses", "gap_invalidations"):
            record.get(field, {}).pop(key, None)
        index = citations[key]
        quotes = decision["quotes"]
        item = requests[key]
        resolved = decision.pop("_resolved", None)
        if resolved is None:
            resolved = bound_quotes(item, index, decision) if recovered else resolve(item, quotes)
        members = index.members(resolved)
        pair = []
        model_conflict = decision["answerability"] == "conflicting"
        if decision["answerability"] == "answerable":
            diagnostics = {}
            issue = validate_answer(item, quotes, original[0][key][1].label, resolved,
                                    conflicts=pair, diagnostics=diagnostics)
            if issue == "conflict":
                decision["answerability"] = "conflicting"
                decision["reason"] = "核实引文与当前操作或其他原文规则冲突，请核对适用条件和生效版本。"
            elif issue:
                error = ReplyRejected("insufficient_support", "引文未覆盖问题要求的业务对象、条件或操作。")
                from .graph_answer_coverage import (
                    _normalize,
                    classify,
                    requirement_supported,
                    requirements,
                    sentences,
                )
                facts = [(_normalize(line), classify(line)) for q in quotes for line in sentences(q)]
                # Persist only request-local identifiers from the validated
                # index. No source text, opaque model values or private IDs.
                diagnostics["selected_references"] = [
                    {"chapter": f"C{i + 1}", **({"evidence": ref} if ref in index.selected else {})}
                    for ref, i, _ in resolved
                ]
                error.details.update(diagnostics)
                reason = diagnostics["coverage_issue"]
                missing = [need.scope + need.subject for need in requirements(item["question"])
                           if reason == "requirement" and not requirement_supported(need, facts)]
                error.details["missing_requirements"] = (
                    diagnostics.get("missing_scope_requirements") or missing or [_COVERAGE_MESSAGES[reason]]
                )
                # When all focused originals are present, a failed coverage check
                # describes the material set. Do not infer this from an unrelated
                # model selection, a mismatched measurement or a prior proof.
                from .graph_answer_coverage import _anchors
                focused = {ref["quote"] for ref in item["focus"]}
                if (not focused or set(quotes) != focused or key in proof_map(original[1])
                        or any(r.kind in {"measure", "timing"} for r in requirements(item["question"]))
                        or not any(fact.operation and _anchors(item["question"]) & _anchors(line)
                                   for line, fact in facts)):
                    raise error
                receipt.citation_issue = "insufficient_support"
                decision.update(answerability="insufficient", quotes=[],
                                reason="引文校验未通过：" + "、".join(error.details["missing_requirements"])[:360])
                members = []
        elif model_conflict:
            pair = find_conflict(quotes, quotes)
            if not pair and len(quotes) == 2:
                # A semantic disagreement may have no machine-readable
                # predicate. Preserve the model's exact pair without
                # inventing a scope, action or actor for either side.
                pair = [Witness(i, text, Rule("", "", True)) for i, text in enumerate(quotes)]
        if pair:
            decision["conflict"] = index.conflict(pair, members, quoted_pair=model_conflict).model_dump(mode="json")
        if receipt.first_issue:
            decision["first_issue"] = receipt.first_issue
        # Graph proof maps may only reference evidence in the graph itself.
        if decision["answerability"] == "answerable" and key not in supplements:
            proof = compact(members)
            field = "auto_resolved_gaps" if isinstance(proof, str) else "gap_proof_sets"
            record.setdefault(field, {})[key] = proof
        held = [name for name, n in index.inputs.items() if f"C{n + 1}" in item.get("context_only", ())]
        record.setdefault("gap_judgments", {})[key] = {
            **decision,
            **({"context_only": held} if held else {}),
            **({"supplements": supplements[key]} if key in supplements else {}),
            "inputs": list(index.inputs),
            "members": members,
        }
    write_result = None
    if record != latest[1]:
        kind = "graph.review.restore" if recovered else "graph.gap_status"
        write_result = update_graph_workspace(
            service, s, pid, actor.id, [record], kind=kind, judged_keys=() if recovered else (key,),
            review_policy=run.bindings[identity]["policy"],
        )
        if not write_result:
            raise DomainError("VKS_VERSION_CONFLICT", "工作区已变化，未写入核实结果", 412)
        if recovered:
            service.audit(s, actor, pid, kind, record["revision_id"],
                          metadata={"gap_ids": [identity], "model_calls": 0})
    view = overview(graphs, s, actor, pid, form)
    run.bind_result(identity, view, commit_id=(write_result or {}).get("commit_id"))
    return view


def gap_detail(graphs, s, actor, pid, form, view):
    """Enrich just this question, keeping the authorized overview unchanged."""
    from .assessment_diagnostics import compare_receipt, recovery_reason
    from .graph_gap_materials import step_candidates
    from .graph_review_dispatch import describe_hold

    gap = find_gap(view, form).model_copy(deep=True)
    if gap.review_hold:
        describe_hold(s, actor, pid, form, gap)
    elif gap.status != "已核实" and (keys := step_candidates(graphs, s, actor, pid, form, gap)):
        gap.review_notice = "相关步骤可核对的原文引用（未计入直接依据）：" + "、".join(keys[:16])
    gap.recovery_reason = recovery_reason(graphs, s, actor, pid, form, gap, view=view)
    gap.receipt_comparison = compare_receipt(
        graphs.links.service, s, actor, pid, form.graph_key, gap, str(form.analysis_set_id),
    )
    return gap


def install_review(app, authoring, envelope, actor):
    from .graph_review_batch import install_review_batch

    install_review_batch(app, authoring, envelope, actor)
    prefix = "/api/v3/projects/{pid}/business-graphs/gaps/"
    Principal = Annotated[Actor, Depends(actor)]

    @app.post(prefix + "detail", response_model=PrototypeEnvelope[GraphGapOverviewItem])
    def detail(pid: UUID, form: GapQuery, request: Request, a: Principal):
        from .graph_read_facts import read_facts

        with authoring.graphs.reading.db() as s, read_facts(s, str(pid), actor=a, aid=str(form.analysis_set_id)):
            from .graph_review_dispatch import mark_review_holds

            # The overview, comparison and recovery checks share this single
            # read snapshot, including the exact workspace selection.
            s.info["vks_read_batch"] = True
            view = overview(authoring.graphs, s, a, str(pid), form, include_checklist=False)
            mark_review_holds(s, str(pid), view)
            return envelope(request, gap_detail(authoring.graphs, s, a, str(pid), form, view))

    @app.post(prefix + "evidence", response_model=PrototypeEnvelope[GraphGapOverviewItem])
    def evidence(pid: UUID, form: EvidenceSubmission, request: Request, a: Principal):
        result, operation_id, dispatch = submit(authoring, a, str(pid), form)
        if form.preflight_only:
            return envelope(request, result)
        if form.reassess and not dispatch and result.status != "已核实":
            result.review_notice = "证据已保存，重复提交未再次调用模型。请先查询原核实操作。"
        if operation_id:
            check = GapReview(analysis_set_id=form.analysis_set_id, graph_key=form.graph_key,
                              gap_ids=[form.gap_id], operation_id=operation_id, status_only=not dispatch)
            try:
                if dispatch:
                    with studio_plan(authoring.graphs.links.service, request, a, str(pid)):
                        current = reassess(authoring, a, str(pid), check)
                    result = find_gap(current, form)
                else:
                    replay = find_gap(review_status(authoring, a, str(pid), check), form)
                    result.review_receipt = replay.review_receipt
            except DomainError as error:
                # The evidence write committed independently. Reauthorize before returning its receipt.
                with authoring.graphs.reading.db() as s:
                    result = find_gap(overview(authoring.graphs, s, a, str(pid), form), form)
                if receipt := error.details.get("review_receipt"):
                    result.review_receipt = GraphReviewReceipt.model_validate(receipt)
                result.review_notice = f"证据已保存，本次核实未完成。{error.message}"
            result.review_operation_id = UUID(operation_id)
        return envelope(request, result)

    @app.post(prefix + "plan", response_model=PrototypeEnvelope[GraphGapOverview])
    def plan_review(pid: UUID, form: GapReview, request: Request, a: Principal):
        if not form.operation_id or form.resume_token or form.status_only or form.reconcile_attempt_id:
            raise DomainError("VKS_INVALID_INPUT", "创建计划需要独立操作编号", 422)
        with studio_plan(authoring.graphs.links.service, request, a, str(pid)):
            return envelope(request, reassess(authoring, a, str(pid), form, queue_only=True))

    @app.post(prefix + "reassess", response_model=PrototypeEnvelope[GraphGapOverview])
    def review(pid: UUID, form: GapReview, request: Request, a: Principal):
        with studio_plan(authoring.graphs.links.service, request, a, str(pid)):
            return envelope(request, reassess(authoring, a, str(pid), form))
