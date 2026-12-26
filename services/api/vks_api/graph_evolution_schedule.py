"""Dispatch one graph analysis stream per enabled project."""

import logging
import os
from collections import defaultdict
from types import SimpleNamespace

from sqlalchemy import exists, or_, select

from .graph_evolution_models import (
    GraphEvolutionChapter,
    GraphEvolutionEvent,
    GraphEvolutionEventDelivery,
    GraphEvolutionRun,
    GraphEvolutionSchedule,
)
from .graph_evolution_scan_contracts import GraphRunInput, GraphScheduleView
from .models import Job, now, uid
from .service import DomainError, canonical, future, sha

logger = logging.getLogger(__name__)
CONSUMER = "graph_evolution"
CHECK_SECONDS = 30
CHAPTERS_PER_SCAN_JOB = 200
ANALYSIS_SCOPES = frozenset({"knowledge:read", "knowledge:edit", "source:read", "trace:read"})
ACTIVE_JOBS = {"queued", "running", "retry_wait", "cancelling", "paused"}


def paused():
    return any(os.getenv(name, "1") == "0" for name in ("VKS_GRAPH_EVOLUTION_RUNS", "VKS_GRAPH_EVOLUTION_SCHEDULE"))


def record_event(s, pid, kind, *, enabled=False):
    if not enabled:
        policy = s.get(GraphEvolutionSchedule, pid)
        if not policy or policy.mode == "off":
            return
    s.add(GraphEvolutionEvent(id=uid(), project_id=pid, kind=kind))


def _active_policy(s, run):
    automatic = run.scope.get("automatic")
    policy = s.get(GraphEvolutionSchedule, run.project_id, populate_existing=True)
    if policy and policy.mode != "off" and policy.actor_id == run.actor_id and policy.generation == automatic["generation"]:
        return policy
    return None


def require_active_schedule(s, run):
    if paused() or not _active_policy(s, run):
        raise DomainError("VKS_CANCELLED", "项目的自动扫描已暂停或配置已更新", 409)


def review_allowed(s, run):
    if not run.scope.get("automatic"):
        return True
    policy = _active_policy(s, run)
    return bool(policy and policy.mode == "review")


def require_review(s, run):
    if not review_allowed(s, run):
        raise DomainError("VKS_STATE_CONFLICT", "这批自动发现目前仅供核对，启用审阅后才可转成图谱变更", 409)


def _view(service, s, actor, pid, policy):
    can_manage = actor.human and service._can(s, actor, pid, "project:manage")
    mode = policy.mode if policy else "off"
    status = policy.status if policy and can_manage else "off" if mode == "off" else "pending"
    return GraphScheduleView(
        mode=mode, engine=policy.engine if policy else "rules", status=status,
        can_manage=can_manage, scheduling_paused=paused(),
    )


def read_schedule(runs, actor, pid, aid):
    with runs.graphs.reading.db() as s:
        runs.evolution._analysis(s, actor, pid, aid)
        return _view(runs.service, s, actor, pid, s.get(GraphEvolutionSchedule, pid))


def configure(runs, actor, pid, aid, form, key):
    from .graph_evolution_extraction import model_config
    from .versioning.storage import write_fence

    service = runs.service
    with runs.evolution.authoring.generator._write_session(pid) as s:
        runs.evolution._analysis(s, actor, pid, aid)
        service.require(s, actor, pid, "project:manage")
        if not actor.human:
            raise DomainError("VKS_FORBIDDEN", "配置自动扫描需要项目管理员会话", 403)
        write_fence(s)

        def update():
            policy = s.get(GraphEvolutionSchedule, pid, with_for_update=True)
            auth = sorted(scope for scope in ANALYSIS_SCOPES if service._can(s, actor, pid, scope))
            if form.mode != "off" and form.engine == "model":
                model_config(s, pid)
            if policy is None:
                policy = GraphEvolutionSchedule(project_id=pid, generation=0, mode="off", engine=form.engine,
                                                actor_id=actor.id, scope_ceiling=auth)
                s.add(policy)
            same = (policy.mode, policy.engine, policy.actor_id, policy.scope_ceiling) == (
                form.mode, form.engine, actor.id, auth,
            )
            if same and policy.generation:
                return {"generation": policy.generation}
            reset = (policy.mode == "off" or form.mode == "off" or policy.engine != form.engine
                     or policy.actor_id != actor.id or policy.scope_ceiling != auth)
            if reset:
                policy.generation += 1
                policy.last_input_sha256 = None
                policy.last_run_id = None
            policy.actor_id = actor.id
            policy.scope_ceiling = auth
            policy.mode, policy.engine = form.mode, form.engine
            policy.status = "off" if form.mode == "off" else "pending"
            policy.next_check_at = now()
            if form.mode != "off":
                record_event(s, pid, "configuration", enabled=True)
            service.audit(s, actor, pid, "graph.schedule.configure", pid,
                          metadata={"mode": form.mode, "engine": form.engine})
            return {"generation": policy.generation}

        service.idem(s, actor, pid, "graph.schedule.configure", key, {
            "analysis_set_id": str(aid), **form.model_dump(mode="json"),
        }, update)
        return _view(service, s, actor, pid, s.get(GraphEvolutionSchedule, pid))


