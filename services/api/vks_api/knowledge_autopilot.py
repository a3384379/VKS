"""A draft-owned maintenance subscription backed by the existing fenced job queue."""

from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select, tuple_

from .business_graph_gap_ai import gap_model_config
from .knowledge_maintenance import _enqueue, _missing, run_projection
from .knowledge_maintenance_contracts import MaintenanceRuleFields
from .knowledge_maintenance_models import KnowledgeMaintenanceRule as Policy
from .knowledge_maintenance_models import KnowledgeMaintenanceRun as Run
from .models import Analysis, Job, KnowledgeOriginEvent, now, uid
from .reading import ReadingService
from .service import DomainError, canonical, sha

AUTO = "ai_watch"


def identity(pid, aid, owner_id):
    return str(uuid5(NAMESPACE_URL, f"vks:maintenance:{pid}/{aid}/{owner_id}"))


def active(s, policy, version):
    return s.scalar(
        select(Run)
        .join(Job, Job.id == Run.job_id)
        .where(
            Run.rule_id == policy.id,
            Run.rule_version == policy.row_version,
            Job.state.in_(("queued", "running", "retry_wait", "cancelling")),
            Job.input_json["expected_selection_version"].as_integer() == version,
        )
        .limit(1)
    )


def pending_batch(s, policy, analysis):
    latest = s.scalar(select(Run).where(Run.rule_id == policy.id, Run.rule_version == policy.row_version)
                      .order_by(Run.created_at.desc(), Run.id.desc()).limit(1))
    if latest and (eid := latest.checkpoint_json.get("continuation")):
        event = s.get(KnowledgeOriginEvent, eid)
        return bool(event and not event.processed and current_continuation(s, policy, analysis, event))
    return False


def background_ready(service, s, actor, pid):
    try:
        gap_model_config(service, actor, pid, session=s, background=True)
    except DomainError as error:
        if error.code != "VKS_MODEL_NOT_CONFIGURED":
            raise
        return False
    return True


def task_totals(cp, pending, *, live=True):
    """Expose aggregate work only. Use elapsed wall time, including dispatch waits."""
    totals = dict(cp.get("totals", {}))
    if pending and not pending.processed:
        wait = (datetime.fromisoformat(pending.created_at) - datetime.fromisoformat(now())).total_seconds()
        if wait > 0 and cp.get("retry_delay"):
            totals["wait_seconds"] = max(1, round(wait))
            totals["waiting_foreground"] = int(bool(cp.get("preview_busy")))
    start = totals.pop("sample_from", None)
    baseline = totals.pop("sample_before", 0)
    done = totals.get("refresh_binding", 0) + totals.get("save_explanation", 0) - baseline
    if cp.get("pending_snapshot"):
        totals["pending_snapshot"] = 1
    if cp.get("prototype_checked_version") is not None and not cp.get("prototype_first"):
        totals["prototype_checked"] = 1
    if not live or totals.get("prototype_checked"):
        for key in ("open_bindings", "open_lectures", "lanes", "wait_seconds", "waiting_foreground"):
            totals.pop(key, None)
    elif start and done > 0:
        elapsed = max(1, int(datetime.fromisoformat(now()).timestamp()) - start)
        totals["seconds_per_item"] = max(1, round(elapsed / done))
    return totals


def check_enrichment(service, actor, pid, aid, *, expected_version, key, binding_ids=None, module_only=False):
    """Queue a one-shot pass through the watch, leaving its subscription unchanged."""
    from .knowledge_maintenance_contracts import AutopilotCommand

    ids = None if binding_ids is None else sorted(set(map(str, binding_ids)))
    if ids is not None and not 1 <= len(ids) <= 10000:
        raise DomainError("VKS_INVALID_INPUT", "请指定 1 至 10000 条关联", 422)
    form = AutopilotCommand(operation="check", analysis_set_id=aid, expected_version=expected_version)
    return control(service, actor, pid, aid, form, key, compact=True,
                   enrichment={"binding_ids": ids, "module_only": module_only})


