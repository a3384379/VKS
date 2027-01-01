"""Bounded draft reference repair for the autonomous knowledge watch."""

from sqlalchemy import select

from .business_graph_gap_ai import gap_model_config
from .document_change_sets import MAX_MARKDOWN_BYTES, ChangeSetService
from .document_reference_suggestions import SUPPORTED, _may_send, suggest_reference
from .document_references import DocumentReferenceService, body_hash, finish_rebuild_job, prepare_rebuild_job
from .documents import MAX_DRAFT_BYTES
from .knowledge_maintenance_models import KnowledgeMaintenanceRun as Run
from .models import Analysis, Entity, Job, Revision, Selection
from .service import DomainError, canonical, sha


def _recover_choices(s, run, event, version):
    """Recover only the latest limit failure or interrupted credential wait."""
    recovery = event.inputs_json.get("reference_recovery") or event.inputs_json.get("model_restored")
    if not recovery and event.kind != "manual":
        return {}
    previous = s.scalar(
        select(Run)
        .where(
            Run.rule_id == run.rule_id,
            Run.rule_version == run.rule_version,
            Run.project_id == run.project_id,
            Run.owner_id == run.owner_id,
            Run.analysis_set_id == run.analysis_set_id,
            Run.id != run.id,
        )
        .order_by(Run.created_at.desc(), Run.id.desc())
        .limit(1)
    )
    if not previous or (recovery and previous.id != recovery):
        return {}
    state = previous.checkpoint_json
    if (
        state.get("covered_version") != version
        or state.get("state") != "waiting_input"
        or state.get("change_set_id")
        or state.get("continuation")
        or not (job := s.get(Job, previous.job_id))
        or job.state != "succeeded"
    ):
        return {}
    if state.get("waiting_for_model"):
        return state.get("reference_choices", {})
    if not any(step.get("code") == "VKS_LIMIT_EXCEEDED" for step in state.get("steps", [])):
        return {}
    return {
        key: saved
        for key, saved in state.get("reference_choices", {}).items()
        if key in state.get("evaluation_calls", {})
    }


def _verified_target(s, service, actor, run, item, saved, config):
    """Recheck the exact model inputs and the current target before reusing a decision."""
    pid, aid = run.project_id, run.analysis_set_id
    if saved["fingerprint"] != sha(canonical(item)):
        return None
    target = saved["target"]
    original = s.get(Revision, target["document_revision_id"])
    if not original or not _may_send(s, service, actor, pid, original, config):
        return None
    selected = s.get(Selection, (aid, original.entity_id))
    if not selected:
        return None
    current = s.get(Revision, selected.entity_revision_id)
    if not current:
        return None
    if current.id != original.id:
        # A previous prefix may itself have bound links in this target.
        # Only follow a receipt from that exact prefix, never a user edit.
        prior = s.get(Run, saved["prepared_by"]) if saved.get("prepared_by") else None
        if (
            not prior
            or prior.rule_id != run.rule_id
            or prior.rule_version != run.rule_version
            or prior.owner_id != run.owner_id
            or prior.analysis_set_id != aid
            or current.id not in prior.checkpoint_json.get("new_revision_ids", [])
            or current.name != original.name
            or body_hash(current) != body_hash(original)
        ):
            return None
    for rid in (
        item["source_document_revision_id"],
        item.get("source_section_revision_id"),
        current.id,
        target["section_revision_id"],
    ):
        if not rid:
            continue
        row = s.get(Revision, rid)
        if not row or not _may_send(s, service, actor, pid, row, config):
            return None
        selected = s.get(Selection, (aid, row.entity_id))
        if not selected or selected.entity_revision_id != rid:
            return None
    if (
        body_hash(s.get(Revision, target["section_revision_id"]) if target["section_revision_id"] else current)
        != target["content_sha256"]
    ):
        return None
    return {**target, "document_revision_id": current.id}


def _prepare_batch(service, actor, pid, aid, version, run_id, origin, changes):
    """Only prepare one legal prefix. A single oversized source cannot block the rest."""
    changesets = ChangeSetService(service)
    oversized = []
    size = len(changes)
    while changes:
        batch = changes[:size]
        try:
            plan = changesets.prepare(
                actor,
                pid,
                {"analysis_set_id": aid, "expected_selection_version": version, "mode": "atomic", "writes": batch},
                "maintenance-references." + run_id + "." + sha(canonical(batch)),
                origin=origin,
            )
            return plan, batch, oversized
        except DomainError as error:
            if error.code != "VKS_LIMIT_EXCEEDED" or error.status != 413:
                raise
            if size > 1:
                size //= 2
            else:
                oversized.append(changes[0])
                changes = changes[1:]
                size = len(changes)
    return None, [], oversized


