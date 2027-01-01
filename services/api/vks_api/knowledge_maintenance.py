"""Maintain built-in knowledge rules, dispatch input events, and project run receipts."""

from __future__ import annotations

import time
from datetime import datetime
from itertools import islice
from types import SimpleNamespace

from sqlalchemy import select

from .assessment_inheritance import scoped_assessments
from .business_graph_overview import gap_overview
from .business_graphs import BusinessGraphService
from .graph_read_facts import read_facts
from .knowledge_maintenance_contracts import MaintenanceRuleFields
from .knowledge_maintenance_models import KnowledgeMaintenanceRule, KnowledgeMaintenanceRun
from .models import Analysis, Job, KnowledgeOriginEvent, Revision, now, uid
from .reading import ReadingService
from .service import DomainError, canonical, sha

JOB_KIND = "knowledge_maintenance_run"
TRIGGER_EVENT = {
    "referenced_content_changed": {"documents_changed", "source_imported"},
    "source_imported": {"source_imported"},
    "assessment_current": {"assessment_current"},
    "manual": {"manual"},
    "ai_watch": {"watch_catchup", "ai_continue", "documents_changed", "source_imported", "assessment_current"},
}


def _missing():
    return DomainError("VKS_TARGET_UNAVAILABLE", "找不到可访问的维护规则或执行记录", 404)


def _rule_row(s, actor, pid, rule_id, *, lock=False):
    rule = s.get(KnowledgeMaintenanceRule, rule_id, with_for_update=lock)
    if not rule or rule.project_id != pid or rule.owner_id != actor.id or rule.trigger == "ai_watch":
        raise _missing()
    return rule


def _rule_output(rule):
    return dict(rule.definition_json, rule_id=rule.id, row_version=rule.row_version, updated_at=rule.updated_at)


def list_rules(service, actor, pid, *, offset=0, limit=100):
    with ReadingService(service).db() as s:
        service.require(s, actor, pid, "knowledge:edit")
        return [
            _rule_output(rule)
            for rule in s.scalars(
                select(KnowledgeMaintenanceRule)
                .where(
                    KnowledgeMaintenanceRule.project_id == pid,
                    KnowledgeMaintenanceRule.owner_id == actor.id,
                    KnowledgeMaintenanceRule.trigger != "ai_watch",
                )
                .order_by(KnowledgeMaintenanceRule.updated_at.desc(), KnowledgeMaintenanceRule.id)
                .offset(offset).limit(limit)
            )
        ]


def save_rule(service, actor, pid, form, key):
    from .knowledge_views import _view

    values = form.model_dump(mode="json", exclude_none=True)
    definition = form.model_dump(mode="json", exclude={"rule_id", "row_version"})
    with service.db() as s:
        service.require(s, actor, pid, "knowledge:edit")

        def write():
            if form.scope.view_id:
                view = _view(s, actor, pid, str(form.scope.view_id))
                service._version(view.row_version, form.scope.view_row_version)
                if view.definition_json["scope"]["mode"] != "dynamic":
                    raise DomainError("VKS_INVALID_INPUT", "维护规则需要跟随工作草稿的视图")
            if "save_snapshot" in form.actions:
                service.require(s, actor, pid, "knowledge:edit")
            ceiling = sorted(scope for scope in actor.scopes if service._can(s, actor, pid, scope))
            if form.rule_id:
                rule = _rule_row(s, actor, pid, str(form.rule_id), lock=True)
                service._version(rule.row_version, form.row_version)
            else:
                rule = KnowledgeMaintenanceRule(project_id=pid, owner_id=actor.id)
                s.add(rule)
            rule.enabled = form.enabled
            rule.trigger = form.trigger
            rule.definition_json = definition
            rule.scope_ceiling = ceiling
            rule.updated_at = now()
            s.flush()
            service.audit(s, actor, pid, "knowledge.maintenance_rule.save", rule.id)
            return _rule_output(rule)

        result = service.idem(s, actor, pid, "knowledge.maintenance_rule.save", key, values, write)
        _rule_row(s, actor, pid, result["rule_id"])
        return result