def control(service, actor, pid, aid, form=None, key=None, *, before=None, compact=False, grouped=False, task_id=None,
            enrichment=None):
    from .graph_read_facts import read_facts
    from .knowledge_maintenance import prefetch_runs

    with (service.db() if form else ReadingService(service).db()) as s, read_facts(
        s, pid, enabled=not form and not compact
    ):
        service.require(s, actor, pid, "knowledge:edit")
        analysis = s.get(Analysis, aid, with_for_update=bool(form))
        if not analysis or analysis.project_id != pid or analysis.state == "frozen":
            raise _missing()
        rid = identity(pid, aid, actor.id)
        policy = s.get(Policy, rid, with_for_update=bool(form))
        if policy and (policy.project_id != pid or policy.owner_id != actor.id or policy.trigger != AUTO):
            raise _missing()

        def change():
            nonlocal policy
            service._version(policy.row_version if policy else 0, form.expected_version)
            if form.operation == "restore_cleanup":
                from .prototype_retirement import restore

                run = s.get(Run, str(form.run_id), with_for_update=True)
                if (not policy or not run or run.rule_id != rid or run.analysis_set_id != aid
                        or run.owner_id != actor.id or run.project_id != pid):
                    raise _missing()
                if active(s, policy, analysis.selection_version) or pending_batch(s, policy, analysis):
                    raise DomainError("VKS_VERSION_CONFLICT", "请等待当前维护任务结束后撤回", 409)
                restore(service, s, actor, analysis, run, form.expected_selection_version)
                return {"id": rid}
            if enrichment:
                from .interactive import InteractiveKnowledgeService
                from .reassociation_batches import pending_migration

                if (pending_migration(s, pid, aid)
                        or policy and (active(s, policy, analysis.selection_version) or pending_batch(s, policy, analysis))):
                    raise DomainError("VKS_VERSION_CONFLICT", "请等待当前维护或迁移任务结束", 409)
                if ids := enrichment.get("binding_ids"):
                    visible = InteractiveKnowledgeService(service).bindings(actor, pid, aid, session=s, metadata_only=True)
                    if set(ids) - {b["id"] for b in visible if not b["excluded"]}:
                        raise _missing()
            if policy is None:
                policy = Policy(id=rid, project_id=pid, owner_id=actor.id, trigger=AUTO, enabled=False)
            if form.operation == "pause":
                # A durable backoff may be minutes away. Cancel it now so a
                # paused watch is never displayed as still waiting to resume.
                waiting = select(Run.job_id).where(Run.rule_id == rid, Run.owner_id == actor.id,
                                                   Run.analysis_set_id == aid)
                for job in s.scalars(select(Job).where(
                    Job.id.in_(waiting), Job.state.in_(("queued", "retry_wait"))
                ).with_for_update()):
                    job.state, job.stage = "cancelled", "CANCELLED"
                    job.cancel_requested, job.lease_until, job.updated_at = True, None, now()
            enabled = form.operation == "enable" or (form.operation == "check" and policy.enabled)
            if not policy.definition_json or policy.enabled != enabled or form.operation == "pause":
                if form.operation == "pause" and policy.definition_json and not policy.enabled:
                    policy.row_version += 1
                policy.enabled = enabled
                policy.definition_json = MaintenanceRuleFields(
                    name="AI 知识维护",
                    enabled=enabled,
                    scope={},
                    trigger="manual",
                    mode="automatic",
                    actions=[
                        "collect_evidence",
                        "reevaluate",
                        "prepare_document_changes",
                        "apply_changes",
                        "acknowledge_handled_references",
                        "save_snapshot",
                    ],
                ).model_dump(mode="json")
                policy.scope_ceiling = sorted(k for k in actor.scopes if service._can(s, actor, pid, k))
                policy.updated_at = now()
                s.add(policy)
                s.flush()
            service.audit(s, actor, pid, "knowledge.autopilot." + form.operation, rid)
            if (form.operation != "pause" and not active(s, policy, analysis.selection_version)
                    and not pending_batch(s, policy, analysis)):
                event = KnowledgeOriginEvent(
                    id=uid(),
                    project_id=pid,
                    analysis_set_id=aid,
                    actor_id=actor.id,
                    kind="manual",
                    processed=True,
                    input_sha256=sha(canonical([aid, key, actor.id])),
                    inputs_json={"selection_version": analysis.selection_version,
                                 **({"enrichment": enrichment, "prototype_only": True} if enrichment else {})},
                )
                s.add(event)
                s.flush()
                queued = _enqueue(service, s, actor, policy, analysis, event, manual=True)
                if enrichment:
                    if not queued:
                        raise _missing()
                    return {"id": rid, "run_id": queued.id}
            return {"id": rid}

        if form:
            request = form.model_dump(mode="json")
            if enrichment:
                request["enrichment"] = enrichment
            receipt = service.idem(s, actor, pid, "knowledge.autopilot", key, request, change)
        recent = []
        statement = select(Run).where(
            Run.rule_id == rid, Run.project_id == pid, Run.owner_id == actor.id, Run.analysis_set_id == aid,
        )
        if form and enrichment:
            # Resolve retries to the original job, not a later check or batch.
            statement = statement.where(Run.id == receipt["run_id"])
        elif task_id:
            root = s.scalar(statement.where(Run.id == task_id, Run.parent_run_id.is_(None)))
            if root is None:
                raise _missing()
            run_projection(service, s, actor, root, compact=True)
            statement = statement.where((Run.parent_run_id == task_id) | (Run.id == task_id))
        elif grouped:
            statement = statement.where(Run.parent_run_id.is_(None))
        if before:
            cursor = s.scalar(statement.with_only_columns(Run.created_at).where(Run.id == before))
            if not cursor:
                raise _missing()
            statement = statement.where(
                tuple_(Run.created_at, Run.id) < (cursor, before)
            )
        limit = 8 if compact else 30
        rows = list(s.scalars(statement.order_by(Run.created_at.desc(), Run.id.desc()).limit(limit + 1)))
        prefetch_runs(service, s, actor, pid, rows[:limit], compact=compact)
        for row in rows[:limit]:
            try:
                item = run_projection(service, s, actor, row, compact=compact)
                if grouped and not task_id:
                    tail = row
                    if tail_id := row.checkpoint_json.get("latest_batch"):
                        tail = s.get(Run, tail_id)
                        if (not tail or tail.parent_run_id != row.id or tail.rule_id != rid
                                or tail.project_id != pid or tail.owner_id != actor.id or tail.analysis_set_id != aid):
                            raise _missing()
                        item = run_projection(service, s, actor, tail, compact=True)
                    cp = tail.checkpoint_json
                    pending = s.get(KnowledgeOriginEvent, cp["continuation"]) if cp.get("continuation") else None
                    if (pending and not pending.processed and policy and current_continuation(s, policy, analysis, pending)
                            and item["state"] not in ("failed", "cancelled")):
                        item["state"] = "queued"
                    elif pending and item["state"] in ("completed", "waiting_input"):
                        item["state"] = "cancelled"
                    item["task"] = {
                        "id": row.id, "started": row.created_at,
                        "trigger": s.get(KnowledgeOriginEvent, row.event_id).kind,
                        "count": cp.get("batch", 1),
                        "totals": task_totals(cp, pending, live=item["state"] in ("queued", "running")),
                        "attention": bool(cp.get("attention") or cp.get("prototype_attention")),
                    }
                recent.append(item)
            except DomainError as error:
                if error.code != "VKS_TARGET_UNAVAILABLE":
                    raise
        ready = background_ready(service, s, actor, pid)
        return {
            "enabled": bool(policy and policy.enabled),
            "version": policy.row_version if policy else 0,
            "selection_version": analysis.selection_version,
            "model_ready": ready,
            "recent": recent,
            "next_before": rows[limit - 1].id if len(rows) > limit else None,
        }