def validate_reference_plan(service, s, actor, run):
    """Close the gap between preparing an autonomous reference plan and applying it."""
    from .ai_gateway import ModelPolicy

    state = run.checkpoint_json
    pid = run.project_id
    settings = s.scalar(select(ModelPolicy.settings).where(ModelPolicy.project_id == pid).with_for_update())
    revision_ids = state.get("reference_input_ids")
    if not revision_ids or state.get("reference_policy") != sha(canonical([actor.id, sorted(actor.scopes), settings])):
        raise DomainError("VKS_EVIDENCE_STALE", "引用写入前授权或模型策略已变化", 412)
    model = gap_model_config(service, actor, pid, session=s, background=True)
    for rid in revision_ids:
        row = s.get(Revision, rid)
        selected = s.get(Selection, (run.analysis_set_id, row.entity_id)) if row else None
        if (not selected or selected.entity_revision_id != rid
                or not _may_send(s, service, actor, pid, row, model)):
            raise DomainError("VKS_EVIDENCE_STALE", "引用写入前来源或目标已变化", 412)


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

        settings = s.scalar(select(ModelPolicy.settings).where(ModelPolicy.project_id == pid))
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
                    settings,
                    [[eid, name, body or raw] for eid, name, body, raw in facts],
                ]
            )
        )
        if run.checkpoint_json.get("reference_retry"):
            # The handoff was saved but the worker stopped before completion.
            return None, True
        retry = run.checkpoint_json.get("retry_item")
        prefix = "reference." + corpus + "."
        if retry and retry.startswith("reference.") and not retry.startswith(prefix):
            raise DomainError("VKS_EVIDENCE_STALE", "重试前引用核对范围已变化", 412)
        choices = run.checkpoint_json.get("reference_choices") or _recover_choices(s, run, event, version)
        confirmed = {key: choice for key, choice in choices.items() if key.startswith(prefix)}
        skipped = set()
        for calls in s.scalars(select(Run.checkpoint_json["evaluation_calls"]).where(Run.rule_id == run.rule_id)):
            for key, status in (calls or {}).items():
                if key.startswith(prefix) and key != retry and key not in confirmed and status != "not_sent":
                    skipped.add(key[len(prefix) :])

    def check_context(s, principal):
        current = s.scalar(select(ModelPolicy.settings).where(ModelPolicy.project_id == pid))
        if principal.id != actor.id or principal.scopes != actor.scopes or current != settings:
            raise DomainError("VKS_EVIDENCE_STALE", "引用核对期间授权或模型策略已变化", 412)

    # A rebuild can end this window before model matching starts.
    if confirmed != run.checkpoint_json.get("reference_choices", {}):
        executor._change(lambda s, j, r, a, c, state: state.update(reference_choices=confirmed))
    limit = min(8, config.limits.max_model_calls)
    form = {"analysis_set_id": aid, "resolution_status": sorted(SUPPORTED), "page": 1, "limit": limit or 1}
    page = references._read(actor, pid, form, checking=True, skip_ids=skipped)
    service._version(page["scope"]["selection_version"], version)
    summary = page.get("summary") or {}
    counts = {
        "references_checked": summary.get("checked_reference_count", 0),
        "references_pending": summary.get("unresolved_reference_count", 0),
        "references_changed": summary.get("changed_reference_count", 0),
    }
    if not event.inputs_json.get("references_first") and (page["items"] or not summary):
        payload = {"analysis_set_id": aid, "selection_version": version}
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
        model = gap_model_config(service, actor, pid, background=True)
    except DomainError as error:
        if error.code != "VKS_MODEL_NOT_CONFIGURED":
            raise
        executor._record_step(step("match_reference", "waiting_input", code=error.code))
        return None, False
    # Coalesce independent source documents into one atomic apply and graph scan.
    writes = {}
    # Replay only the already confirmed set first. A restart after prepare
    # must not fill positions vacated by negative answers with new model calls.
    pending = [item for item in page["items"] if prefix + item["reference_id"] in confirmed]
    items = pending if pending and not retry else page["items"]
    verified = {}
    with executor.reader.db() as s:
        _, _, principal, _ = executor._fence(s)
        check_context(s, principal)
        for item in items:
            rid = item["source_document_revision_id"]
            key = prefix + item["reference_id"]
            if key in confirmed:
                verified[key] = _verified_target(s, service, actor, run, item, confirmed[key], model)
            if rid in writes:
                continue
            if len(writes) == config.limits.max_documents:
                break
            source = s.get(Revision, rid)
            size = len(source.content.encode())
            if size > min(MAX_DRAFT_BYTES, MAX_MARKDOWN_BYTES):
                writes[rid] = None
                continue
            writes[rid] = {
                "document_id": source.entity_id,
                "base_revision_id": rid,
                "row_version": source.metadata_json.get("row_version", 1),
                "expected_body_sha256": body_hash(source),
                "reason": "自动核对失效引用并绑定已验证目标",
                "reference_patches": [],
            }
    for item in items:
        rid = item["source_document_revision_id"]
        if rid not in writes:
            break
        ref = item["reference_id"]
        key = prefix + ref
        fingerprint = sha(canonical(item))
        if writes[rid] is None or (key in verified and not verified[key]):
            code = "VKS_LIMIT_EXCEEDED" if writes[rid] is None else "VKS_EVIDENCE_STALE"

            def blocked(s, j, r, principal, policy, state, key=key, code=code):
                state["evaluation_calls"] = {**state.get("evaluation_calls", {}), key: code}
                state["steps"] = [*state.get("steps", []), step("match_reference", "waiting_input", code=code)]
                state["reference_choices"] = {k: v for k, v in state.get("reference_choices", {}).items() if k != key}

            executor._change(blocked)
            continue
        if key in confirmed:
            choice = verified[key]
        else:
            if executor._claim_model(key, fingerprint) is not True:
                if key == retry:
                    # A proven ModelNotSent used the final slot. Preserve all
                    # decisions before writing anything: even a binding-only
                    # write could invalidate this same source's retry input.
                    def defer(s, j, r, principal, policy, state, key=key, fingerprint=fingerprint, ref=ref):
                        check_context(s, principal)
                        service._version(s.get(Analysis, aid).selection_version, version)
                        if state.get("retry_input_sha256") != fingerprint:
                            raise DomainError("VKS_EVIDENCE_STALE", "重试前引用已变化", 412)
                        state["reference_retry"] = {
                            "retry_item": state.pop("retry_item"),
                            "retry_input_sha256": state.pop("retry_input_sha256"),
                            "reference_previous_attempts": state.get("reference_previous_attempts", 0)
                            + state.pop("retry_attempt_number"),
                        }
                        state["evaluation_calls"] = {**state["evaluation_calls"], key: "not_sent"}
                        state["reference_cursor"] = ref

                    executor._change(defer)
                    return None, True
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

            def retain(s, j, r, principal, policy, state, key=key, choice=choice, fingerprint=fingerprint):
                check_context(s, principal)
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
            {
                "op": "bind",
                "reference_id": ref,
                "expected_source_declaration_sha256": item["declaration_sha256"],
                "target": target,
                "expect_target": {**target, "content_sha256": choice["content_sha256"]},
            }
        )

    changes = [write for write in writes.values() if write and write["reference_patches"]]
    plan, batch, oversized = _prepare_batch(service, actor, pid, aid, version, run.id, origin, changes)

    def remember(s, j, r, principal, policy, state):
        check_context(s, principal)
        service._version(s.get(Analysis, aid).selection_version, version)
        remaining = dict(state.get("reference_choices", {}))
        calls = dict(state.get("evaluation_calls", {}))
        for write in [*batch, *oversized]:
            for patch in write["reference_patches"]:
                key = prefix + patch["reference_id"]
                remaining.pop(key, None)
                if write in oversized:
                    calls[key] = "oversized"
        for _ in oversized:
            state["steps"] = [
                *state.get("steps", []),
                step("match_reference", "waiting_input", code="VKS_LIMIT_EXCEEDED"),
            ]
        state["evaluation_calls"] = calls
        if remaining:
            state["reference_choices"] = {
                key: {**saved, "target": verified.get(key, saved["target"]), "prepared_by": run.id}
                for key, saved in remaining.items()
            }
        else:
            state.pop("reference_choices", None)
        state["reference_cursor"] = ref
        if plan:
            sources = {item["reference_id"]: item.get("source_section_revision_id") for item in items}
            inputs = {write["base_revision_id"] for write in batch}
            for write in batch:
                for patch in write["reference_patches"]:
                    inputs.update([sources[patch["reference_id"]], *patch["target"].values()])
            state.update(
                reference_policy=sha(canonical([principal.id, sorted(principal.scopes), settings])),
                reference_input_ids=sorted(inputs - {None}),
                change_set_id=plan["change_set_id"],
                view={},
                view_fingerprint=None,
                reference_writes=sum(len(w["reference_patches"]) for w in batch),
            )
            state["steps"] = [*state.get("steps", []), step("prepare_document_changes")]

    executor._change(remember)
    return plan, True