def disable_rule(service, actor, pid, rule_id, row_version, key):
    with service.db() as s:
        service.require(s, actor, pid, "knowledge:edit")

        def write():
            rule = _rule_row(s, actor, pid, rule_id, lock=True)
            service._version(rule.row_version, row_version)
            rule.enabled = False
            rule.definition_json = dict(rule.definition_json, enabled=False)
            rule.updated_at = now()
            s.flush()
            service.audit(s, actor, pid, "knowledge.maintenance_rule.disable", rule.id)
            return _rule_output(rule)

        result = service.idem(
            s,
            actor,
            pid,
            "knowledge.maintenance_rule.disable",
            key,
            {"rule_id": rule_id, "row_version": row_version},
            write,
        )
        _rule_row(s, actor, pid, rule_id)
        return result


def run_origin(run):
    return {
        "root_event_id": run.root_event_id,
        "rule_id": run.rule_id,
        "rule_version": run.rule_version,
        "input_fingerprint": run.input_sha256,
        "origin_run_id": run.id,
        "parent_run_id": run.parent_run_id,
    }


def _run_state(job, checkpoint):
    if job.state in {"queued", "retry_wait"}:
        return "queued"
    if job.state in {"running", "cancelling"}:
        return "running"
    if job.state == "cancelled":
        return "cancelled"
    if job.state == "failed":
        if getattr(job, "error_json", None) and job.error_json["code"] in {
            "VKS_CHANGESET_STALE",
            "VKS_VERSION_CONFLICT",
        }:
            return "conflict"
        return "failed"
    return checkpoint.get("state", "completed")


def run_projection(service, s, actor, run, *, compact=False):
    from .knowledge_graph_notes import note_changes
    from .prototype_retirement import project_cleanup

    job = s.get(Job, run.job_id)
    event = s.get(KnowledgeOriginEvent, run.event_id)
    checkpoint = run.checkpoint_json
    if job is None or event is None or not _event_access(service, s, actor, run.project_id, event):
        raise _missing()
    visible = [
        row for rid in checkpoint.get("new_revision_ids", [])
        if (row := s.get(Revision, rid)) and service._visible_revision(s, actor, run.project_id, row)
    ]
    ids = [row.id for row in visible]
    assessment_ids = []
    if not compact and checkpoint.get("assessment_ids"):
        from .knowledge_assessments import authorize_history_id

        for aid in checkpoint["assessment_ids"]:
            try:
                authorize_history_id(service, s, actor, run.project_id, aid)
            except DomainError:
                continue
            assessment_ids.append(aid)
    steps = [
        dict(step, assessment_id=None, pack_id=None)
        if step.get("assessment_id") and step["assessment_id"] not in assessment_ids
        else step
        for step in checkpoint.get("steps", [])
    ]
    point = s.get(Revision, checkpoint["prototype_point"]) if checkpoint.get("prototype_point") else None
    title = point.name if point and point.project_id == run.project_id and service._visible_revision(
        s, actor, run.project_id, point
    ) else None
    return {
        **project_cleanup(service, s, actor, run, compact),
        "prototype_title": title,
        "changed_title": visible[0].name if visible else None,
        "run_id": run.id,
        "job_id": job.id,
        "rule_id": run.rule_id,
        "rule_version": run.rule_version,
        "event_kind": event.kind,
        "state": _run_state(job, checkpoint),
        "origin": run_origin(run),
        "steps": steps,
        "assessment_ids": assessment_ids,
        "new_revision_ids": ids,
        "changes": [] if compact else note_changes(service, s, actor, run.project_id, checkpoint, ids, assessment_ids),
        "change_set_id": checkpoint.get("change_set_id"),
        "release_id": checkpoint.get("release_id"),
        "created_at": run.created_at,
    }


