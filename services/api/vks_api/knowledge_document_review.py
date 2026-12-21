"""Conservative extractive maintenance of explicit unanswered document questions."""

import re
from itertools import dropwhile

from sqlalchemy import select

from .business_graph_gap_ai import evaluate_gap_materials, gap_model_config
from .document_change_sets import ChangeSetService
from .document_references import body_hash
from .documents import DocumentService
from .graph_review_citations import ReplyRejected
from .knowledge_evidence import EvidenceCollect, collect_evidence, require_current_evidence_pack
from .knowledge_maintenance_models import KnowledgeMaintenanceRun
from .knowledge_search import SearchControl
from .models import Entity, KnowledgeOriginEvent, Revision, Selection
from .reading import revision_policy
from .service import DomainError, canonical, sha

QUESTION = re.compile(r"^(#{1,6} +([^\n]{3,240}[？?]))\s*(?:待补充|TODO)?\s*$")


def candidates(executor, actor, pid, aid):
    with executor.reader.db() as s:
        _, run, _, _ = executor._fence(s)
        # Only refresh a section whose complete body still equals our last write.
        # A manual change or compensation is a persistent opt-out for this question.
        filled = {}
        for checkpoint in s.scalars(
            select(KnowledgeMaintenanceRun.checkpoint_json)
            .where(KnowledgeMaintenanceRun.rule_id == run.rule_id)
            .order_by(KnowledgeMaintenanceRun.created_at.desc())
        ):
            if checkpoint.get("new_revision_ids") and checkpoint.get("filled_question"):
                filled.setdefault(checkpoint["filled_question"], checkpoint)
        selected = dict(
            s.execute(
                select(Selection.entity_id, Selection.entity_revision_id).where(Selection.analysis_set_id == aid)
            ).all()
        )
        seen = set()
        duplicate = False
        rows = s.scalars(
            select(Revision)
            .join(Selection, Selection.entity_revision_id == Revision.id)
            .join(Entity, Entity.id == Revision.entity_id)
            .where(Selection.analysis_set_id == aid, Revision.project_id == pid, Entity.type == "document")
            .order_by(Entity.id)
        )
        found = []
        for row in rows:
            if not executor.service._visible_revision(s, actor, pid, row):
                continue
            if body_hash(row) in seen:
                duplicate = True
            seen.add(body_hash(row))
            if not any(mark in row.content for mark in ("？", "?")):
                continue
            chapters = DocumentService._sections(s, s.get(Entity, row.entity_id), row, aid)
            if not all(executor.service._visible_revision(s, actor, pid, part) for part in chapters):
                continue
            for part in chapters:
                if part.entity_id in row.metadata_json.get("locked_section_ids", []):
                    continue
                heading = part.content.partition("\n")[0]
                match = QUESTION.fullmatch(heading)
                if not match or row.content.count(part.content) != 1:
                    continue
                key = sha(canonical([row.entity_id, match[2]]))
                previous = filled.get(key)
                if previous:
                    if previous.get("answer_hash") != sha(part.content.rstrip()):
                        continue
                    if all(selected.get(doc) == rev for doc, rev in previous.get("answer_sources", {}).items()):
                        continue
                elif not QUESTION.fullmatch(part.content):
                    continue
                found.append((row, part, match[1], match[2], key))
        return found, duplicate


