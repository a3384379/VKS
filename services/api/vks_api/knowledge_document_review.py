"""Review related business statements and maintain system-authored answer excerpts."""

import re
from itertools import dropwhile

from sqlalchemy import select

from .business_graph_gap_ai import evaluate_gap_materials, gap_model_config
from .document_change_sets import ChangeSetService
from .document_references import body_hash
from .documents import MAX_DRAFT_BYTES, DocumentService
from .graph_review_citations import ReplyRejected
from .knowledge_evidence import EvidenceCollect, collect_evidence, require_current_evidence_pack
from .knowledge_maintenance_models import KnowledgeMaintenanceRun
from .knowledge_search import SearchControl
from .models import Entity, KnowledgeOriginEvent, Revision, Selection
from .reading import revision_policy
from .service import DomainError, canonical, sha

QUESTION = re.compile(r"^(#{1,6} +([^\n]{3,240}[？?]))\s*(?:待补充|TODO)?\s*$")


# Compare distinct sources about a specific business subject, never generic chapter labels.
_RULE = re.compile(r"规则|条件|期限|标准|限制|计算|退款|收费|费率|审批|权限|必须|不得|仅限|生效|"
                   r"\b(?:must|shall|policy|rules?|deadline|refunds?|requires?)\b", re.IGNORECASE)
_HEADING = re.compile(r"^#{1,6} +([^\n？?]{4,120})$")


def statement_topic(part):
    title, _, body = part.content.partition("\n")
    match = _HEADING.fullmatch(title)
    if not match or not 8 <= len(body.strip()) <= 2600 or not _RULE.search(part.content):
        return None
    if any(mark in body for mark in ("**资料原文**", "**引用更新**", "<!-- vks:", "\n#")):
        return None
    topic = re.sub(r"^(?:\d+\.)*\d+[、. ]+|[（(](?:新版|旧版|修订版|v\d+)[）)]$", "", match[1].strip(), flags=re.IGNORECASE)
    topic = " ".join(topic.casefold().split())
    if len(topic) >= 4 and topic not in {"业务规则", "业务说明", "注意事项", "权限管理", "操作说明", "rules", "policy"}:
        return topic
    return None


def candidates(executor, actor, pid, aid):
    with executor.reader.db() as s:
        _, run, _, _ = executor._fence(s)
        # Only refresh a section whose complete body still equals our last write.
        # A manual change or compensation is a persistent opt-out for this question.
        filled, reviews = {}, {}
        for checkpoint in s.scalars(
            select(KnowledgeMaintenanceRun.checkpoint_json)
            .where(KnowledgeMaintenanceRun.rule_id == run.rule_id)
            .order_by(KnowledgeMaintenanceRun.created_at.desc())
        ):
            for target, outcome in checkpoint.get("question_reviews", {}).items():
                reviews.setdefault(target, outcome)
            if checkpoint.get("new_revision_ids") and checkpoint.get("filled_question"):
                filled.setdefault(checkpoint["filled_question"], checkpoint)
                if checkpoint.get("answer_evidence"):
                    reviews.setdefault(checkpoint["answer_section"], {
                        "body": checkpoint["answer_hash"], "evidence": checkpoint["answer_evidence"],
                    })
        selected = dict(
            s.execute(
                select(Selection.entity_id, Selection.entity_revision_id).where(Selection.analysis_set_id == aid)
            ).all()
        )
        seen = set()
        duplicate = False
        from .read_projections import generation, owner

        stamp = generation(s, pid, material=True) if owner(executor.service, actor) else None
        cache_key = (pid, aid, actor.id, tuple(sorted(actor.scopes)), stamp)
        cached = getattr(executor.service, "_maintenance_documents", None)
        statement = (
            select(Revision)
            .join(Selection, Selection.entity_revision_id == Revision.id)
            .join(Entity, Entity.id == Revision.entity_id)
            .where(Selection.analysis_set_id == aid, Revision.project_id == pid, Entity.type == "document")
            .order_by(Entity.id)
        )
        # Only reuse IDs. Rebuild groups, permissions and review history each time.
        if stamp and cached and cached[0] == cache_key:
            statement = statement.where(Revision.id.in_(cached[1]))
            duplicate = cached[2]
        rows = s.scalars(statement)
        found, topics, scanned = [], {}, []

        for row in rows:
            if not executor.service._visible_revision(s, actor, pid, row):
                continue
            if body_hash(row) in seen:
                duplicate = True
            seen.add(body_hash(row))
            if not any(mark in row.content for mark in ("？", "?")) and not _RULE.search(row.content):
                continue
            chapters = DocumentService._sections(s, s.get(Entity, row.entity_id), row, aid)
            if not all(executor.service._visible_revision(s, actor, pid, part) for part in chapters):
                continue
            for part in chapters:
                if part.entity_id in row.metadata_json.get("locked_section_ids", []):
                    continue
                heading = part.content.partition("\n")[0]
                match = QUESTION.fullmatch(heading)
                if not match:
                    topic = statement_topic(part)
                    if topic and row.content.count(part.content) == 1:
                        scanned.append(row.id)
                        topics.setdefault(topic, []).append((row, part))
                    continue
                if row.content.count(part.content) != 1:
                    continue
                scanned.append(row.id)
                key = sha(canonical([row.entity_id, match[2]]))
                previous = filled.get(key)
                if previous:
                    if previous.get("answer_hash") != sha(part.content.rstrip()):
                        continue
                    if previous.get("answer_section", part.entity_id) != part.entity_id:
                        continue
                elif not QUESTION.fullmatch(part.content):
                    continue
                sources = (previous or {}).get("answer_sources", {})
                unchanged = {doc for doc, rev in sources.items() if selected.get(doc) == rev}
                found.append((row, part, match[1], match[2], key, unchanged, reviews.get(part.entity_id), ()))
        for topic, group in topics.items():
            # Refuse ambiguous duplicate headings and incomplete comparisons.
            if not 2 <= len(group) <= 6 or len({doc.entity_id for doc, _ in group}) != len(group):
                continue
            group = list({section.content.strip(): (doc, section) for doc, section in reversed(group)}.values())[::-1]
            if len({section.content.partition("\n")[2].strip() for _, section in group}) < 2:
                continue
            if sum(len(section.content) for _, section in group) > 6000:
                continue
            row, part = group[0]
            key = sha(canonical(["statement", topic]))
            found.append((row, part, "", topic, key, set(), reviews.get(key), group))
        if stamp and len(scanned) <= 800:
            executor.service._maintenance_documents = (cache_key, tuple(set(scanned)), duplicate)
        return found, duplicate