def _event_access(service, s, actor, pid, event):
    if event.kind == "assessment_current":
        from .knowledge_assessments import require_current_assessment

        try:
            require_current_assessment(service, s, actor, pid, event.inputs_json["assessment_id"], current=False)
        except DomainError as error:
            if error.code not in {"VKS_TARGET_UNAVAILABLE", "VKS_NOT_FOUND", "VKS_FORBIDDEN"}:
                raise
            return False
        return True
    revisions = event.inputs_json.get("revision_ids") or ()
    if not revisions and event.inputs_json.get("package_changes"):
        from .materials import readable

        return any(
            revision.project_id == pid and readable(service, s, actor, pid, revision)
            for _, before, after in event.inputs_json["package_changes"]
            if (revision := s.get(Revision, after or before)) is not None
        )
    return not revisions or any(service._visible_revision(s, actor, pid, s.get(Revision, rid)) for rid in revisions)


def event_matches_subject(config, event):
    if event.kind != "assessment_current":
        return True
    subject = config.scope.model_dump(
        mode="json", include={"graph_release_id", "graph_key", "gap_key"}, exclude_none=True,
    )
    return all(event.inputs_json.get(key) == value for key, value in subject.items())


def _enqueue(service, s, actor, rule, analysis, event, *, manual=False):
    config = MaintenanceRuleFields.model_validate(rule.definition_json)
    previous = None
    if rule.trigger == "ai_watch":
        from .knowledge_autopilot import active, current_continuation, identity

        if rule.id != identity(analysis.project_id, analysis.id, rule.owner_id) or event.inputs_json.get("origin"):
            return None
        if event.kind == "watch_catchup" and (
            event.inputs_json["watch"] != rule.id
            or event.inputs_json["selection_version"] != analysis.selection_version
            or event.inputs_json.get("policy_version", rule.row_version) != rule.row_version
        ):
            return None
        if event.kind == "watch_catchup" and (
            blocked := (event.inputs_json.get("model_restored") or event.inputs_json.get("reference_recovery")
                        or event.inputs_json.get("enrichment_catchup"))
        ):
            latest = s.scalar(select(KnowledgeMaintenanceRun.id).where(
                KnowledgeMaintenanceRun.rule_id == rule.id, KnowledgeMaintenanceRun.rule_version == rule.row_version
            ).order_by(KnowledgeMaintenanceRun.created_at.desc(), KnowledgeMaintenanceRun.id.desc()).limit(1))
            if latest != blocked:
                return None
        if event.kind == "ai_continue":
            if not current_continuation(s, rule, analysis, event):
                return None
            previous = s.get(KnowledgeMaintenanceRun, event.inputs_json["previous_run"])
            if (not previous or previous.checkpoint_json.get("continuation") != event.id
                    or previous.rule_version != rule.row_version or previous.owner_id != actor.id):
                return None
        once = previous and event.inputs_json.get("once")
        if not manual:
            if not rule.enabled and not once:
                return None
            if event.kind != "assessment_current" and active(s, rule, analysis.selection_version):
                return None
    elif not manual and (not rule.enabled or event.kind not in TRIGGER_EVENT[rule.trigger]):
        return None
    if not event_matches_subject(config, event):
        return None
    if analysis.state == "frozen" or not _event_access(service, s, actor, rule.project_id, event):
        return None
    origin = event.inputs_json.get("origin") or {}
    if origin.get("rule_id") == rule.id:
        return None
    parent_id = origin.get("origin_run_id")
    parent = s.get(KnowledgeMaintenanceRun, parent_id) if parent_id else None
    round_number = parent.round + 1 if parent else 1
    if round_number > config.limits.max_rounds:
        return None
    # Event IDs are transport identity. Equivalent material snapshots and the
    # same assessment input converge on the same run across deliveries.
    fingerprint = sha(
        canonical(
            [
                analysis.id,
                event.kind,
                event.input_sha256,
                config.scope.model_dump(mode="json"),
            ]
        )
    )
    existing = s.scalar(
        select(KnowledgeMaintenanceRun).where(
            KnowledgeMaintenanceRun.rule_id == rule.id,
            KnowledgeMaintenanceRun.rule_version == rule.row_version,
            KnowledgeMaintenanceRun.input_sha256 == fingerprint,
        )
    )
    if existing:
        return existing
    run_id = uid()
    job = service._new_job(
        s,
        actor,
        rule.project_id,
        JOB_KIND,
        {
            "run_id": run_id,
            "analysis_set_id": analysis.id,
            "expected_selection_version": analysis.selection_version,
        },
    )
    run = KnowledgeMaintenanceRun(
        id=run_id,
        project_id=rule.project_id,
        owner_id=actor.id,
        analysis_set_id=analysis.id,
        rule_id=rule.id,
        rule_version=rule.row_version,
        root_event_id=parent.root_event_id if parent else event.id,
        event_id=event.id,
        parent_run_id=(previous.parent_run_id or previous.id) if previous else (parent.id if parent else None),
        job_id=job.id,
        input_sha256=fingerprint,
        round=round_number,
        checkpoint_json={
            "batch": previous.checkpoint_json.get("batch", 1) + 1,
            "related_sections": previous.checkpoint_json.get("related_sections", []),
            **({"pending_graph": {**previous.checkpoint_json["graph_remainder"],
                                  "next_offset": previous.checkpoint_json.get("next_offset", 0),
                                  "pending_review": previous.checkpoint_json.get("pending_review", False)}}
               if previous.checkpoint_json.get("graph_remainder") else {}),
            **({"reference_choices": previous.checkpoint_json["reference_choices"]}
               if previous.checkpoint_json.get("reference_choices") else {}),
            "totals": previous.checkpoint_json.get("totals", {}),
            "attention": previous.checkpoint_json.get("attention", False),
            "prototype_attention": previous.checkpoint_json.get("prototype_attention", False),
            "waiting_for_model": previous.checkpoint_json.get("waiting_for_model", False),
            "pending_snapshot": previous.checkpoint_json.get("pending_snapshot", False),
            "prototype_checked_version": previous.checkpoint_json.get("prototype_checked_version"),
        } if previous else {},
    )
    if previous:
        prior_state = previous.checkpoint_json
        if event.inputs_json.get("prototype_first") and (
            prior_state.get("next_offset") or prior_state.get("pending_review")
        ):
            # Keep the incoming page separate from the executor's outgoing
            # cursor. Reaching discovery replaces it, even at the last page.
            run.checkpoint_json["resume_graph"] = {
                "next_offset": prior_state.get("next_offset", 0),
                "pending_review": prior_state.get("pending_review", False),
            }
        if retry := previous.checkpoint_json.get("reference_retry"):
            # Keep a proven unsent reference separate from intervening prototype work.
            if event.inputs_json.get("references_first"):
                run.checkpoint_json.update(retry)
            else:
                run.checkpoint_json["reference_retry"] = retry
        prior = s.get(Job, previous.job_id)
        if prior and prior.updated_at:
            interval = datetime.fromisoformat(now()) - datetime.fromisoformat(prior.updated_at)
            totals = dict(run.checkpoint_json["totals"])
            totals["dispatch_ms"] = totals.get("dispatch_ms", 0) + max(0, round(interval.total_seconds() * 1000))
            run.checkpoint_json["totals"] = totals
        # Keep the task head directly addressable without scanning its activity history.
        head = s.get(KnowledgeMaintenanceRun, run.parent_run_id, with_for_update=True)
        head.checkpoint_json = {**head.checkpoint_json, "latest_batch": run.id}
    s.add(run)
    s.flush()
    return run