def document_plan(executor, actor, pid, aid, scope, view, origin, escape, step):
    service = executor.service
    with executor.reader.db() as s:
        _, run, _, config = executor._fence(s)
        event = s.get(KnowledgeOriginEvent, run.event_id)
        cursor = event.inputs_json.get("after_document", "")
        retry_item = run.checkpoint_json.get("retry_item", "")
        budget = config.limits.max_model_calls - run.checkpoint_json.get("model_calls", 0)
    found, duplicate = candidates(executor, actor, pid, aid)
    if duplicate:
        executor._record_step(step("duplicates", "skipped", code="IDENTICAL_DOCUMENTS"))
    entries = [e for e in found if e[0].entity_id + e[1].id > cursor]
    entries.sort(key=lambda e: (e[0].entity_id, e[1].id))
    if retry_item.startswith("document."):
        # Earlier questions in the batch already consumed their reservations.
        # Do not stop at their inflight markers before reaching the failed item.
        entries = list(dropwhile(lambda entry: "document." + entry[1].id != retry_item, entries))
    for index, (row, part, heading, question, key) in enumerate(entries[:8]):
        if not budget:
            executor._change(lambda s, j, r, a, c, state: state.update(after_document=""))
            break

        def advance(s, j, r, a, c, state, index=index, row=row, part=part):
            if index + 1 < len(entries):
                state["after_document"] = row.entity_id + part.id
            else:
                state.pop("after_document", None)

        executor._change(advance)
        settings = gap_model_config(service, actor, pid)
        request = EvidenceCollect(
            analysis_set_id=aid,
            question=question,
            max_items=16,
            max_total_chars=8000,
            page_size=8,
            max_page_chars=3600,
            **view,
        )
        pack_id = collect_evidence(
            service, actor, pid, request.model_dump(mode="json", exclude_none=True), control=SearchControl(background=True)
        )["pack_id"]
        executor._record_step(step("document_question", pack_id=pack_id))

        def inputs(pack_id=pack_id, row=row, part=part, settings=settings):
            with executor.reader.db() as s:
                executor._fence(s)
                pack = require_current_evidence_pack(service, s, actor, pid, pack_id)
                if pack["scope"]["scope_fingerprint"] != scope["scope_fingerprint"]:
                    raise DomainError("VKS_EVIDENCE_STALE", "维护范围已变化", 412)
                supporting = [{"document_revision_id": row.id, "section_revision_id": part.id}]
                items = executor._approved(s, actor, pid, settings, supporting, pack["items"])
                return pack["fingerprint"], [
                    item
                    for item in items
                    if item["source"]["document_id"] != row.entity_id
                    and not any(
                        any(revision_policy(s, s.get(Revision, rid)).values())
                        for rid in (item["source"]["document_revision_id"], item["source"].get("section_revision_id"))
                        if rid
                    )
                ]

        fingerprint, eligible = inputs()
        if not eligible:
            executor._record_step(step("document_question", "waiting_input", code="NO_DOCUMENT_EVIDENCE"))
            continue
        if executor._claim_model("document." + part.id, fingerprint) is not True:
            return None

        budget -= 1

        def preflight(inputs=inputs, fingerprint=fingerprint, eligible=eligible):
            if inputs() != (fingerprint, eligible):
                raise DomainError("VKS_EVIDENCE_STALE", "文档依据已变化", 412)

        try:
            decision = evaluate_gap_materials(
                service,
                actor,
                pid,
                [
                    {
                        "key": "q1",
                        "question": question,
                        "missing": "可直接回答该问题的原文",
                        "excerpts": [item["quote"] for item in eligible],
                    }
                ],
                preflight=preflight,
                expected_config=settings,
                structured=True,
            )["q1"]
        except ReplyRejected:
            executor._record_step(step("document_question", "waiting_input", code="MODEL_REPLY_INVALID"))
            continue
        preflight()
        if decision["answerability"] == "conflicting":
            executor._record_step(step("document_question", "conflict", code="EVIDENCE_CONFLICT"))
            continue
        if decision["answerability"] != "answerable" or not decision["_resolved"]:
            executor._record_step(step("document_question", "waiting_input", code="NO_DIRECT_ANSWER"))
            continue
        excerpts, sources = [], {}
        for _, index, quote in decision["_resolved"]:
            item = eligible[index]
            if not 8 <= len(quote) <= 400 or quote not in item["quote"]:
                raise DomainError("VKS_INVALID_EVIDENCE", "补写引文与资料不匹配", 422)
            source = item["source"]
            sources[source["document_id"]] = source["document_revision_id"]
            excerpts.append("> **资料原文** · " + escape(" ".join(quote.split())))
        text = heading + "\n\n" + "\n\n".join(excerpts)
        if text == part.content.rstrip():
            continue
        text += part.content[len(part.content.rstrip()) :]
        write = {
            "document_id": row.entity_id,
            "base_revision_id": row.id,
            "expected_body_sha256": body_hash(row),
            "row_version": row.metadata_json.get("row_version", 1),
            "evidence_pack_ids": [pack_id],
            "markdown": row.content.replace(part.content, text, 1),
            "reason": "用已核对的资料原文补充空白问题章节",
        }
        executor._change(
            lambda s, j, r, a, c, state, key=key, sources=sources, text=text: state.update(
                filled_question=key, answer_hash=sha(text.rstrip()), answer_sources=sources
            )
        )
        return ChangeSetService(service).prepare(
            actor,
            pid,
            {
                "analysis_set_id": aid,
                "expected_selection_version": scope["selection_version"],
                "writes": [write],
                "mode": "atomic",
            },
            "maintenance-prepare." + origin["origin_run_id"],
            origin=origin,
        )
    return None