def window(s, run):
    """Resume beyond previously inspected questions, including unanswered ones."""
    previous = s.scalar(
        select(Run)
        .where(
            Run.rule_id == run.rule_id,
            Run.analysis_set_id == run.analysis_set_id,
            Run.owner_id == run.owner_id,
            Run.project_id == run.project_id,
            Run.id != run.id,
            Run.created_at < run.created_at,
        )
        .order_by(Run.created_at.desc())
        .limit(1)
    )
    if not previous:
        return 0
    interrupted = previous.checkpoint_json.get("state") == "conflict" and any(
        step.get("code") in {"VKS_EVIDENCE_STALE", "VKS_VERSION_CONFLICT", "VKS_CHANGESET_STALE"}
        for step in previous.checkpoint_json.get("steps", [])
    )
    if previous.rule_version == run.rule_version and (interrupted or not previous.checkpoint_json.get("state")):
        # Failed jobs may have computed the next page before finishing this one.
        return previous.checkpoint_json.get("batch_start", max(0, previous.checkpoint_json.get("next_offset", 0) - 8))
    # Toggling the watch changes its version, even when the draft is unchanged.
    # Reuse only a finished batch on the same selection, never its write authority.
    if previous.rule_version != run.rule_version:
        if previous.checkpoint_json.get("state") not in {"waiting_input", "completed"}:
            return 0
        before = s.get(Job, previous.job_id)
        current = s.get(Job, run.job_id)
        version = before and before.input_json.get("expected_selection_version")
        if version is None or not current or version != current.input_json.get("expected_selection_version"):
            return 0
    return previous.checkpoint_json.get("next_offset", 0)