def request_run(service, actor, pid, form, key):
    values = form.model_dump(mode="json", exclude_none=True)
    aid = values["analysis_set_id"]
    with service.db() as s:
        service.require(s, actor, pid, "knowledge:edit")

        def start():
            rule = _rule_row(s, actor, pid, values["rule_id"], lock=True)
            service._version(rule.row_version, form.expected_rule_version)
            analysis = s.get(Analysis, aid)
            if not analysis or analysis.project_id != pid or analysis.state == "frozen":
                raise _missing()
            service._version(analysis.selection_version, form.expected_selection_version)
            manual = values.get("event_id") is None
            if manual:
                event = KnowledgeOriginEvent(
                    id=uid(),
                    project_id=pid,
                    analysis_set_id=aid,
                    actor_id=actor.id,
                    kind="manual",
                    processed=True,
                    input_sha256=sha(canonical([aid, analysis.selection_version])),
                    inputs_json={"selection_version": analysis.selection_version},
                )
                s.add(event)
                s.flush()
            else:
                event = s.get(KnowledgeOriginEvent, values["event_id"])
                if (
                    not event
                    or event.project_id != pid
                    or event.analysis_set_id != aid
                    or not _event_access(service, s, actor, pid, event)
                ):
                    raise _missing()
            run = _enqueue(service, s, actor, rule, analysis, event, manual=manual)
            if run is None:
                raise DomainError("VKS_STATE_CONFLICT", "规则未启用、事件不匹配，或已达到因果范围限制", 409)
            return {"run_id": run.id}

        saved = service.idem(s, actor, pid, "knowledge.maintenance_run.start", key, values, start)
        run = s.get(KnowledgeMaintenanceRun, saved["run_id"])
        if not run or run.owner_id != actor.id or run.project_id != pid:
            raise _missing()
        return run_projection(service, s, actor, run)


