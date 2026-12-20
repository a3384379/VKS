"""A draft-owned maintenance subscription backed by the existing fenced job queue."""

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


def control(service, actor, pid, aid, form=None, key=None, *, before=None, compact=False):
    with (service.db() if form else ReadingService(service).db()) as s:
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
            if policy is None:
                policy = Policy(id=rid, project_id=pid, owner_id=actor.id, trigger=AUTO, enabled=False)
            enabled = form.operation == "enable" or (form.operation == "check" and policy.enabled)
            if not policy.definition_json or policy.enabled != enabled:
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
            if form.operation != "pause" and not active(s, policy, analysis.selection_version):
                event = KnowledgeOriginEvent(
                    id=uid(),
                    project_id=pid,
                    analysis_set_id=aid,
                    actor_id=actor.id,
                    kind="manual",
                    processed=True,
                    input_sha256=sha(canonical([aid, key, actor.id])),
                    inputs_json={"selection_version": analysis.selection_version},
                )
                s.add(event)
                s.flush()
                _enqueue(service, s, actor, policy, analysis, event, manual=True)
            return {"id": rid}

        if form:
            service.idem(s, actor, pid, "knowledge.autopilot", key, form.model_dump(mode="json"), change)
        recent = []
        statement = select(Run).where(
            Run.rule_id == rid, Run.project_id == pid, Run.owner_id == actor.id, Run.analysis_set_id == aid,
        )
        if before:
            cursor = s.scalar(statement.with_only_columns(Run.created_at).where(Run.id == before))
            if not cursor:
                raise _missing()
            statement = statement.where(
                tuple_(Run.created_at, Run.id) < (cursor, before)
            )
        limit = 8 if compact else 30
        rows = list(s.scalars(statement.order_by(Run.created_at.desc(), Run.id.desc()).limit(limit + 1)))
        for row in rows[:limit]:
            try:
                recent.append(run_projection(service, s, actor, row, compact=compact))
            except DomainError as error:
                if error.code != "VKS_TARGET_UNAVAILABLE":
                    raise
        try:
            gap_model_config(service, actor, pid, session=s)
            ready = True
        except DomainError as error:
            if error.code != "VKS_MODEL_NOT_CONFIGURED":
                raise
            ready = False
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
    if previous.rule_version == run.rule_version and not previous.checkpoint_json.get("state"):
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


def continue_when_idle(s, run, checkpoint):
    """Advance a finite sweep after a quiet interval, never from our own edits."""
    from .service import future

    policy = s.get(Policy, run.rule_id)
    if (
        not policy.enabled
        or (
            not checkpoint.get("next_offset")
            and "after_document" not in checkpoint
            and not checkpoint.get("prototype_first")
            and "prototype_tried" not in checkpoint
        )
        or checkpoint.get("continuation")
    ):
        return
    if any(step.get("code") == "VKS_MODEL_NOT_CONFIGURED" for step in checkpoint.get("steps", [])):
        return
    event_id = uid()
    checkpoint["continuation"] = event_id
    analysis = s.get(Analysis, run.analysis_set_id)
    s.add(
        KnowledgeOriginEvent(
            id=event_id,
            actor_id=run.owner_id,
            analysis_set_id=run.analysis_set_id,
            project_id=run.project_id,
            kind="ai_continue",
            processed=False,
            created_at=future(300),
            input_sha256=sha(canonical([run.id, checkpoint.get("next_offset", 0)])),
            inputs_json={
                "selection_version": analysis.selection_version,
                "previous_run": run.id,
                "refresh_sources": checkpoint.get("refresh_sources", False),
                "policy_version": policy.row_version,
                **({"prototype_first": True} if checkpoint.get("prototype_first") else {}),
                **({"prototype_tried": checkpoint["prototype_tried"]} if checkpoint.get("prototype_tried") else {}),
                **({"after_document": checkpoint["after_document"]} if "after_document" in checkpoint else {}),
            },
        )
    )


def current_continuation(s, policy, analysis, event):
    latest = s.scalar(select(Run.id).where(Run.rule_id == policy.id).order_by(Run.created_at.desc()).limit(1))
    return (
        event.inputs_json.get("policy_version") == policy.row_version
        and event.inputs_json.get("previous_run") == latest
        and event.inputs_json.get("selection_version") == analysis.selection_version
    )
