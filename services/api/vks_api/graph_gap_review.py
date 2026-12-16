"""Review workspace questions independently of graph evolution candidates."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from pydantic import Field
from sqlalchemy import select

from .ai_gateway import ModelNotSent
from .business_graph_authoring import GraphAuthoringSave, GraphPatch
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
from .business_graph_supplements import GraphSupplements, _key
from .business_graphs import graph_gap_key, missing, review_evidence
from .chatgpt_plan import studio_plan
from .graph_gap_rules import Rule, Witness, branch_conflicts, find_conflict, rejection
from .graph_proofs import compact, proof_keys, proof_map
from .graph_review_citations import CitationIndex, ReplyRejected, resolve
from .graph_review_sources import aligned_sources, anchor_key
from .models import Entity, Idempotency, Revision
from .prototype_contracts import PrototypeEnvelope
from .service import Actor, DomainError
from .versioning.graphs import update_graph_workspace


class GapQuery(GraphRecord):
    analysis_set_id: UUID
    graph_key: GraphKey
    gap_id: GraphDigest


class EvidenceSubmission(GapQuery):
    release_id: UUID
    base_graph_version: GraphDigest
    gap_key: GraphDigest
    evidence: list[GraphEvidenceInput] = Field(min_length=1, max_length=32)
    progress_note: GraphText | None = None
    reassess: bool = True


class GapReview(GraphRecord):
    operation_id: UUID | None = None
    analysis_set_id: UUID
    graph_key: GraphKey
    gap_ids: list[GraphDigest] = Field(default_factory=list, max_length=120)


def overview(graphs, s, actor, pid, form):
    return gap_overview(graphs, actor, pid, None, str(form.analysis_set_id), session=s, graph_keys={form.graph_key})


def find_gap(view, form):
    matches = [g for m in view.modules if m.graph_key == form.graph_key for g in m.gaps if g.gap_id == form.gap_id]
    if len(matches) != 1:
        raise missing()
    return matches[0]


def submit(authoring, actor, pid, form):
    graphs = authoring.graphs
    with graphs.reading.db() as s:
        item = find_gap(overview(graphs, s, actor, pid, form), form)
        _, ctx = authoring._read(s, actor, pid, form.graph_key, form.release_id, writing=True)
        if not ctx.graph or item.key != form.gap_key:
            raise DomainError("VKS_VERSION_CONFLICT", "核实范围已变化，请回读问题", 412)
        gaps = ctx.graph.gaps
        matches = [g for g in gaps if graph_gap_key(form.graph_key, g) == item.key]
        if len(matches) != 1:
            raise missing()
        gap = matches[0]
        refs = {r.key: r for r in ctx.graph.evidence}
        # Canonicalize only exact aliases after validating the submitted references.
        def locator(row):
            return row.document_revision_id, row.section_revision_id, row.content_sha256, row.claim

        existing = {locator(refs[k]) for k in gap.evidence_keys}
        unchanged = all(locator(row) in existing for row in form.evidence)
        additions = {}
        progress_only = unchanged and bool(form.progress_note and form.progress_note != gap.progress_note)
        analysis, _ = graphs.reading.baseline(s, actor, pid, analysis_set_id=str(form.analysis_set_id), graph=True)
        choices, _ = graphs.reading.selections(s, analysis, None)
        if len(graphs._evidence(s, actor, pid, choices, form.evidence)) != len(form.evidence):
            raise missing()
        for row in form.evidence:
            if row.key in refs and refs[row.key] != row:
                raise DomainError("VKS_INVALID_EVIDENCE", "证据键已占用，请使用新键", 422)
            section = s.get(Revision, str(row.section_revision_id))
            if not row.claim.strip() or row.claim not in section.content:
                raise DomainError("VKS_INVALID_EVIDENCE", "请逐字引用当前可读章节", 422)
            # Keep the original upsert payload for exact retries so the save digest is stable.
            if row.key in gap.evidence_keys:
                additions[row.key] = row.model_dump(mode="json")
            elif locator(row) not in existing:
                existing.add(locator(row))
                additions[row.key] = row.model_dump(mode="json")
                gap.evidence_keys.append(row.key)
        if form.progress_note:
            gap.progress_note = form.progress_note
        patch = GraphPatch(gaps=gaps, upsert={"evidence": additions})
    _, replay = authoring.save_with_replay(
        actor,
        pid,
        form.graph_key,
        GraphAuthoringSave(
            release_id=form.release_id,
            base_graph_version=form.base_graph_version,
            patch=patch,
        ),
    )
    with graphs.reading.db() as s:
        result = find_gap(overview(graphs, s, actor, pid, form), form)
        return result, replay or progress_only or (unchanged and result.status in ("已核实", "待补资料"))


def linked_materials(graphs, s, actor, pid, graph, targets, choices, config, record):
    """Resolve only the linked question and its readable children at the current revision."""
    supplements = GraphSupplements(graphs)
    refs = supplements.review_links(s, actor, pid, graph, targets, choices, record)
    blocked = set()
    sources = supplements._visible_sources(s, actor, pid, refs)
    result = {}
    for ref in refs:
        source = sources.get(_key(ref))
        if not source:
            blocked.add(ref.gap_key)
            continue
        _, doc, anchor = source
        if choices.get(doc.entity_id) != doc.id:
            continue
        ordered, visible = supplements._sections(s, actor, pid, choices, s.get(Entity, doc.entity_id), doc)
        if anchor.id not in visible:
            blocked.add(ref.gap_key)
            continue
        for section in supplements._gap_sections(ordered, anchor):
            if section.id not in visible:
                blocked.add(ref.gap_key)
                continue
            if not (excerpt := supplements._model_excerpt(section)):
                continue
            if not all(supplements._may_send(s, pid, row, config["allow_source"]) for row in (doc, section)):
                blocked.add(ref.gap_key)
                continue
            citation = GraphEvidenceInput(
                key="supp_" + UUID(section.id).hex, document_revision_id=doc.id, section_revision_id=section.id,
                content_sha256=section.content_sha256, claim="关联补充资料",
            )
            result.setdefault(ref.gap_key, []).append((citation, excerpt))
    return result, blocked


def prepare(graphs, s, actor, pid, form, config):
    service = graphs.links.service
    service.require(s, actor, pid, "knowledge:edit")
    aid = str(form.analysis_set_id)
    view = overview(graphs, s, actor, pid, form)
    selected = graphs._selected_graphs(s, actor, pid, None, aid)
    if not selected:
        raise DomainError("VKS_INVALID_SCOPE", "请先将图谱接入版本管理", 409)
    tree, root = selected
    loaded = graphs._load_selection(s, actor, pid, selected, form.graph_key)
    if not loaded:
        raise missing()
    record = tree.record(tree.find(pid, root, "graphs", form.graph_key))
    graph = loaded[4].graph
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
    if set(form.gap_ids) - items.keys():
        raise missing()
    targets = {
        g.key for g in items.values()
        if g.gap_id in form.gap_ids or not form.gap_ids and g.status != "已核实" and not (
            g.status == "待补资料" and record.get("gap_judgments", {}).get(g.key, {}).get("answerability") == "insufficient"
        )
    }
    from .graph_gap_context import ReviewContext

    paths = ReviewContext(graph)
    scopes = {graph_gap_key(form.graph_key, gap): paths.scope(gap) for gap in graph.gaps
              if graph_gap_key(form.graph_key, gap) in targets}
    proofs = proof_map(record)
    required = {k for key, (_, inputs) in scopes.items() for k in (*inputs, *proof_keys(proofs.get(key)))}
    candidates = {k: ref for k, ref in loaded[4].evidence.items() if k in required and k not in current}
    moved = aligned_sources(graphs, s, actor, pid, choices, candidates) if candidates else {}
    current.update(moved)
    target_kinds = {g.key: g.target_kind for g in items.values()}
    linked, blocked = linked_materials(graphs, s, actor, pid, graph, targets, choices, config, record) if targets else ({}, set())
    readable = review_evidence(graphs, s, actor, pid, choices, record, current)
    selected_ids = set(choices.values())
    for key in targets:
        prior = record.get("gap_judgments", {}).get(key, {})
        linked_keys = {citation.key for citation, _ in linked.get(key, ())}
        linked_keys.update(anchor_key(key, k) for k in current)
        for ref in prior.get("supplements", ()):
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
        if any(k not in loaded[4].evidence for k in keys):
            blocked.add(key)
            continue
        outdated = [k for k in keys if k not in current]
        if outdated:
            stale.add(key)
            problems[key] = "需核对当前版本的引用 " + "、".join(outdated[:6]) + "，请在编辑稿检查旧引文与章节。"
            continue
        conflict = next((edge.key for edge in paths.paths.get(gap.target_key, ()) if edge.key in conflicts), None)
        if conflict:
            problems[key] = f"请先处理核实路径上的条件分支冲突 {conflict}。"
            continue
        index = CitationIndex()
        for k in keys:
            ref = current[k]
            doc, section = (s.get(Revision, str(rid)) for rid in (ref.document_revision_id, ref.section_revision_id))
            if not all(GraphSupplements._may_send(s, pid, row, config["allow_source"]) for row in (doc, section)):
                problems[key] = f"当前模型策略禁止发送依据 {k}（{doc.name[:80]}），请核对资料策略。"
                blocked.add(key)
                break
            claim = ref.claim if k in gap.evidence_keys else None
            if k in moved:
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
        context["target_kind"] = target_kinds[key]
        citations[key] = index
        requests[key] = {
            "key": key,
            "question": gap.question,
            "target": context,
            "missing": gap.missing_evidence,
            "excerpts": index.excerpts,
            "focus": index.focus,
        }
    if len(targets) == 1 and problems:
        key, message = next(iter(problems.items()))
        if key in stale:
            raise DomainError("VKS_EVIDENCE_STALE", message, 412)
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
    return root, record, requests, citations, supplements, skipped


class ReviewRun:
    """Track dispatch separately for each question, including bounded corrections."""

    def __init__(self, operation_id):
        self.operation_id = operation_id
        self.receipts: dict[str, GraphReviewReceipt] = {}

    def public_log(self):
        # Never persist a projection, source counts or model text for replay.
        return {
            key: row.model_dump(mode="json", exclude={"chapter_count", "focused_references"})
            for key, row in self.receipts.items()
        }

    def attach(self, view):
        for module in view.modules:
            for gap in module.gaps:
                if gap.gap_id in self.receipts:
                    gap.review_receipt = self.receipts[gap.gap_id]
        return view


def reassess(authoring, actor, pid, form):
    run = ReviewRun(form.operation_id)
    if form.operation_id is None:
        return run.attach(_reassess(authoring, actor, pid, form, run))
    # Persist intent before any external send. Never cache a privileged projection.
    from .service import canonical, sha

    service = authoring.graphs.links.service
    operation, key = "graph.gaps.review", str(form.operation_id)
    payload = form.model_dump(mode="json")
    digest = sha(canonical(payload))
    with authoring.generator._write_session(pid) as s:
        service.require(s, actor, pid, "knowledge:edit")
        service._idempotency_lock(s, actor, pid, operation, key)
        receipt = service._idempotency_record(s, actor, pid, operation, key, digest)
        if receipt:
            if failure := receipt.response_json.get("not_sent"):
                raise DomainError(failure["code"], "上次核实未发送，请检查输入和配置后使用新操作编号", failure["status"])
            if failure := receipt.response_json.get("rejected"):
                raise DomainError(
                    receipt.response_json.get("code", "VKS_INVALID_EVIDENCE"),
                    "上次模型回复未通过校验，未写入核实结论。请使用新操作编号重试。",
                    receipt.response_json.get("status", 422),
                    {"review_receipt": failure, "citation_issue": failure["citation_issue"]},
                )
            if not receipt.response_json.get("completed"):
                raise DomainError("VKS_STATE_CONFLICT", "核实进行中或发送结果未确认，请回读后再决定是否重试", 409)
            view = overview(authoring.graphs, s, actor, pid, form)
            for module in view.modules:
                for gap in module.gaps:
                    if gap.gap_id in receipt.response_json["unfinished"]:
                        gap.review_notice = "该次核实未完成，请核对当前状态后单独重试。"
            run.receipts = {
                k: GraphReviewReceipt.model_validate(row) for k, row in receipt.response_json.get("reviews", {}).items()
            }
            return run.attach(view)
        service.idem(s, actor, pid, operation, key, payload, lambda: {"completed": False})
    try:
        result = run.attach(_reassess(authoring, actor, pid, form, run))
    except DomainError as exc:
        if isinstance(exc, ReplyRejected) or not any(row.model_calls for row in run.receipts.values()):
            with authoring.generator._write_session(pid) as s:
                receipt = service._idempotency_record(s, actor, pid, operation, key, digest)
                if isinstance(exc, ReplyRejected):
                    receipt.response_json = {
                        "rejected": exc.details["review_receipt"], "code": exc.code, "status": exc.status,
                    }
                else:
                    receipt.response_json = {"not_sent": {"code": exc.code, "status": exc.status}}
        raise
    with authoring.generator._write_session(pid) as s:
        receipt = service._idempotency_record(s, actor, pid, operation, key, digest)
        receipt.response_json = {
            "completed": True, "reviews": run.public_log(),
            "unfinished": [g.gap_id for m in result.modules for g in m.gaps if g.review_notice],
        }
    return result


def _reassess(authoring, actor, pid, form, run):
    graphs = authoring.graphs
    service = graphs.links.service
    with graphs.reading.db() as session:
        service.require(session, actor, pid, "knowledge:edit")
    config = gap_model_config(service, actor, pid)

    with graphs.reading.db() as s:
        initial = prepare(graphs, s, actor, pid, form, config)
        if len(initial[2]) <= 1:
            batch = None
        else:
            view = overview(graphs, s, actor, pid, form)
            batch = {g.key: g.gap_id for m in view.modules for g in m.gaps if g.key in initial[2]}
    if batch is None:
        return _review_one(authoring, actor, pid, form, config, initial, run)

    notices = dict(initial[-1])
    stopped = False
    for key, identity in batch.items():
        if stopped:
            notices[key] = "核实已中断，本题尚未执行。"
            continue
        single = form.model_copy(update={"gap_ids": [identity], "operation_id": None})
        try:
            with graphs.reading.db() as s:
                current = prepare(graphs, s, actor, pid, single, config)
            if any(current[i].get(key) != initial[i].get(key) for i in (2, 3, 4)):
                notices[key] = "核实依据已变化，请重新读取。"
                continue
            _review_one(authoring, actor, pid, single, config, current, run)
        except DomainError as error:
            notices[key] = error.message if isinstance(error, ReplyRejected) else "本题核实未完成，请检查依据后单独重试。"
            stopped = error.status != 422 or error.code == "VKS_LIMIT_EXCEEDED"
    with graphs.reading.db() as s:
        view = overview(graphs, s, actor, pid, form)
    for module in view.modules:
        for gap in module.gaps:
            if gap.key in notices:
                gap.review_notice = notices[gap.key]
    return view


@contextmanager
def review_slot(authoring, actor, pid, form, question, identity):
    """Serialize a question across callers without holding a transaction over the model call."""
    from .service import canonical, sha

    key = sha(canonical([form.graph_key, identity]))
    legacy = sha(canonical([form.graph_key, question]))
    operation = "graph.gaps.inflight"
    with authoring.generator._write_session(pid) as s:
        authoring.graphs.links.service.require(s, actor, pid, "knowledge:edit")
        # BEGIN IMMEDIATE / project row lock serializes this check across actors.
        previous = s.scalar(select(Idempotency).filter_by(project_id=pid, operation=operation).where(Idempotency.key.in_([key, legacy])))
        if previous:
            expired = datetime.fromisoformat(previous.created_at) + timedelta(hours=1) <= datetime.now(UTC)
            if not (expired and form.operation_id and form.gap_ids):
                raise DomainError("VKS_STATE_CONFLICT", "本题核实进行中或结果未确认，请先回读", 409)
            s.delete(previous)
            s.flush()
        slot = Idempotency(project_id=pid, actor_id=actor.id, operation=operation, key=key,
                           payload_hash=key, response_json={})
        s.add(slot)
        s.flush()
        slot_id = slot.id
    try:
        yield slot_id
    finally:
        with authoring.generator._write_session(pid) as s:
            slot = s.get(Idempotency, slot_id)
            if slot:
                s.delete(slot)


def _review_one(authoring, actor, pid, form, config, original, run):
    if not original[2]:
        with authoring.graphs.reading.db() as s:
            return overview(authoring.graphs, s, actor, pid, form)
    question, = original[2]
    identity = original[1].get("gap_ids", {}).get(question)
    if not identity:
        with authoring.graphs.reading.db() as s:
            view = overview(authoring.graphs, s, actor, pid, form)
            identity = next((g.gap_id for m in view.modules for g in m.gaps if g.key == question), None)
            if not identity:
                raise missing()
    with review_slot(authoring, actor, pid, form, question, identity) as slot_id:
        item = original[2][question]
        receipt = GraphReviewReceipt(
            operation_id=run.operation_id, model_calls=0, outcome="not_sent",
            focused_references=len(item["focus"]), chapter_count=len(item["excerpts"]),
        )
        run.receipts[identity] = receipt
        try:
            view = _evaluate_one(authoring, actor, pid, form, config, original, slot_id, receipt)
        except DomainError as exc:
            if isinstance(exc, ModelNotSent) or (isinstance(exc, ReplyRejected) and exc.details.get("correction_not_sent")):
                receipt.model_calls = max(0, receipt.model_calls - 1)
            if isinstance(exc, ReplyRejected):
                receipt.citation_issue = exc.details["citation_issue"]
                receipt.outcome = "rejected"
            elif receipt.model_calls:
                receipt.outcome = "unconfirmed"
            # The caller may have lost access since preflight.
            receipt.chapter_count = receipt.focused_references = None
            exc.details["review_receipt"] = receipt.model_dump(mode="json")
            raise
        receipt.outcome = "written"
        return view


def _evaluate_one(authoring, actor, pid, form, config, original, slot_id, receipt):
    graphs = authoring.graphs
    service = graphs.links.service

    def read():
        with graphs.reading.db() as s:
            return prepare(graphs, s, actor, pid, form, config)

    _, _, requests, citations, supplements, skipped = original

    def check(latest):
        if latest != original:
            raise DomainError("VKS_VERSION_CONFLICT", "核实期间图谱或资料已更新，请重新核实", 412)

    def preflight():
        check(read())
        receipt.model_calls += 1

    decisions = evaluate_gap_materials(
        service, actor, pid, list(requests.values()), structured=True,
        expected_config=config, preflight=preflight,
        on_correction=lambda issue: setattr(receipt, "first_issue", issue),
    )
    with authoring.generator._write_session(pid) as s:
        if not s.get(Idempotency, slot_id):
            raise DomainError("VKS_STATE_CONFLICT", "本次核实已失效，请回读当前结果", 409)
        latest = prepare(graphs, s, actor, pid, form, config)
        check(latest)
        _, record, _, _, _, _ = latest
        if gap_model_config(service, actor, pid, session=s) != config:
            raise DomainError("VKS_VERSION_CONFLICT", "模型设置已变化", 412)
        for key, decision in decisions.items():
            from .graph_review_history import archive

            if previous := record.get("gap_judgments", {}).get(key):
                archive(record, key, previous, "reassessed")
            for field in ("auto_resolved_gaps", "gap_proof_sets", "gap_reviews", "gap_statuses", "gap_invalidations"):
                record.get(field, {}).pop(key, None)
            index = citations[key]
            quotes = decision["quotes"]
            item = requests[key]
            resolved = decision.pop("_resolved", None)
            if resolved is None:
                resolved = resolve(item, quotes)
            members = index.members(resolved)
            pair = []
            model_conflict = decision["answerability"] == "conflicting"
            if decision["answerability"] == "answerable":
                issue = rejection(item["question"], quotes, target=item["target"], passages=index.excerpts, conflicts=pair)
                if issue == "conflict":
                    decision["answerability"] = "conflicting"
                    decision["reason"] = "核实引文与当前操作或其他原文规则冲突，请核对适用条件和生效版本。"
                elif issue:
                    raise ReplyRejected("insufficient_support", "引文未覆盖问题要求的业务对象、条件或操作。")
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
            record.setdefault("gap_judgments", {})[key] = {
                **decision,
                **({"supplements": supplements[key]} if key in supplements else {}),
                "inputs": list(index.inputs),
                "members": members,
            }
        if record != original[1]:
            update_graph_workspace(service, s, pid, actor.id, [record], kind="graph.gap_status")
        view = overview(graphs, s, actor, pid, form)
        for module in view.modules:
            for gap in module.gaps:
                if gap.key in skipped:
                    gap.review_notice = skipped[gap.key]
        return view


def install_review(app, authoring, envelope, actor):
    prefix = "/api/v3/projects/{pid}/business-graphs/gaps/"
    Principal = Annotated[Actor, Depends(actor)]

    @app.post(prefix + "detail", response_model=PrototypeEnvelope[GraphGapOverviewItem])
    def detail(pid: UUID, form: GapQuery, request: Request, a: Principal):
        with authoring.graphs.reading.db() as s:
            return envelope(request, find_gap(overview(authoring.graphs, s, a, str(pid), form), form))

    @app.post(prefix + "evidence", response_model=PrototypeEnvelope[GraphGapOverviewItem])
    def evidence(pid: UUID, form: EvidenceSubmission, request: Request, a: Principal):
        result, replay = submit(authoring, a, str(pid), form)
        if form.reassess and replay and result.status != "已核实" and not result.review_detail:
            result.review_notice = "证据已保存，重复提交未再次调用模型。如需重试，请使用重新核实。"
        if form.reassess and not replay:
            check = GapReview(analysis_set_id=form.analysis_set_id, graph_key=form.graph_key, gap_ids=[form.gap_id])
            try:
                with studio_plan(authoring.graphs.links.service, request, a, str(pid)):
                    current = reassess(authoring, a, str(pid), check)
                result = find_gap(current, form)
            except DomainError as error:
                # The evidence write committed independently. Reauthorize before returning its receipt.
                with authoring.graphs.reading.db() as s:
                    result = find_gap(overview(authoring.graphs, s, a, str(pid), form), form)
                if receipt := error.details.get("review_receipt"):
                    result.review_receipt = GraphReviewReceipt.model_validate(receipt)
                result.review_notice = f"证据已保存，本次核实未完成。{error.message}"
        return envelope(request, result)

    @app.post(prefix + "reassess", response_model=PrototypeEnvelope[GraphGapOverview])
    def review(pid: UUID, form: GapReview, request: Request, a: Principal):
        with studio_plan(authoring.graphs.links.service, request, a, str(pid)):
            return envelope(request, reassess(authoring, a, str(pid), form))