def _undelivered():
    return ~exists(select(GraphEvolutionEventDelivery.event_id).where(
        GraphEvolutionEventDelivery.event_id == GraphEvolutionEvent.id, GraphEvolutionEventDelivery.consumer == CONSUMER,
    ))


def _authorize(runs, s, policy):
    from .graph_evolution_runs import JOB_KIND
    from .jobs import current_actor

    auth = {"version": 1, "actor_id": policy.actor_id, "project_id": policy.project_id,
            "kind": JOB_KIND, "scopes": policy.scope_ceiling}
    job = SimpleNamespace(kind=JOB_KIND, input_json={"_authorization": auth})
    actor = current_actor(runs.service, policy.actor_id, policy.project_id, s, job=job)
    runs.service.require(s, actor, policy.project_id, "knowledge:edit")
    return actor


def _snapshot(runs, s, pid, actor, analysis):
    from .versioning.commits import locked_head
    from .versioning.export import selected_entities
    from .versioning.models import ProjectCommit
    from .versioning.service import capture_workspace
    from .versioning.state_tree import StateTree

    service = runs.service
    head = locked_head(s, pid)
    choices = runs.evolution._source_scope(s, actor, pid, analysis.id, None)
    tree = StateTree(service.objects, s)
    commit = s.get(ProjectCommit, head.head_commit_id) if head else None
    records = selected_entities(service, tree, pid, commit.root_hash) if commit else {}
    # Current membership is reconciled even when a legacy writer did not
    # emit an event or publish a workspace state root.
    if not commit or commit.analysis_set_id != analysis.id or choices != {key: row[0] for key, row in records.items()}:
        receipt = capture_workspace(service, s, actor.id, pid, kind="graph.scan.checkpoint")
        commit = s.get(ProjectCommit, receipt["commit_id"])
    return commit, choices, tree


def _references(tree, pid, root, visible):
    for key, record in tree.records(pid, root, "references"):
        reference = record["payload"]["reference"]
        endpoints = (reference["source"], reference["target"])
        if all(endpoint["document_revision_id"] in visible and (
            not endpoint["section_revision_id"] or endpoint["section_revision_id"] in visible
        ) for endpoint in endpoints):
            yield key, sha(canonical(reference))


def _embed_dependencies(tree, pid, root, sources, visible):
    chapters = defaultdict(dict)
    for document, entity, _ in sources:
        chapters[document.id][entity.stable_key] = entity.id
    affected = defaultdict(list)
    for document, key in tree.find_many(pid, root, "embeds", chapters).items():
        if not key:
            continue
        for edge in tree.record(key):
            target = edge.get("target") or {}
            if target.get("document_revision_id") not in visible or (
                target.get("section_revision_id") and target["section_revision_id"] not in visible
            ):
                continue
            source = edge["reference"].get("source_section_key")
            for source_key, section_id in chapters[document].items():
                if source is None or source_key == source:
                    affected[section_id].append(sha(canonical(edge)))
    return {section_id: sha(canonical(sorted(edges))) for section_id, edges in affected.items()}


def _deliver(s, events, outcome, run_id=None):
    for event_id in events:
        s.add(GraphEvolutionEventDelivery(consumer=CONSUMER, event_id=event_id, run_id=run_id, outcome=outcome))


# Keep the stored digest format for existing schedules. A differing ref can
# represent the same scan input only when both selections are verifiable.
_REVIEW_FIELDS = frozenset({
    "gap_judgments", "review_history", "gap_statuses", "gap_reviews",
    "gap_proof_sets", "auto_resolved_gaps", "gap_invalidations",
})


def _only_reviews_changed(s, pid, latest, tree, graphs, digest_for, previous_digest, service=None):
    from .graph_evolution_runs import _scope_commit
    from .versioning.models import ProjectCommit

    if not latest or latest.project_id != pid or not latest.scope.get("automatic") or not graphs:
        return False
    commit_id = _scope_commit(latest)
    prior = s.get(ProjectCommit, commit_id) if commit_id else None
    if not prior or prior.project_id != pid:
        return False
    before = sorted(tree.items(pid, prior.root_hash, "graphs"))
    # Recreate the exact old digest using today's policy, ACL, manifest,
    # dependencies and references. No graph comparison may mask their changes.
    if digest_for(before) != previous_digest or len(before) != len(graphs):
        return False

    def business(ref):
        from .graph_review_identity import review_selection

        record = tree.record(ref)
        if service is not None:
            record = review_selection(service, s, pid, record)
        return {k: v for k, v in record.items() if k not in _REVIEW_FIELDS}

    return all(a == b and (left == right or business(left) == business(right))
               for (a, left), (b, right) in zip(before, graphs, strict=True))