def _resume_model(service, s, rule, latest, prior, version):
    from .jobs import current_actor
    from .knowledge_autopilot import background_ready

    try:
        actor = current_actor(service, rule.owner_id, rule.project_id, s, job=prior)
        service.require(s, actor, rule.project_id, "knowledge:edit")
        if not background_ready(service, s, actor, rule.project_id):
            return
    except DomainError:
        return
    digest = sha(canonical(["model_restored", rule.id, rule.row_version, latest.id, version]))
    if s.scalar(select(KnowledgeOriginEvent.id).where(KnowledgeOriginEvent.input_sha256 == digest).limit(1)):
        return
    scoped = s.get(KnowledgeOriginEvent, latest.event_id).inputs_json.get("enrichment")
    s.add(KnowledgeOriginEvent(
        id=uid(), actor_id=rule.owner_id, project_id=rule.project_id, analysis_set_id=latest.analysis_set_id,
        kind="watch_catchup", processed=False, input_sha256=digest,
        inputs_json={"watch": rule.id, "selection_version": version, "model_restored": latest.id,
                     **({"enrichment": scoped, "prototype_only": True} if scoped else {}),
                     "policy_version": rule.row_version, "refresh_sources": latest.checkpoint_json.get("refresh_sources", False)},
    ))


def reconcile_watches(service, s):
    """Catch up an enabled watch after an activation without a delivered event."""
    from .knowledge_autopilot import identity
    from .reassociation_batches import pending_migration

    rules = s.scalars(select(KnowledgeMaintenanceRule).where(
        KnowledgeMaintenanceRule.enabled.is_(True), KnowledgeMaintenanceRule.trigger == "ai_watch"
    ).with_for_update(skip_locked=True))
    for rule in rules:
        latest = s.scalar(select(KnowledgeMaintenanceRun).where(
            KnowledgeMaintenanceRun.rule_id == rule.id, KnowledgeMaintenanceRun.rule_version == rule.row_version
        ).order_by(KnowledgeMaintenanceRun.created_at.desc(), KnowledgeMaintenanceRun.id.desc()).limit(1))
        if not latest:
            continue
        aid = latest.analysis_set_id
        analysis = s.get(Analysis, aid)
        if (not analysis or analysis.project_id != rule.project_id or analysis.state == "frozen"
                or rule.id != identity(rule.project_id, aid, rule.owner_id)):
            continue
        prior = s.get(Job, latest.job_id)
        if not prior or prior.state in ("running", "queued", "retry_wait", "cancelling"):
            continue
        seen = latest.checkpoint_json.get("covered_version", prior.input_json["expected_selection_version"])
        version = analysis.selection_version
        if (version == seen and prior.state == "succeeded" and latest.checkpoint_json.get("waiting_for_model")
                and not latest.checkpoint_json.get("continuation")):
            if not pending_migration(s, rule.project_id, aid):
                _resume_model(service, s, rule, latest, prior, version)
            continue
        checkpoint = latest.checkpoint_json
        # Older workers stopped on the combined dependency limit after
        # recording choices but before preparing a single change set.
        recover = (
            checkpoint.get("state") == "waiting_input" and checkpoint.get("reference_choices")
            and not checkpoint.get("change_set_id")
            and (checkpoint.get("steps") or [{}])[-1].get("code") == "VKS_LIMIT_EXCEEDED"
        )
        if (version == seen and prior.state == "succeeded"
                and (recover or "references_checked" not in checkpoint.get("totals", {}))
                and not latest.checkpoint_json.get("continuation")):
            # An existing enabled watch may have finished before reference
            # maintenance was available. Schedule once without requiring an edit.
            from .document_reference_suggestions import SUPPORTED
            from .models import DocumentReferenceIndex as Index

            reason = "reference_recovery" if recover else "reference_catchup"
            digest = sha(canonical([reason, rule.id, rule.row_version, version]))
            if (not pending_migration(s, rule.project_id, aid)
                    and not s.scalar(select(KnowledgeOriginEvent.id).where(
                        KnowledgeOriginEvent.input_sha256 == digest).limit(1))
                    and s.scalar(select(Index.reference_id).where(
                        Index.analysis_set_id == aid, Index.excluded.is_(False),
                        Index.resolution_status.in_(SUPPORTED)).limit(1))):
                s.add(KnowledgeOriginEvent(
                    id=uid(), actor_id=rule.owner_id, project_id=rule.project_id, analysis_set_id=aid,
                    kind="watch_catchup", processed=False, input_sha256=digest,
                    inputs_json={"watch": rule.id, "selection_version": version, "policy_version": rule.row_version,
                                 **({"reference_recovery": latest.id} if recover else {})},
                ))
                continue
        if (version == seen and prior.state == "succeeded" and not checkpoint.get("continuation")
                and not checkpoint.get("enrichment_version") and not recover):
            from .knowledge_enrichment import catch_up

            catch_up(service, s, rule, latest, prior, version)
        if version <= seen or pending_migration(s, rule.project_id, aid):
            continue
        # Never turn a permission-filtered event or a self-write into a fresh trigger.
        recorded = s.scalar(select(KnowledgeOriginEvent.id).where(
            KnowledgeOriginEvent.analysis_set_id == aid,
            KnowledgeOriginEvent.kind.in_(("source_imported", "documents_changed", "watch_catchup")),
            KnowledgeOriginEvent.inputs_json["selection_version"].as_integer() == version,
            (KnowledgeOriginEvent.kind != "watch_catchup")
            | (KnowledgeOriginEvent.inputs_json["watch"].as_string() == rule.id),
        ).limit(1))
        if not recorded:
            s.add(KnowledgeOriginEvent(
                id=uid(), actor_id=rule.owner_id, project_id=rule.project_id, analysis_set_id=aid,
                kind="watch_catchup", processed=False,
                input_sha256=sha(canonical([rule.id, rule.row_version, version])),
                inputs_json={"watch": rule.id, "selection_version": version, "refresh_sources": True},
            ))


