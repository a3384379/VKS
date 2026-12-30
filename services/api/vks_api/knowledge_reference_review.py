"""Bounded draft reference repair for the autonomous knowledge watch."""

from sqlalchemy import select

from .business_graph_gap_ai import gap_model_config
from .document_change_sets import MAX_MARKDOWN_BYTES, ChangeSetService
from .document_reference_suggestions import SUPPORTED, suggest_reference
from .document_references import DocumentReferenceService, body_hash, finish_rebuild_job, prepare_rebuild_job
from .knowledge_maintenance_models import KnowledgeMaintenanceRun as Run
from .models import Analysis, Entity, Revision, Selection
from .service import DomainError, canonical, sha


def review_references(executor, actor, pid, aid, origin, event, config, step):
    service = executor.service
    references = DocumentReferenceService(service)
    with executor.reader.db() as s:
        job, run, _, _ = executor._fence(s)
        version = job.input_json["expected_selection_version"]
        service._version(s.get(Analysis, aid).selection_version, version)
        # Binding-only changes create new revisions. Keep the same negative
        # decisions until the actual corpus, permissions or model changes.
        from .ai_gateway import ModelPolicy

        policy = s.scalar(select(ModelPolicy).where(ModelPolicy.project_id == pid))
        facts = s.execute(
            select(Entity.id, Revision.name, Revision.semantic_content_sha256, Revision.content_sha256)
            .join(Revision, Revision.entity_id == Entity.id)
            .join(Selection, Selection.entity_revision_id == Revision.id)
            .where(Selection.analysis_set_id == aid, Entity.type == "document")
            .order_by(Entity.id)
        )
        corpus = sha(
            canonical(
                [
                    aid,
                    sorted(actor.scopes),
                    policy.settings if policy else None,
                    [[eid, name, body or raw] for eid, name, body, raw in facts],
                ]
            )
        )
        retry = run.checkpoint_json.get("retry_item")
        confirmed = run.checkpoint_json.get("reference_choices", {})
        prefix = "reference." + corpus + "."
        skipped = set()
        for calls in s.scalars(select(Run.checkpoint_json["evaluation_calls"]).where(Run.rule_id == run.rule_id)):
            for key, status in (calls or {}).items():
                if key.startswith(prefix) and key != retry and key not in confirmed and status != "not_sent":
                    skipped.add(key[len(prefix) :])

    limit = min(8, config.limits.max_model_calls)
    form = dict(analysis_set_id=aid, resolution_status=sorted(SUPPORTED), page=1, limit=limit or 1)
    page = references._read(actor, pid, form, checking=True, skip_ids=skipped)
    service._version(page["scope"]["selection_version"], version)
    summary = page.get("summary") or {}
    counts = dict(
        references_checked=summary.get("checked_reference_count", 0),
        references_pending=summary.get("unresolved_reference_count", 0),
        references_changed=summary.get("changed_reference_count", 0),
    )
    if not event.inputs_json.get("references_first") and (page["items"] or not summary):
        payload = dict(analysis_set_id=aid, selection_version=version)
        prepared = prepare_rebuild_job(service, actor, pid, payload)

        def rebuild(s, j, r, principal, policy, state):
            result = finish_rebuild_job(service, s, principal, pid, payload, prepared)
            fixed = result["repair"]["repaired_count"] or 0
            counts["references_fixed"] = fixed
            counts["references_pending"] = sum(result["repair"]["remaining"].values())
            state["totals"] = {**state.get("totals", {}), **counts}
            if result["scope"]["selection_version"] != version or fixed or not summary:
                state.update(
                    reference_cursor="rebuild",
                    pending_snapshot=bool(prepared[1]),
                    snapshot_version=result["scope"]["selection_version"],
                )
                return True

        if executor._change(rebuild):
            return None, True

    def report(s, j, r, principal, policy, state):
        state["totals"] = {**state.get("totals", {}), **counts}

    executor._change(report)
    if not page.get("summary"):
        executor._record_step(step("match_reference", "waiting_input", code="VKS_REFERENCE_INDEX_INVALID"))
    if not limit or not page["items"]:
        return None, False

    # A missing background credential must not consume a claim. The watch
    # automatically resumes after the model connection is restored.
    try:
        gap_model_config(service, actor, pid, background=True)
    except DomainError as error:
        if error.code != "VKS_MODEL_NOT_CONFIGURED":
            raise
        executor._record_step(step("match_reference", "waiting_input", code=error.code))
        return None, False
    # Coalesce independent source documents into one atomic apply and graph scan.
    writes = {}
    remaining = MAX_MARKDOWN_BYTES
    with executor.reader.db() as s:
        executor._fence(s)
        for item in page["items"]:
            rid = item["source_document_revision_id"]
            if rid in writes:
                continue
            if len(writes) == config.limits.max_documents:
                break
            source = s.get(Revision, rid)
            size = len(source.content.encode())
            if size > remaining:
                if not writes:
                    writes[rid] = None
                break
            remaining -= size
            writes[rid] = dict(
                document_id=source.entity_id,
                base_revision_id=rid,
                row_version=source.metadata_json.get("row_version", 1),
                expected_body_sha256=body_hash(source),
                reason="自动核对失效引用并绑定已验证目标",
                reference_patches=[],
            )
    for item in page["items"]:
        rid = item["source_document_revision_id"]
        if rid not in writes:
            break
        ref = item["reference_id"]
        key = prefix + ref
        fingerprint = sha(canonical(item))
        if writes[rid] is None:

            def oversized(s, j, r, principal, policy, state):
                state["evaluation_calls"] = {**state.get("evaluation_calls", {}), key: "oversized"}
                state["steps"] = [
                    *state.get("steps", []),
                    step("match_reference", "waiting_input", code="VKS_LIMIT_EXCEEDED"),
                ]

            executor._change(oversized)
            continue
        if key in confirmed:
            # Only reuse in this same fenced run. Apply still checks both endpoints.
            saved = confirmed[key]
            if saved["fingerprint"] != fingerprint:
                raise DomainError("VKS_EVIDENCE_STALE", "重试前引用已变化", 412)
            choice = saved["target"]
        else:
            if executor._claim_model(key, fingerprint) is not True:
                break
            try:
                choice = suggest_reference(service, actor, pid, {**page, "items": [item]}, maintenance=executor)[
                    "target"
                ]
            except DomainError as error:
                if error.code in {"VKS_FORBIDDEN", "VKS_INVALID_INPUT", "VKS_LIMIT_EXCEEDED"}:
                    executor._record_step(step("match_reference", "waiting_input", code=error.code))
                    continue
                raise
            if not choice:
                executor._record_step(step("match_reference", "waiting_input", code="NO_DIRECT_ANSWER"))
                continue

            def retain(s, j, r, principal, policy, state):
                state["reference_choices"] = {
                    **state.get("reference_choices", {}),
                    key: {
                        "fingerprint": fingerprint,
                        "target": {
                            field: choice[field]
                            for field in ("document_revision_id", "section_revision_id", "content_sha256")
                        },
                    },
                }

            executor._change(retain)
        target = {key: choice[key] for key in ("document_revision_id", "section_revision_id")}
        writes[rid]["reference_patches"].append(
            dict(
                op="bind",
                reference_id=ref,
                expected_source_declaration_sha256=item["declaration_sha256"],
                target=target,
                expect_target={**target, "content_sha256": choice["content_sha256"]},
            )
        )

    plan = None
    changes = [write for write in writes.values() if write and write["reference_patches"]]
    if changes:
        plan = ChangeSetService(service).prepare(
            actor,
            pid,
            {
                "analysis_set_id": aid,
                "expected_selection_version": version,
                "mode": "atomic",
                "writes": changes,
            },
            "maintenance-references." + run.id,
            origin=origin,
        )

    def remember(s, j, r, principal, policy, state):
        service._version(s.get(Analysis, aid).selection_version, version)
        state.pop("reference_choices", None)
        state["reference_cursor"] = ref
        if plan:
            state.update(
                change_set_id=plan["change_set_id"],
                view={},
                view_fingerprint=None,
                reference_writes=sum(len(w["reference_patches"]) for w in changes),
            )
            state["steps"] = [*state.get("steps", []), step("prepare_document_changes")]

    executor._change(remember)
    return plan, True