def _dispatch_project(runs, pid):
    from .graph_evolution_extraction import RULES_VERSION, model_config
    from .graph_evolution_runs import chapter_digest, work_rows
    from .versioning.commits import working_analysis
    from .versioning.storage import write_fence

    with runs.evolution.authoring.generator._write_session(pid) as s:
        write_fence(s)
        policy = s.get(GraphEvolutionSchedule, pid, with_for_update=True)
        if not policy or policy.mode == "off" or paused():
            return
        events = list(s.scalars(select(GraphEvolutionEvent.id).where(
            GraphEvolutionEvent.project_id == pid, _undelivered(),
        ).order_by(GraphEvolutionEvent.created_at, GraphEvolutionEvent.id).limit(200)))
        if not events and policy.next_check_at > now():
            return
        latest = s.get(GraphEvolutionRun, policy.last_run_id) if policy.last_run_id else None
        job = s.get(Job, latest.job_id) if latest else None
        if job and job.state in ACTIVE_JOBS:
            policy.next_check_at = future(CHECK_SECONDS)
            return
        policy.next_check_at = future(CHECK_SECONDS)
        try:
            actor = _authorize(runs, s, policy)
        except DomainError as error:
            if error.status not in (401, 403, 404):
                raise
            policy.status = "access_changed"
            _deliver(s, events, "access_changed")
            return
        analysis = working_analysis(s, pid)
        if not analysis:
            policy.status = "needs_attention"
            return
        try:
            config = model_config(s, pid) if policy.engine == "model" else None
        except DomainError as error:
            if error.code != "VKS_MODEL_NOT_CONFIGURED":
                raise
            policy.status = "needs_attention"
            _deliver(s, events, "needs_attention")
            return
        commit, choices, tree = _snapshot(runs, s, pid, actor, analysis)
        sources = list(runs.evolution._sources(s, actor, pid, choices))
        visible = {value for doc, _, chapter in sources for value in (doc.id, chapter.id)}
        dependencies = _embed_dependencies(tree, pid, commit.root_hash, sources, visible)
        manifest = sorted((doc.id, entity.id, chapter.id, chapter_digest(chapter, dependencies.get(entity.id)))
                          for doc, entity, chapter in sources)
        references = sorted(_references(tree, pid, commit.root_hash, visible))
        graphs = sorted(tree.items(pid, commit.root_hash, "graphs")) if {"source:read", "trace:read"} <= actor.scopes else []

        def digest_for(selection):
            return sha(canonical([analysis.id, policy.engine, sorted(actor.scopes), config or RULES_VERSION,
                                  selection, references, manifest]))

        digest = digest_for(graphs)
        if digest == policy.last_input_sha256 or _only_reviews_changed(
            s, pid, latest, tree, graphs, digest_for, policy.last_input_sha256, runs.service,
        ):
            if job and job.state == "succeeded" and s.scalar(
                work_rows(s, latest.id).where(GraphEvolutionChapter.state.in_(("queued", "model_inflight"))).limit(1)
            ):
                job = runs.new_job(s, actor, pid, latest.id, analysis.id)
                latest.job_id = job.id
                policy.status = "queued"
            else:
                policy.status = "needs_attention" if job and job.state in ("failed", "cancelled") else "caught_up"
            _deliver(s, events, "unchanged", latest.id if latest else None)
            return
        form = GraphRunInput(analysis_set_id=analysis.id, engine=policy.engine, chapters_per_job=CHAPTERS_PER_SCAN_JOB)
        run = runs.enqueue(s, actor, pid, form, sources, automatic={
            "generation": policy.generation, "commit_id": commit.id, "dependencies": dependencies,
        })
        policy.last_input_sha256 = digest
        policy.last_run_id = run.id
        policy.status = "queued"
        _deliver(s, events, "queued", run.id)


def dispatch_graph_events(service, *, limit=4):
    if paused():
        return
    from .business_graphs import BusinessGraphService
    from .graph_evolution import GraphEvolution
    from .graph_evolution_runs import GraphScanService

    runs = GraphScanService(GraphEvolution(BusinessGraphService(service)))
    with runs.graphs.reading.db() as s:
        pending = exists(select(GraphEvolutionEvent.id).where(
            GraphEvolutionEvent.project_id == GraphEvolutionSchedule.project_id, _undelivered(),
        ))
        active = exists(select(Job.id).join(GraphEvolutionRun, GraphEvolutionRun.job_id == Job.id).where(
            GraphEvolutionRun.id == GraphEvolutionSchedule.last_run_id, Job.state.in_(ACTIVE_JOBS),
        ))
        projects = list(s.scalars(select(GraphEvolutionSchedule.project_id).where(
            GraphEvolutionSchedule.mode != "off",
            or_(GraphEvolutionSchedule.next_check_at <= now(), pending & ~active),
        ).order_by(GraphEvolutionSchedule.next_check_at, GraphEvolutionSchedule.project_id).limit(limit)))
    for pid in projects:
        try:
            _dispatch_project(runs, pid)
        except DomainError as error:
            logger.warning("Graph scan scheduling failed for project %s (%s)", pid, error.code)