def dispatch_events(service, *, limit=8):
    from .jobs import current_actor

    with service.db() as s:
        if time.monotonic() >= getattr(service, "_next_watch_check", 0):
            reconcile_watches(service, s)
            # Materialize created_at before the due-event query takes its time cutoff.
            s.flush()
            service._next_watch_check = time.monotonic() + 60
        # A backlog on a migrating project must not block unrelated subscriptions.
        migrating = select(Job.id).where(
            Job.kind == "material_migrate",
            Job.project_id == KnowledgeOriginEvent.project_id,
            Job.input_json["analysis_set_id"].as_string() == KnowledgeOriginEvent.analysis_set_id,
            Job.state.in_(("queued", "running", "retry_wait", "cancelling")),
        ).exists()
        events = list(
            s.scalars(
                select(KnowledgeOriginEvent)
                .where(KnowledgeOriginEvent.processed.is_(False), KnowledgeOriginEvent.created_at <= now(), ~migrating)
                .order_by(KnowledgeOriginEvent.created_at, KnowledgeOriginEvent.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        for event in events:
            if event.kind == "ai_continue" and event.inputs_json.get("previous_run"):
                prior = s.get(KnowledgeMaintenanceRun, event.inputs_json["previous_run"])
                if prior and s.get(Job, prior.job_id).state in ("running", "queued", "retry_wait"):
                    # Job completion commits separately from the continuation event.
                    continue
            analysis = s.get(Analysis, event.analysis_set_id)
            if analysis and analysis.project_id == event.project_id and analysis.state != "frozen":
                matches = {trigger for trigger, kinds in TRIGGER_EVENT.items() if event.kind in kinds}
                if event.inputs_json.get("package_changes") and not event.inputs_json["revision_ids"]:
                    matches &= {"ai_watch"}
                rules = list(
                    s.scalars(
                        select(KnowledgeMaintenanceRule)
                        .where(
                            KnowledgeMaintenanceRule.project_id == event.project_id,
                            KnowledgeMaintenanceRule.enabled | (event.kind == "ai_continue" and bool(event.inputs_json.get("once"))),
                            KnowledgeMaintenanceRule.trigger.in_(matches),
                            KnowledgeMaintenanceRule.updated_at <= event.created_at,
                        )
                        .order_by(KnowledgeMaintenanceRule.created_at, KnowledgeMaintenanceRule.id)
                        .with_for_update()
                    )
                )
                from .knowledge_autopilot import identity

                watching = {r.owner_id for r in rules if r.id == identity(event.project_id, analysis.id, r.owner_id)}
                deliveries = {}
                for rule in rules:
                    if rule.owner_id in watching and rule.trigger != "ai_watch":
                        continue
                    authorization = {
                        "version": 1,
                        "actor_id": rule.owner_id,
                        "project_id": rule.project_id,
                        "kind": JOB_KIND,
                        "scopes": rule.scope_ceiling,
                    }
                    try:
                        actor = current_actor(
                            service,
                            rule.owner_id,
                            rule.project_id,
                            s,
                            job=SimpleNamespace(kind=JOB_KIND, input_json={"_authorization": authorization}),
                        )
                        service.require(s, actor, rule.project_id, "knowledge:edit")
                    except DomainError as error:
                        deliveries[rule.id] = {"reason": error.code}
                        continue
                    run = _enqueue(service, s, actor, rule, analysis, event)
                    deliveries[rule.id] = {"version": analysis.selection_version, **(
                        {"run_id": run.id} if run else {"reason": "filtered_or_superseded"}
                    )}
                if deliveries:
                    event.inputs_json = dict(event.inputs_json, deliveries=deliveries)
            event.processed = True


def prefetch_runs(service, s, actor, pid, rows, *, compact=False):
    from .knowledge_assessments import prefetch_receipts

    if s.info.get("vks_read_only") and rows:
        for model, ids in (
            (Job, {row.job_id for row in rows}),
            (KnowledgeOriginEvent, {row.event_id for row in rows}),
        ):
            s.scalars(select(model).where(model.id.in_(ids))).all()
        ReadingService(service).revision_rows(s, (
            rid for row in rows for rid in [*row.checkpoint_json.get("new_revision_ids", []),
                                            row.checkpoint_json.get("prototype_point")] if rid
        ), metadata_only=True)
    if compact:
        return rows
    prefetch_receipts(service, s, actor, pid, (
        aid for row in rows for aid in row.checkpoint_json.get("assessment_ids", [])
    ))
    return rows


def list_runs(service, actor, pid, *, before=None, limit=20):
    with ReadingService(service).db() as s, read_facts(s, pid):
        service.require(s, actor, pid, "knowledge:edit")
        statement = select(KnowledgeMaintenanceRun).where(
            KnowledgeMaintenanceRun.project_id == pid,
            KnowledgeMaintenanceRun.owner_id == actor.id,
        )
        if before:
            row = s.get(KnowledgeMaintenanceRun, before)
            if not row or row.project_id != pid or row.owner_id != actor.id:
                raise _missing()
            statement = statement.where(
                (KnowledgeMaintenanceRun.created_at < row.created_at)
                | ((KnowledgeMaintenanceRun.created_at == row.created_at) & (KnowledgeMaintenanceRun.id < row.id))
            )
        items = []
        rows = s.scalars(
            statement.order_by(
                KnowledgeMaintenanceRun.created_at.desc(),
                KnowledgeMaintenanceRun.id.desc(),
            )
        ).yield_per(30)
        for row in (item for page in rows.partitions(30) for item in prefetch_runs(service, s, actor, pid, page)):
            try:
                item = run_projection(service, s, actor, row)
            except DomainError as error:
                if error.code != "VKS_TARGET_UNAVAILABLE":
                    raise
                continue
            items.append(item)
            if len(items) > limit:
                break
        return {
            "items": items[:limit],
            "next_before": items[limit - 1]["run_id"] if len(items) > limit else None,
        }


def list_issues(service, s, actor, pid, analysis_set_id, *, release_id=None, graph_key=None, gap_key=None, offset=0, limit=30, details=True):
    try:
        with read_facts(s, pid):
            overview = gap_overview(
                BusinessGraphService(service),
                actor,
                pid,
                release_id,
                analysis_set_id,
                include_supplement_status=True,
                session=s,
                graph_keys={graph_key} if graph_key else None,
                include_assessments=details, include_checklist=details,
                issue_limit=None if gap_key else offset + limit,
            )
    except DomainError as error:
        # A valid draft may exist before its first graph release.
        if analysis_set_id and not graph_key and error.code == "VKS_NOT_FOUND":
            return []
        raise
    visible = (
        (str(source), module.graph_key, gap)
        for module in overview.modules
        if (source := module.source_release_id or module.release_id) and (not graph_key or module.graph_key == graph_key)
        for gap in module.gaps
        if not gap_key or gap.key == gap_key
    )
    return list(islice(visible, offset, offset + limit))


def issues(service, actor, pid, form, *, offset=0, limit=30):
    from .knowledge_workbench_scope import resolve_scope

    with ReadingService(service).db() as s, read_facts(s, pid):
        _, _, scope = resolve_scope(service, s, actor, pid, form)
        listed = list_issues(
            service, s, actor, pid, scope.get("analysis_set_id"), release_id=scope.get("release_id"),
            offset=offset, limit=limit, details=False,
        )
        assessments = scoped_assessments(
            service, s, actor, pid, ((rid, key, gap.key) for rid, key, gap in listed),
            aid=scope.get("analysis_set_id"), release_id=scope.get("release_id"),
        )
        return [
            {
                "graph_release_id": release,
                "graph_key": key,
                "gap_key": gap.key,
                "question": gap.question,
                "missing_evidence": gap.missing_evidence,
                "assessment": assessments.get((release, key, gap.key)),
            }
            for release, key, gap in listed
        ]