def _review_text(session, revision):
    # A detached revision cannot resolve external payloads. Materialize only
    # the selected batch while the instance's verified reader is available.
    if revision.external_content_hash:
        from types import SimpleNamespace

        current = session.get(Revision, revision.id)
        return SimpleNamespace(id=current.id, entity_id=current.entity_id, content=current.content,
                               metadata_json=current.metadata_json, semantic_content_sha256=current.semantic_content_sha256)
    return revision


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
    for index, (row, part, heading, question, key, unchanged, last, group) in enumerate(entries[:8]):
        if not budget:
            # Keep the last attempted item, including a rejected answer.
            # Going back to the start would resubmit the same prefix.
            executor._change(lambda s, j, r, a, c, state: state.setdefault("after_document", cursor))
            break

        def advance(s, j, r, a, c, state, index=index, row=row, part=part):
            if index + 1 < len(entries):
                state["after_document"] = row.entity_id + part.id
            else:
                state.pop("after_document", None)

        executor._change(advance)
        if row.external_content_hash or part.external_content_hash or any(section.external_content_hash for _, section in group):
            with executor.reader.db() as s:
                executor._fence(s)
                row, part = _review_text(s, row), _review_text(s, part)
                group = [(doc, _review_text(s, section)) for doc, section in group]
        settings = gap_model_config(service, actor, pid, background=True)
        request = EvidenceCollect(
            analysis_set_id=aid,
            question=question,
            max_items=len(group) or 16,
            max_total_chars=8000,
            page_size=8,
            max_page_chars=6000 if group else 3600,
            **view,
        )
        pins = [
            {"entity": {"type": "section", "entity_revision_id": section.id},
             "document_revision_id": doc.id, "excerpt": section.content}
            for doc, section in group
        ]
        pack_id = collect_evidence(
            service, actor, pid, request.model_dump(mode="json", exclude_none=True), control=SearchControl(background=True), edit_hits=pins
        )["pack_id"]
        action = "review_statement" if group else "document_question"
        executor._record_step(step(action, pack_id=pack_id))

        def inputs(pack_id=pack_id, row=row, part=part, settings=settings, group=group):
            with executor.reader.db() as s:
                executor._fence(s)
                pack = require_current_evidence_pack(service, s, actor, pid, pack_id)
                if pack["scope"]["scope_fingerprint"] != scope["scope_fingerprint"]:
                    raise DomainError("VKS_EVIDENCE_STALE", "维护范围已变化", 412)
                supporting = [{"document_revision_id": row.id, "section_revision_id": part.id}]
                items = executor._approved(s, actor, pid, settings, supporting,
                                           pack["items"][:len(group)] if group else pack["items"])
                return pack["fingerprint"], [
                    item
                    for item in items
                    if (group or item["source"]["document_id"] != row.entity_id)
                    and not any(
                        any(revision_policy(s, s.get(Revision, rid)).values())
                        for rid in (item["source"]["document_revision_id"], item["source"].get("section_revision_id"))
                        if rid
                    )
                ]

        fingerprint, eligible = inputs()
        if group and [(item["source"].get("section_revision_id"), item["quote"]) for item in eligible] != [
            (section.id, section.content) for _, section in group
        ]:
            continue
        if not eligible:
            executor._record_step(step("document_question", "waiting_input", code="NO_DOCUMENT_EVIDENCE"))
            continue
        # Pack IDs, selection versions and hit ordering can change on unrelated imports.
        # Only compare excerpts after rechecking visibility, export policy and exact spans.
        evidence = sha(canonical([question, sorted({item["quote"] for item in eligible})]))
        if not unchanged.issubset({item["source"]["document_id"] for item in eligible}):
            # Never replace an answer when a still-current source fell outside the pack.
            executor._record_step(step("document_question", "waiting_input", code="NO_DOCUMENT_EVIDENCE"))
            continue
        if last and last["body"] == sha(part.content.rstrip()) and last["evidence"] == evidence:
            if last.get("code"):
                executor._record_step(step(action, last["state"], code=last["code"], pack_id=pack_id))
            continue

        def remember_review(state="completed", code=None, part=part, evidence=evidence, action=action,
                            pack_id=pack_id, target=key if group else part.entity_id, linked=(), exhausted=budget == 1):
            def save(s, j, r, a, c, checkpoint):
                outcome = {"body": sha(part.content.rstrip()), "evidence": evidence, "state": state, "code": code}
                checkpoint["question_reviews"] = {**checkpoint.get("question_reviews", {}), target: outcome}
                if linked:
                    # A new compatible source can expand the binding without a
                    # selection change. Reopen the prototype phase for it.
                    checkpoint.pop("prototype_checked_version", None)
                    checkpoint["related_sections"] = [*checkpoint.get("related_sections", []), list(linked)]
                    if exhausted or event.inputs_json.get("prototype_first"):
                        checkpoint["prototype_first"] = True
            executor._change(save)
            if code:
                executor._record_step(step(action, state, code=code, pack_id=pack_id))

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
                        "missing": (
                            "比较同一业务对象、条件、范围和生效时间。结论冲突时引用双方原文。仅当各章节明确互补且可同时适用时回答并逐章引用，否则判为依据不足。"
                            if group else
                            "核对同一对象、适用范围和生效条件。只有明确替代旧规则时才采用新规则，"
                            "有不同结论且无法确定适用范围或生效先后时判为冲突，引用双方原文。"
                            if unchanged else "可直接回答该问题的原文"
                        ),
                        "excerpts": [item["quote"] for item in eligible],
                    }
                ],
                preflight=preflight,
                on_usage=executor._document_usage,
                expected_config=settings,
                dispatch_context=("document", [aid, part.id], fingerprint),
                structured=True,
            )["q1"]
        except ReplyRejected:
            executor._record_step(step(action, "waiting_input", code="MODEL_REPLY_INVALID"))
            continue
        preflight()
        if decision["answerability"] == "conflicting":
            remember_review("conflict", "EVIDENCE_CONFLICT")
            continue
        if decision["answerability"] != "answerable" or not decision["_resolved"]:
            remember_review("waiting_input", "NO_DIRECT_ANSWER")
            continue
        excerpts, sources = [], {}
        for _, index, quote in decision["_resolved"]:
            item = eligible[index]
            if not 8 <= len(quote) <= 400 or quote not in item["quote"]:
                raise DomainError("VKS_INVALID_EVIDENCE", "补写引文与资料不匹配", 422)
            source = item["source"]
            sources[source["document_id"]] = source["document_revision_id"]
            excerpts.append("> **资料原文** · " + escape(" ".join(quote.split())))
        if group:
            # Human statements are immutable here. Only jointly cited compatible
            # sections may expand the sources of a model-owned prototype binding.
            linked = tuple(section.id for _, section in group) if len(sources) == len(group) else ()
            remember_review(linked=linked)
            continue
        text = heading + "\n\n" + "\n\n".join(excerpts)
        if text == part.content.rstrip():
            remember_review()
            continue
        text += part.content[len(part.content.rstrip()) :]
        write = {
            "document_id": row.entity_id,
            "base_revision_id": row.id,
            "expected_body_sha256": body_hash(row),
            "row_version": row.metadata_json.get("row_version", 1),
            "evidence_pack_ids": [pack_id],
            "markdown": row.content.replace(part.content, text, 1),
            "reason": "用已核对的资料原文维护问题章节",
        }
        if len(write["markdown"].encode()) > MAX_DRAFT_BYTES:
            executor._record_step(step("prepare_document_changes", "waiting_input", code="VKS_LIMIT_EXCEEDED"))
            continue
        try:
            plan = ChangeSetService(service).prepare(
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
        except DomainError as error:
            if error.code != "VKS_LIMIT_EXCEEDED" or error.status != 413:
                raise
            executor._record_step(step("prepare_document_changes", "waiting_input", code=error.code))
            continue
        executor._change(
            lambda s, j, r, a, c, state, key=key, sources=sources, text=text, part=part, evidence=evidence: state.update(
                filled_question=key, answer_hash=sha(text.rstrip()), answer_sources=sources,
                answer_section=part.entity_id, answer_evidence=evidence,
            )
        )
        return plan
    return None