def insert_evidence(markdown, section, assessment, target, escape, endpoint, ref_id):
    """Only quote the exact changed endpoint in its unique referring chapter."""
    import re

    if not section or markdown.count(section) != 1 or re.search(r"(?m)^\s*(```|~~~)", section):
        return markdown
    matching = [
        quote["quote"].strip()
        for quote, ref in zip(assessment["quotes"], assessment["evidence_refs"], strict=True)
        if all(
            ref.get(k) == endpoint.get(k)
            for k in ("document_revision_id", "section_revision_id", "content_sha256", "composite_content_fingerprint")
        )
        and quote["quote"].strip() in target
        and 8 <= len(quote["quote"].strip()) <= 400
    ]
    if not matching:
        return markdown
    line = "> **引用更新** · " + escape(" ".join(matching[0].split()))
    token = sha(canonical([ref_id, endpoint["document_id"]]))[:24]
    marker = "<!-- vks:source-note:" + token + ":"
    block = line + "\n" + marker + sha(line.encode()) + " -->"
    if marker in markdown:
        old = re.search(r"(?m)^(> [^\n]+)\n" + re.escape(marker) + r"([0-9a-f]{64}) -->$", section)
        if not old or sha(old[1].encode()) != old[2] or markdown.count(marker) != 1:
            return markdown
        updated = section[: old.start()] + block + section[old.end() :]
    elif matching[0] in section or line in section:
        return markdown
    else:
        body = section.rstrip()
        updated = body + "\n\n" + block + section[len(body) :]
    return markdown.replace(section, updated, 1)


SNAPSHOT_INTERVAL = 32


def next_window(run, inputs, checkpoint, version):
    """Yield between batches, backing off only on actual contention or failure."""
    cursor = sha(canonical([
        version, checkpoint.get("next_offset"), checkpoint.get("after_document"),
        checkpoint.get("prototype_checked_version"), checkpoint.get("reference_cursor"),
        checkpoint.get("prototype_first") or bool(checkpoint.get("reference_cursor")),
        checkpoint.get("prototype_tried", inputs.get("prototype_tried")) or [],
        checkpoint.get("totals", {}).get("enrichment_checked", 0),
    ]))
    wrote = checkpoint.get("release_id") or checkpoint.get("new_revision_ids") or any(
        step["state"] == "completed" and step["action"] in {
            "save_explanation", "refresh_binding", "refresh_citation", "inspect_prototype", "supplement_binding"
        } for step in checkpoint.get("steps", [])
    )
    stalled = inputs.get("stalled", 0) + 1 if not wrote and inputs.get("cursor") == cursor else 0
    if checkpoint.get("preview_busy"):
        stalled = 0
    if stalled >= 2 and not checkpoint.get("retry_attempt"):
        checkpoint["attention"] = True
        checkpoint["steps"] = [*checkpoint.get("steps", []), {
            "action": "maintenance", "state": "waiting_input", "code": "NO_PROGRESS",
        }]
        if not checkpoint.pop("reference_cursor", None):
            return None
        # Park a stuck reference page, never an unrelated sweep. A fresh
        # continuation with no reference cursor cannot replay that page.
        checkpoint["prototype_first"] = True
        stalled = 0
    delay = checkpoint.get("retry_delay") or 15 * checkpoint.get("retry_attempt", 0) or 1
    budget = {"task_calls": inputs.get("task_calls", 0) + checkpoint.get("model_calls", 0),
              "cursor": cursor, "stalled": stalled}
    # Keep periodic recovery points independent of throughput. Old events
    # may carry a window counter, which no longer limits the next dispatch.
    calls = inputs.get("since_snapshot", inputs.get("window_calls", 0)) + checkpoint.get("model_calls", 0)
    if calls >= SNAPSHOT_INTERVAL or checkpoint.get("retry_delay"):
        checkpoint["snapshot_due"] = True
        calls = 0
    budget["since_snapshot"] = calls
    lanes = inputs.get("lanes", 3)
    if checkpoint.get("retry_attempt"):
        lanes = 1
    elif checkpoint.get("preview_busy") or checkpoint.get("foreground"):
        lanes = max(1, lanes // 2)
    elif checkpoint.get("model_calls") and wrote:
        lanes = min(4, lanes + 1)
    budget["lanes"] = lanes
    return delay, budget


def _resume_sweep(inputs, checkpoint):
    if not checkpoint.get("prototype_first"):
        return
    if "batch_start" not in checkpoint:
        # The prototype batch yielded before discovery. An empty document
        # cursor is the start of the document pass, not a request for graphs.
        if "after_document" in inputs:
            checkpoint.setdefault("after_document", inputs["after_document"])
        if pending := checkpoint.get("pending_graph"):
            checkpoint["graph_remainder"] = pending
        if resume := checkpoint.get("resume_graph"):
            checkpoint.update(resume)
    elif ("after_document" not in checkpoint and not checkpoint.get("next_offset")
          and not checkpoint.get("graph_remainder") and not checkpoint.get("pending_review")
          and ("after_document" in inputs or any(
              step["action"] in {"document_question", "review_statement"} for step in checkpoint.get("steps", [])
          ))):
        # The last document can itself supply new prototype evidence. Run
        # that pass without replaying either the consumed page or graph zero.
        checkpoint["prototype_only"] = True


def continue_when_idle(s, run, checkpoint):
    """Advance a finite sweep after a quiet interval, never from our own edits."""
    from .service import future

    policy = s.get(Policy, run.rule_id)
    source = s.get(KnowledgeOriginEvent, run.event_id)
    checkpoint["task_calls"] = source.inputs_json.get("task_calls", 0) + checkpoint.get("model_calls", 0)
    inputs = source.inputs_json
    once = source.kind == "manual" or inputs.get("once", False)
    _resume_sweep(inputs, checkpoint)
    # Alternate bounded batches. A prototype batch borrows the reference
    # cursor without consuming it, even when it only sealed a pending save.
    prototype_turn = inputs.get("reference_cursor") and not inputs.get("references_first")
    if prototype_turn:
        checkpoint["reference_cursor"] = inputs["reference_cursor"]
    if (
        (not policy.enabled and not once)
        or (
            not checkpoint.get("next_offset")
            and not checkpoint.get("reference_cursor")
            and not checkpoint.get("graph_remainder")
            and not checkpoint.get("pending_review")
            and "after_document" not in checkpoint
            and not checkpoint.get("prototype_first")
            and "prototype_tried" not in checkpoint
        )
        or checkpoint.get("continuation")
    ):
        return
    # Reference matching can wait for credentials while deterministic
    # prototype repairs are still making progress.
    if (any(step.get("code") == "VKS_MODEL_NOT_CONFIGURED" for step in checkpoint.get("steps", []))
            and not (checkpoint.get("prototype_first") and checkpoint.get("pending_snapshot"))):
        return
    # Citation and evidence batches have no new model attempt. Keep prior
    # failures across them so they cannot reset the bounded retry pass.
    tried = checkpoint.get("prototype_tried", inputs.get("prototype_tried", inputs.get("prototype_history", [])))
    failures = checkpoint.get("prototype_failures", inputs.get("prototype_failures", {}))
    attempts = checkpoint.get("renewal_attempts", inputs.get("renewal_attempts", {}))
    signatures = checkpoint.get("prototype_inputs", inputs.get("prototype_inputs", {}))
    analysis = s.get(Analysis, run.analysis_set_id)
    if checkpoint.get("covered_version", analysis.selection_version) != analysis.selection_version:
        return
    window_plan = next_window(run, source.inputs_json, checkpoint, analysis.selection_version)
    if not window_plan:
        return
    delay, budget = window_plan
    references = {}
    if cursor := checkpoint.get("reference_cursor"):
        references = {"reference_cursor": cursor, "prototype_first": True}
        # Keep a bounded model retry on the same lane. Switching stages
        # would reset the retry count and could resubmit indefinitely.
        if (prototype_turn and not checkpoint.get("retry_attempt") and not checkpoint.get("preview_busy")
                or checkpoint.get("prototype_checked_version") == analysis.selection_version):
            references["references_first"] = True
    # prototype_tried is also a phase marker for older events. Keep the
    # history separately while paging graphs and documents.
    active_prototypes = references or checkpoint.get("prototype_first") or "prototype_tried" in checkpoint
    history_key = "prototype_tried" if active_prototypes else "prototype_history"
    event_id = uid()
    checkpoint["continuation"] = event_id
    s.add(
        KnowledgeOriginEvent(
            id=event_id,
            actor_id=run.owner_id,
            analysis_set_id=run.analysis_set_id,
            project_id=run.project_id,
            kind="ai_continue",
            processed=False,
            created_at=future(delay),
            input_sha256=sha(canonical([run.id, checkpoint.get("next_offset", 0)])),
            inputs_json={
                "selection_version": analysis.selection_version,
                **budget,
                "previous_run": run.id,
                **({"enrichment": inputs["enrichment"]} if inputs.get("enrichment") else {}),
                **references,
                **({"prototype_only": True} if checkpoint.get("prototype_only") or inputs.get("prototype_only") else {}),
                "once": bool(once and not policy.enabled),
                "retry_attempt": checkpoint.get("retry_attempt", 0),
                "refresh_sources": checkpoint.get("refresh_sources", inputs.get("refresh_sources", False)
                                                  or source.kind in {"source_imported", "documents_changed"}),
                "policy_version": policy.row_version,
                **({"prototype_first": True} if checkpoint.get("prototype_first") else {}),
                **({"renewal_attempts": {k: v for k, v in attempts.items() if k in tried}} if attempts and tried else {}),
                **({"prototype_failures": {key: code for key, code in failures.items() if key in tried}}
                   if failures and tried else {}),
                **({"prototype_inputs": {k: v for k, v in signatures.items() if k in tried}} if signatures and tried else {}),
                **({history_key: tried} if tried else {}),
                **({"after_document": checkpoint["after_document"]} if "after_document" in checkpoint else {}),
            },
        )
    )


def current_continuation(s, policy, analysis, event):
    latest = s.scalar(select(Run.id).where(Run.rule_id == policy.id).order_by(Run.created_at.desc(), Run.id.desc()).limit(1))
    return (
        event.inputs_json.get("policy_version") == policy.row_version
        and event.inputs_json.get("previous_run") == latest
        and event.inputs_json.get("selection_version") == analysis.selection_version
    )
