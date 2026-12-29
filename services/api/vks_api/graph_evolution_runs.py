"""Run permission-scoped graph analysis against pinned document selections."""

import os
from collections import Counter
from dataclasses import dataclass
from functools import partial
from time import monotonic
from typing import Annotated, NamedTuple
from uuid import UUID

from fastapi import Depends, Header, Request
from sqlalchemy import and_, insert, or_, select

from . import ai_gateway
from .association_inference import usage
from .business_graphs import BusinessGraphService
from .chatgpt_plan import current_selection, studio_plan
from .graph_evolution import GraphEvolution, missing
from .graph_evolution_basis import freeze_graph_basis
from .graph_evolution_extraction import (
    AUTOMATIC_RULES_VERSION,
    MODEL_VERSION,
    RULES_VERSION,
    eligible,
    extract_response,
    fact_identity,
    model_body,
    model_config,
    rule_claims,
    rule_level,
)
from .graph_evolution_models import (
    GraphEvolutionChapter,
    GraphEvolutionExtraction,
    GraphEvolutionFactRevision,
    GraphEvolutionModelFlight,
    GraphEvolutionRun,
    GraphEvolutionSchedule,
)
from .graph_evolution_scan_contracts import (
    GraphRunCoverage,
    GraphRunInput,
    GraphRunScopePreview,
    GraphRunSourceDocument,
    GraphRunView,
    GraphScheduleInput,
    GraphScheduleView,
    ScanStopReason,
)
from .graph_evolution_window import (
    park_window_job,
    recover_model_claim,
    recover_model_flights,
    window_config,
    window_id,
    window_step,
)
from .graph_scan_metrics import scan_stage
from .jobs import current_actor
from .models import Job, Project, Revision, now, uid
from .prototype_contracts import PrototypeEnvelope
from .reading import chunks
from .service import Actor, DomainError, canonical, sha

JOB_KIND = "graph_evolution_scan"
TERMINAL_JOB = {"succeeded", "failed", "cancelled"}


def require_run_enabled():
    if os.getenv("VKS_GRAPH_EVOLUTION_RUNS", "1") == "0":
        raise DomainError("VKS_STATE_CONFLICT", "关联图谱资料分析已暂停", 409)


def chapter_digest(section, dependency=None):
    embedded = {key: value for key, value in section.metadata_json.items() if key.startswith(("embed", "dependency"))}
    parts = [section.semantic_content_sha256, embedded]
    if dependency:
        parts.append(dependency)
    return sha(canonical(parts))


def extraction_key(scope, digest, engine, heading):
    extractor = MODEL_VERSION if engine == "model" else RULES_VERSION
    context = None if engine == "model" else rule_level(heading)
    return sha(canonical([scope, digest, extractor, context]))


class ManifestSource(NamedTuple):
    document: Revision
    chapter: Revision
    release_id: UUID | None
    commit_id: UUID | None = None

    @property
    def scope_id(self):
        return self.release_id or self.commit_id


def work_rows(s, run_id):
    return select(GraphEvolutionChapter).where(GraphEvolutionChapter.run_id == run_id)


def _scope_commit(row):
    return row.scope.get("source_commit_id") or (row.scope.get("automatic") or row.scope.get("window") or {}).get("commit_id")


def cited_document_entities(evolution, s, actor, pid, graph, origin):
    revisions = {str(ref.document_revision_id) for ref in graph.evidence}
    return {entity.id for entity, _ in evolution._rows(s, actor, pid, origin.choices, revisions)}


def _planned_sources(runs, s, actor, pid, form, choices):
    sources = runs.evolution._sources(s, actor, pid, choices)
    selected = {str(item) for item in form.document_revision_ids}
    if form.mode == "module":
        graph, origin, _ = runs.evolution._base(s, actor, pid, form.analysis_set_id, form.graph_keys[0])
        documents = cited_document_entities(runs.evolution, s, actor, pid, graph, origin)
        related = {choices.get(entity_id) for entity_id in documents}
        return [(doc, entity, section) for doc, entity, section in sources if doc.id in related | selected]
    return [(doc, entity, section) for doc, entity, section in sources if not selected or doc.id in selected]


def _source_fingerprint(form, sources):
    chapters = sorted((doc.id, entity.id, section.id) for doc, entity, section in sources)
    return sha(canonical([form.model_dump(mode="json"), chapters]))


def scan_stop_reason(status, coverage, *, window=False) -> ScanStopReason | None:
    if status == "cancelled":
        return "cancelled"
    if status == "failed":
        return "job_failed"
    if status in {"ready", "partial"} and not coverage.total:
        return "no_readable_chapters"
    if status != "partial":
        return None
    if coverage.outcome_unknown:
        return "model_outcome_unknown"
    if coverage.queued:
        return "window_required" if window else "batch_remaining"
    if coverage.limited:
        return "chapters_limited"
    return "chapters_failed" if coverage.failed else None


class GraphScanService:
    def __init__(self, evolution):
        self.evolution = evolution
        self.graphs = evolution.graphs
        self.service = evolution.service

    def row(self, s, actor, pid, run_id, *, owned=False):
        from .graph_evolution_schedule import review_allowed

        self.service.require(s, actor, pid, "knowledge:edit")
        row = s.get(GraphEvolutionRun, str(run_id))
        if row is None or row.project_id != pid or (row.actor_id != actor.id and (
            owned or not row.scope.get("automatic") or not review_allowed(s, row)
        )):
            raise missing()
        self.evolution._analysis(s, actor, pid, row.scope["form"]["analysis_set_id"])
        return row

    def preview(self, actor, pid, form):
        with self.graphs.reading.db() as s:
            choices = self.evolution._source_scope(s, actor, pid, form.analysis_set_id, form.target_release_id)
            sources = _planned_sources(self, s, actor, pid, form, choices)
            labels = {doc.id: doc.name for doc, _, _ in sources}
            counts = Counter(doc.id for doc, _, _ in sources)
            return GraphRunScopePreview(
                target_release_id=form.target_release_id, fingerprint=_source_fingerprint(form, sources),
                chapters=len(sources), documents=[
                    GraphRunSourceDocument(document_revision_id=rid, document_label=labels[rid], chapters=counts[rid])
                    for rid in sorted(labels, key=lambda rid: (labels[rid].casefold(), rid))
                ],
            )

    def create(self, actor, pid, form, key, token=None, source_etag=None):
        require_run_enabled()
        selected = current_selection(actor, pid) if form.engine == "model" else None
        window = {"id": window_id(actor, token), "credential_id": actor.credential_id} if selected else None
        with self.evolution.authoring.generator._write_session(pid) as s:
            payload = form.model_dump(mode="json")
            if window:
                payload["window"] = window
            if source_etag:
                payload["source_etag"] = source_etag

            def create():
                source_commit_id = None
                if form.target_release_id is None:
                    from .graph_evolution_schedule import _snapshot

                    analysis = self.evolution._analysis(s, actor, pid, form.analysis_set_id)
                    commit, captured_choices, _ = _snapshot(self, s, pid, actor, analysis)
                    source_commit_id = commit.id
                    if window:
                        window["commit_id"] = commit.id
                else:
                    captured_choices = self.evolution._source_scope(s, actor, pid, form.analysis_set_id, form.target_release_id)
                sources = _planned_sources(self, s, actor, pid, form, captured_choices)
                if source_etag and source_etag != f'"{_source_fingerprint(form, sources)}"':
                    raise DomainError("VKS_VERSION_CONFLICT", "可分析资料已变化，请重新核对分析范围", 412)
                return {"id": self.enqueue(
                    s, actor, pid, form, sources, window=window, selection=selected, source_commit_id=source_commit_id,
                ).id}

            receipt = self.service.idem(s, actor, pid, JOB_KIND, key, payload, create)
            return self.view(s, actor, pid, self.row(s, actor, pid, receipt["id"]))

    def new_job(self, s, actor, pid, run_id, analysis_set_id, *, window=False):
        payload = {"run_id": run_id, "analysis_set_id": str(analysis_set_id), "pipeline_concurrency": 1}
        if window:
            payload["_graph_window"] = True
        job = self.service._new_job(s, actor, pid, JOB_KIND, payload, dispatch=not window)
        if window:
            job.stage = "WAITING_WINDOW"
        return job

    def enqueue(self, s, actor, pid, form, sources, *, automatic=None, window=None, selection=None, source_commit_id=None,
                job=None, evolve=False):
        payload = form.model_dump(mode="json")
        config = model_config(s, pid, selection) if form.engine == "model" else None
        auth = sorted(scope for scope in actor.scopes if self.service._can(s, actor, pid, scope))
        graph_actions_only = evolve and form.engine == "rules"
        rules_version = AUTOMATIC_RULES_VERSION if graph_actions_only else RULES_VERSION
        config_hash = sha(canonical(config)) if config else rules_version
        cache_scope = sha(canonical([pid, actor.id, auth, config_hash]))
        key_fields = [cache_scope, payload["graph_keys"], payload["document_revision_ids"]]
        if automatic:
            key_fields.extend(["automatic", payload["analysis_set_id"]])
        if evolve:
            key_fields.append("evolve")
        key_scope = sha(canonical(key_fields))
        previous = s.scalar(select(GraphEvolutionRun).where(
            GraphEvolutionRun.project_id == pid, GraphEvolutionRun.actor_id == actor.id,
            GraphEvolutionRun.scope["key_scope"].as_string() == key_scope,
        ).order_by(GraphEvolutionRun.created_at.desc(), GraphEvolutionRun.id.desc()).limit(1))
        prior = {entry.section_id: entry for entry in s.scalars(work_rows(s, previous.id))} if previous else {}
        dependencies = automatic["dependencies"] if automatic else {}
        manifest = [(doc.id, entity.id, chapter.id, chapter_digest(chapter, dependencies.get(entity.id)))
                    for doc, entity, chapter in sources]
        run_id = job.id if evolve else uid()
        source_commit_id = source_commit_id or (automatic or {}).get("commit_id")
        basis, keys = freeze_graph_basis(
            self.evolution, s, actor, pid, form.analysis_set_id, run_id, payload["graph_keys"],
        )
        if job is None:
            job = self.new_job(s, actor, pid, run_id, form.analysis_set_id, window=bool(window))
        scope = {"form": payload, "key_scope": key_scope, "cache_scope": cache_scope, "config_hash": config_hash,
                 "scopes": auth, "graph_keys": keys, "graph_basis": basis, "source_commit_id": source_commit_id,
                 "previous_release": previous.scope["form"]["target_release_id"] if previous else None,
                 "previous_commit": _scope_commit(previous) if previous else None}
        fingerprint = [payload, sorted(manifest), auth, config_hash, basis]
        if automatic:
            scope["automatic"] = automatic
        if window:
            scope["window"] = window
        if source_commit_id:
            fingerprint.append(source_commit_id)
        if evolve:
            scope["evolve"] = True
            scope["graph_actions_only"] = graph_actions_only
        row = GraphEvolutionRun(
            id=run_id, project_id=pid, actor_id=actor.id, job_id=job.id,
            scope_hash=sha(canonical(fingerprint)), scope=scope,
        )
        s.add(row)
        s.flush()
        cached = {}
        keys = {}
        if form.engine == "rules":
            keys = {entry[1]: extraction_key(cache_scope, entry[3], form.engine, chapter.name)
                    for entry, (_, _, chapter) in zip(manifest, sources, strict=True)}
            for batch in chunks(set(keys.values())):
                cached.update({item.extraction_key: item for item in s.scalars(select(GraphEvolutionExtraction).where(
                    GraphEvolutionExtraction.project_id == pid, GraphEvolutionExtraction.extraction_key.in_(batch),
                ))})

        work = []
        current_ids = set()
        for doc_id, entity_id, section_id, body in manifest:
            current_ids.add(entity_id)
            earlier = prior.get(entity_id)
            hit = cached.get(keys.get(entity_id))
            work.append({
                "run_id": row.id, "section_id": entity_id, "section_revision_id": section_id,
                "document_revision_id": doc_id, "body_sha256": body,
                "state": ("reused" if hit.complete else "limited") if hit else "queued",
                "fact_keys": hit.fact_keys if hit else [],
                "prior_fact_keys": earlier.fact_keys or earlier.prior_fact_keys if earlier else [],
            })
        if form.mode == "changes" and (scope.get("previous_commit") or scope["previous_release"]):
            for entity_id in prior.keys() - current_ids:
                entry = prior[entity_id]
                # A withdrawal is relative to the last observed version, not
                # automatically repeated as a new withdrawal on every run.
                if entry.state == "removed":
                    continue
                work.append({
                    "run_id": row.id, "section_id": entity_id, "section_revision_id": entry.section_revision_id,
                    "document_revision_id": entry.document_revision_id, "body_sha256": entry.body_sha256, "state": "removed",
                    "fact_keys": [], "prior_fact_keys": entry.fact_keys or entry.prior_fact_keys,
                })
        if evolve:
            row.scope = {**row.scope, "initial_processed": sum(
                item["state"] in ("reused", "limited") for item in work
            )}
        if work:
            s.execute(insert(GraphEvolutionChapter), work)
        elif window:
            park_window_job(s, job)
        return row

    def choices(self, s, actor, pid, row, *, revision_ids=None):
        form = GraphRunInput.model_validate(row.scope["form"])
        self.evolution._analysis(s, actor, pid, form.analysis_set_id)
        if "source_choices" in row.scope:
            return row.scope["source_choices"]
        if commit_id := _scope_commit(row):
            return self.commit_choices(s, pid, form.analysis_set_id, commit_id, revision_ids=revision_ids)
        if revision_ids is not None and form.target_release_id:
            # A named version has the same immutable trie as a commit. The
            # bounded _sources call resolves only the requested identities.
            return self.evolution._release(s, actor, pid, form.target_release_id, by_entity=True)[2]
        return self.evolution._source_scope(s, actor, pid, form.analysis_set_id, form.target_release_id)

    def commit_choices(self, s, pid, aid, commit_id, *, revision_ids=None):
        from .versioning.export import selected_entities
        from .versioning.service import VersionService
        from .versioning.state_tree import StateTree

        commit = VersionService(self.service)._commit(s, pid, commit_id)
        if commit.analysis_set_id != str(aid):
            raise missing()
        tree = StateTree(self.service.objects, s)
        if revision_ids is not None:
            # The worker resolves a bounded batch against an immutable commit.
            # Keep the exact document and chapter selections. Membership and
            # actor visibility still run against the complete chapter map.
            from .graph_read_facts import selections_for

            entities = {eid for batch in chunks(revision_ids) for eid in s.scalars(
                select(Revision.entity_id).where(Revision.project_id == pid, Revision.id.in_(batch))
            )}
            return selections_for(tree, pid, commit.root_hash, entities)
        return {key: row[0] for key, row in selected_entities(self.service, tree, pid, commit.root_hash).items()}

    def _visible_manifest(self, s, actor, pid, row, *, progress=None):
        form = GraphRunInput.model_validate(row.scope["form"])
        choices = self.choices(s, actor, pid, row)
        commit = _scope_commit(row)
        visible = {}
        # Progress only consumes IDs. The inspection reader checks ownership
        # and falls back to the policy reader for partial visibility.
        inspecting = progress is not None
        for doc, entity, section in self.evolution._sources(s, actor, pid, choices, inspection=inspecting):
            visible[entity.id, section.id] = ManifestSource(doc, section, form.target_release_id, UUID(commit) if commit else None)
        previous_commit = row.scope.get("previous_commit")
        previous = row.scope.get("previous_release")
        include_previous = not inspecting or any(entry.state == "removed" for entry in progress)
        if include_previous and (
            previous and previous != str(form.target_release_id) or previous_commit and previous_commit != commit
        ):
            try:
                if previous_commit:
                    earlier = self.commit_choices(s, pid, form.analysis_set_id, previous_commit)
                else:
                    _, _, earlier = self.evolution._release(s, actor, pid, previous)
            except DomainError as error:
                if error.status not in (403, 404, 409):
                    raise
            else:
                for doc, entity, section in self.evolution._sources(s, actor, pid, earlier, inspection=inspecting):
                    visible.setdefault((entity.id, section.id), ManifestSource(
                        doc, section, UUID(previous) if previous else None, UUID(previous_commit) if previous_commit else None,
                    ))
        if row.actor_id != actor.id:
            entries = work_rows(s, row.id).with_only_columns(
                GraphEvolutionChapter.section_id, GraphEvolutionChapter.section_revision_id, GraphEvolutionChapter.document_revision_id,
            )
            if not any((source := visible.get((section, revision))) and source.document.id == document
                       for section, revision, document in s.execute(entries)):
                raise missing()
        return visible

    def view(self, s, actor, pid, row):
        from .graph_evolution_schedule import review_allowed

        form = GraphRunInput.model_validate(row.scope["form"])
        # Progress needs no extracted statements or facts. Only a removal
        # may count a chapter visible solely in the previous source scope.
        chapter = GraphEvolutionChapter
        entries = s.execute(work_rows(s, row.id).with_only_columns(
            chapter.section_id, chapter.section_revision_id, chapter.document_revision_id, chapter.state,
        ).order_by(chapter.section_id)).all()
        visible = self._visible_manifest(s, actor, pid, row, progress=entries)
        automatic = row.scope.get("automatic")
        commit_id = _scope_commit(row)
        scope_id = UUID(commit_id) if commit_id else form.target_release_id
        counts = Counter()
        readable = []
        next_chapter = None
        shared = row.actor_id != actor.id
        for entry in entries:
            source = visible.get((entry.section_id, entry.section_revision_id))
            if source is None or str(source.document.id) != entry.document_revision_id:
                continue
            if entry.state != "removed" and source.scope_id != scope_id:
                continue
            state = "queued" if entry.state == "model_inflight" else entry.state
            counts[state] += 1
            readable.append((entry.section_id, entry.section_revision_id, entry.document_revision_id))
            if state == "queued" and next_chapter is None:
                next_chapter = entry.section_id
        if shared and not readable:
            raise missing()
        incomplete = any(counts[key] for key in ("queued", "failed", "limited", "outcome_unknown"))
        grants = [name for name in ("source:read", "trace:read") if self.service._can(s, actor, pid, name)]
        visibility = sha(canonical([readable, grants]))
        completed_at = None
        if shared:
            # The worker's overall progress includes chapters that the reviewer
            # may never see. Present only progress within the readable projection.
            status = "partial" if incomplete else "ready"
            job_id = None
        else:
            job = s.get(Job, row.job_id)
            job_id = job.id
            status = {
                "queued": "queued", "retry_wait": "queued", "paused": "partial",
                "running": "matching" if job.stage == "MATCHING" else "extracting",
                "cancelling": "cancelled", "cancelled": "cancelled", "failed": "failed",
                "succeeded": "partial" if incomplete else "ready",
            }[job.state]
            if status == "ready":
                completed_at = job.updated_at
        coverage = GraphRunCoverage(total=sum(counts.values()), **{
            name: counts[name] for name in GraphRunCoverage.model_fields if name != "total"
        })
        window = bool(row.scope.get("window"))
        return GraphRunView(
            **form.model_dump(), id=row.id, job_id=job_id, scope_fingerprint=visibility if shared else row.scope_hash,
            visibility_fingerprint=visibility, state=status, coverage=coverage, cursor=None if shared else next_chapter,
            created_at=row.created_at, completed_at=completed_at, automatic=bool(automatic), shared=shared,
            stop_reason=scan_stop_reason(status, coverage, window=window), review_allowed=review_allowed(s, row),
            execution_mode="window" if window else "background",
        )

    def read(self, actor, pid, run_id):
        with self.graphs.reading.db() as s:
            return self.view(s, actor, pid, self.row(s, actor, pid, run_id))

    def history(self, actor, pid, aid):
        with self.graphs.reading.db() as s:
            self.evolution._analysis(s, actor, pid, aid)
            owned = GraphEvolutionRun.actor_id == actor.id
            policy = s.get(GraphEvolutionSchedule, pid)
            accessible = owned
            if policy and policy.mode == "review" and policy.actor_id != actor.id:
                accessible = or_(owned, and_(
                    GraphEvolutionRun.actor_id == policy.actor_id,
                    GraphEvolutionRun.scope["automatic"]["generation"].as_integer() == policy.generation,
                ))
            selected = s.scalars(select(GraphEvolutionRun).where(
                GraphEvolutionRun.project_id == pid, accessible,
                GraphEvolutionRun.scope["form"]["analysis_set_id"].as_string() == str(aid),
            ).order_by(GraphEvolutionRun.created_at.desc(), GraphEvolutionRun.id.desc()))
            items = []
            for row in selected:
                try:
                    items.append(self.view(s, actor, pid, row))
                except DomainError as error:
                    if error.status not in (403, 404, 409):
                        raise
                if len(items) == 12:
                    break
            return items

    def cancel(self, actor, pid, identity):
        with self.graphs.reading.db() as s:
            row = self.row(s, actor, pid, identity, owned=True)
            job_id = row.job_id
        self.service.cancel_job(actor, job_id, pid=pid)
        return self.read(actor, pid, identity)

    def uses_window(self, actor, pid, identity):
        with self.graphs.reading.db() as s:
            return bool(self.row(s, actor, pid, identity, owned=True).scope.get("window"))

    def resume(self, actor, pid, identity, key):
        require_run_enabled()
        with self.evolution.authoring.generator._write_session(pid) as s:
            row = self.row(s, actor, pid, identity, owned=True)
            if row.scope.get("window"):
                raise DomainError("VKS_STATE_CONFLICT", "请在原 Studio 窗口继续分析", 409)
            if row.scope.get("automatic"):
                from .graph_evolution_schedule import require_active_schedule

                require_active_schedule(s, row)

            def restart():
                job = s.get(Job, row.job_id)
                if job.state not in TERMINAL_JOB:
                    return {"job_id": job.id}
                if not s.scalar(work_rows(s, row.id).where(GraphEvolutionChapter.state.in_(("queued", "model_inflight"))).limit(1)):
                    raise DomainError("VKS_STATE_CONFLICT", "没有可继续处理的章节", 409)
                new = self.new_job(s, actor, pid, row.id, row.scope["form"]["analysis_set_id"])
                row.job_id = new.id
                return {"job_id": new.id}

            self.service.idem(s, actor, pid, "graph.evolution.resume", key, {"id": row.id}, restart)
            return self.view(s, actor, pid, row)


@dataclass
class ScanWorker:
    scan: GraphScanService
    pid: str
    identity: str
    jid: str
    attempt: int
    window: bool = False

    @property
    def service(self):
        return self.scan.service

    def active(self, s, *, lock=True):
        statement = select(Job).where(Job.id == self.jid).execution_options(populate_existing=True)
        job = s.scalar(statement.with_for_update() if lock else statement)
        run = s.get(GraphEvolutionRun, self.identity, populate_existing=True)
        if (
            job is None or run is None or run.job_id != job.id or job.attempt != self.attempt
            or job.state != "running" or job.cancel_requested or job.lease_until and job.lease_until <= now()
        ):
            raise DomainError("VKS_CANCELLED", "关联图谱章节任务已取消或失效", 409)
        actor = current_actor(self.service, job.created_by, self.pid, s, job=job)
        self.service.require(s, actor, self.pid, "knowledge:edit")
        if bool(run.scope.get("window")) != self.window:
            raise DomainError("VKS_FORBIDDEN", "本次分析需要原 Studio 窗口", 403)
        if run.scope.get("automatic"):
            from .graph_evolution_schedule import require_active_schedule

            require_active_schedule(s, run)
        return run, job, actor

    @scan_stage("read")
    def _source(self, s, run, actor, entry):
        revisions = {entry.document_revision_id, entry.section_revision_id}
        choices = self.scan.choices(s, actor, self.pid, run, revision_ids=revisions)
        dependencies = (run.scope.get("automatic") or {}).get("dependencies", {})
        candidates = self.scan.evolution._sources(s, actor, self.pid, choices, revisions)
        for doc, entity, section in candidates:
            if (doc.id, entity.id, section.id, chapter_digest(section, dependencies.get(entity.id))) == (
                entry.document_revision_id, entry.section_id, entry.section_revision_id, entry.body_sha256,
            ):
                return doc, section
        return None

    def _cache_key(self, run, entry, heading):
        return extraction_key(
            run.scope.get("cache_scope", run.scope["key_scope"]), entry.body_sha256, run.scope["form"]["engine"], heading,
        )

    def _mark(self, section_id, state, error=None):
        with self.service.db() as s:
            self.active(s)
            row = s.get(GraphEvolutionChapter, (self.identity, section_id))
            row.state = state
            row.error_code = error

    def _model_config(self, s, actor, run):
        if self.window:
            return window_config(s, actor, self.pid, run.scope["window"])
        return model_config(s, self.pid)

    @scan_stage("validation")
    def _prepare(self, section_id):
        with self.service.db() as s:
            run, _, actor = self.active(s)
            entry = s.get(GraphEvolutionChapter, (run.id, section_id))
            source = self._source(s, run, actor, entry)
            if source is None:
                entry.state = "failed"
                entry.error_code = "VKS_EVIDENCE_UNAVAILABLE"
                return None
            document, chapter = source
            config = self._model_config(s, actor, run)
            unchanged = sha(canonical(config)) == run.scope["config_hash"]
            permitted = unchanged and eligible(s, document, chapter, config)
            if unchanged and not permitted and run.scope.get("evolve"):
                key = extraction_key(run.scope["cache_scope"], entry.body_sha256, "rules", chapter.name)
                cached = s.get(GraphEvolutionExtraction, (self.pid, key))
                if cached is None:
                    claims, complete = rule_claims(chapter.content, chapter.name)
                    self._save_claims(s, entry, key, claims, len(chapter.content), complete)
                else:
                    entry.fact_keys = cached.fact_keys
                    entry.state = "reused" if cached.complete else "limited"
                return None
            if not permitted:
                entry.state = "limited"
                entry.error_code = "VKS_MODEL_POLICY_CHANGED_OR_RESTRICTED"
                return None
            key = self._cache_key(run, entry, chapter.name)
            cached = s.get(GraphEvolutionExtraction, (self.pid, key))
            if cached is not None:
                entry.fact_keys = cached.fact_keys
                entry.state = "reused" if cached.complete else "limited"
                return None
            return actor, config, chapter.content, key

    @scan_stage("write")
    def _persist(self, section_id, key, claims, coverage, complete, *, usage_id, counts, config):
        with self.service.db() as s:
            run, job, actor = self.active(s)
            flight = s.get(GraphEvolutionModelFlight, (self.pid, key))
            if not flight or flight.usage_id != usage_id or not flight.sent:
                raise DomainError("VKS_CANCELLED", "章节的模型发送记录已失效", 409)
            chapter = s.get(GraphEvolutionChapter, (run.id, section_id))
            source = self._source(s, run, actor, chapter)
            if source is None:
                chapter.state = "failed"
                chapter.error_code = "VKS_EVIDENCE_UNAVAILABLE"
            else:
                current = self._model_config(s, actor, run)
                if sha(canonical(current)) != run.scope["config_hash"] or not eligible(s, *source, current):
                    chapter.state = "limited"
                    chapter.error_code = "VKS_MODEL_POLICY_CHANGED_OR_RESTRICTED"
                else:
                    self._save_claims(s, chapter, key, claims, coverage, complete)
            ai_gateway.AiService(self.service).settle(usage_id, config, *counts, "succeeded", session=s)
            s.delete(flight)
            job.stage = "MATCHING"
            job.updated_at = now()

    def _save_facts(self, s, facts):
        for batch in chunks(facts):
            existing = set(s.scalars(select(GraphEvolutionFactRevision.digest).where(
                GraphEvolutionFactRevision.project_id == self.pid,
                GraphEvolutionFactRevision.digest.in_(batch),
            )))
            s.add_all(GraphEvolutionFactRevision(
                project_id=self.pid, digest=digest, fact_id=fact_identity(facts[digest][0]), statement=facts[digest][1],
            ) for digest in batch if digest not in existing)

    def _save_claims(self, s, chapter, key, claims, coverage, complete, *, known=None, pending=None):
        cached = s.get(GraphEvolutionExtraction, (self.pid, key)) if known is None else known.get(key)
        if cached is None:
            by_digest = {}
            for claim in claims:
                payload = claim.model_dump(mode="json")
                by_digest[sha(canonical(payload))] = (claim, payload)
            if pending is None:
                self._save_facts(s, by_digest)
            else:
                pending.update(by_digest)
            cached = GraphEvolutionExtraction(
                project_id=self.pid, extraction_key=key, fact_keys=list(by_digest),
                coverage=coverage, complete=complete,
            )
            s.add(cached)
            if known is not None:
                known[key] = cached
        chapter.fact_keys = cached.fact_keys
        chapter.state = "analyzed" if cached.complete else "limited"
        chapter.error_code = None if cached.complete else "VKS_ANALYSIS_COVERAGE_LIMIT"

    @scan_stage("read")
    def _rule_sources(self, s, run, actor, ids):
        entries = list(s.scalars(work_rows(s, run.id).where(GraphEvolutionChapter.section_id.in_(ids))
                                 .order_by(GraphEvolutionChapter.section_id)))
        revisions = {rid for entry in entries for rid in (entry.document_revision_id, entry.section_revision_id)}
        choices = self.scan.choices(s, actor, self.pid, run, revision_ids=revisions)
        sources = {(doc.id, entity.id, chapter.id): chapter for doc, entity, chapter in
                   self.scan.evolution._sources(s, actor, self.pid, choices, revisions)}
        return entries, sources

    def _rule_batch(self, ids):
        require_run_enabled()
        with scan_stage("write"), self.service.db() as s:
            run, job, actor = self.active(s)
            s.info["vks_read_batch"] = True
            s.info["vks_completion_batch"] = True
            entries, sources = self._rule_sources(s, run, actor, ids)
            dependencies = (run.scope.get("automatic") or {}).get("dependencies", {})
            extract = partial(rule_claims, graph_actions_only=True) if run.scope.get("graph_actions_only") else rule_claims
            if run.scope.get("graph_actions_only") and run.scope["config_hash"] == "graph-actions-v1":
                extract = partial(extract, legacy_graph_actions=True)
            valid = []
            for entry in entries:
                chapter = sources.get((entry.document_revision_id, entry.section_id, entry.section_revision_id))
                with scan_stage("validation"):
                    verified = chapter is not None and chapter_digest(chapter, dependencies.get(entry.section_id)) == entry.body_sha256
                if not verified:
                    entry.state = "failed"
                    entry.error_code = "VKS_EVIDENCE_UNAVAILABLE"
                    continue
                valid.append((entry, chapter, self._cache_key(run, entry, chapter.name)))
            # Resolve only authorized, digest-checked chapters. Reuse the first
            # extraction for equal inputs in this transaction, including misses.
            with scan_stage("read"):
                known = {row.extraction_key: row for batch in chunks({key for _, _, key in valid})
                         for row in s.scalars(select(GraphEvolutionExtraction).where(
                             GraphEvolutionExtraction.project_id == self.pid,
                             GraphEvolutionExtraction.extraction_key.in_(batch),
                         ))}
            pending = {}
            for entry, chapter, key in valid:
                if cached := known.get(key):
                    entry.fact_keys = cached.fact_keys
                    entry.state = "reused" if cached.complete else "limited"
                    continue
                with scan_stage("validation"):
                    claims, complete = extract(chapter.content, chapter.name)
                self._save_claims(s, entry, key, claims, len(chapter.content), complete, known=known, pending=pending)
            self._save_facts(s, pending)
            job.stage = "MATCHING"
            job.updated_at = now()

    def _claim_model(self, s, key, section_id, usage_id):
        run, job, _ = self.active(s)
        if s.get(GraphEvolutionExtraction, (self.pid, key)) is not None:
            raise DomainError("VKS_EXTRACTION_SHARED", "另一任务已保存此章节事实", 409)
        elif flight := s.get(GraphEvolutionModelFlight, (self.pid, key)):
            old_job = s.get(Job, flight.job_id)
            if (old_job and old_job.attempt == flight.attempt and old_job.state in ("running", "cancelling")
                    and old_job.lease_until and old_job.lease_until > now()):
                raise DomainError("VKS_EXTRACTION_SHARED", "另一任务正在处理同一章节事实", 409)
            if flight.sent or flight.uncertain:
                raise DomainError("VKS_MODEL_OUTCOME_UNKNOWN", "同一输入的前次模型结果需要核对", 409)
            recover_model_claim(s, flight)
            s.delete(flight)
            s.flush()
        s.add(GraphEvolutionModelFlight(
            project_id=self.pid, extraction_key=key, run_id=run.id, section_id=section_id,
            job_id=job.id, attempt=self.attempt, usage_id=usage_id,
        ))
        row = s.get(GraphEvolutionChapter, (self.identity, section_id))
        row.usage_id = usage_id
        row.state = "model_inflight"

    def _finish_flight(self, key, usage_id, uncertain, *, not_sent_state=None):
        with self.service.db() as s:
            flight = s.get(GraphEvolutionModelFlight, (self.pid, key))
            if flight is None or flight.usage_id != usage_id:
                return
            if not_sent_state:
                chapter = s.get(GraphEvolutionChapter, (flight.run_id, flight.section_id))
                if chapter and chapter.usage_id == usage_id and chapter.state == "model_inflight":
                    chapter.state = not_sent_state
                    chapter.error_code = "VKS_MODEL_NOT_SENT"
            if uncertain:
                flight.uncertain = True
            else:
                s.delete(flight)

    def _model(self, section_id, actor, config, body, excerpt, bound, key, full_length):
        engine = ai_gateway.AiService(self.service)

        def reserve(s, usage_id):
            self._claim_model(s, key, section_id, usage_id)

        try:
            usage_id = engine.reserve(actor, self.pid, config, bound, purpose="association", on_reserved=reserve)
        except DomainError as error:
            if error.code == "VKS_EXTRACTION_SHARED":
                return
            if error.code == "VKS_MODEL_OUTCOME_UNKNOWN":
                self._mark(section_id, "outcome_unknown", error.code)
                return
            raise
        sent = False
        input_tokens = output_tokens = None

        def authorize(s):
            run, _, current = self.active(s)
            row = s.get(GraphEvolutionChapter, (run.id, section_id))
            document, chapter = self._source(s, run, current, row) or (None, None)
            if not chapter or not eligible(s, document, chapter, config) or (
                sha(canonical(self._model_config(s, current, run))) != run.scope["config_hash"]
            ):
                raise DomainError("VKS_EVIDENCE_UNAVAILABLE", "发送前资料或模型授权发生变化", 412)

        def dispatched():
            nonlocal sent
            with self.service.db() as s:
                authorize(s)
                s.get(GraphEvolutionModelFlight, (self.pid, key)).sent = True
            sent = True

        checked = 0.0

        def check_window():
            nonlocal checked
            stamp = monotonic()
            if stamp - checked >= 1:
                with self.service.db() as s:
                    authorize(s)
                checked = stamp

        try:
            call = {**config, "_request_timeout_seconds": 120}
            if self.window:
                call.update(_plan_before_send=dispatched, _plan_check=check_window)
            else:
                dispatched()
            with scan_stage("model"):
                response = ai_gateway.request_model(call, body)
            try:
                input_tokens, output_tokens = usage(response)
            except (AttributeError, ValueError):
                pass
            with scan_stage("validation"):
                claims, counts, verified = extract_response(config, response, excerpt)
            self._persist(section_id, key, claims, len(excerpt), verified and len(excerpt) == full_length,
                          usage_id=usage_id, counts=counts, config=config)
        except ai_gateway.ModelNotSent:
            engine.settle(usage_id, config, 0, 0, "not_sent")
            self._finish_flight(key, usage_id, False, not_sent_state="queued" if self.window else "failed")
            if self.window:
                raise
        except DomainError as error:
            engine.settle(usage_id, config, input_tokens if sent else 0, output_tokens if sent else 0,
                          "failed" if sent else "not_sent", error.code)
            uncertain = sent and input_tokens is None and error.code != "VKS_INVALID_EVIDENCE"
            if error.code == "VKS_CANCELLED":
                self._finish_flight(key, usage_id, sent, not_sent_state=None if sent else "queued")
                raise
            if self.window and not sent and error.code in {"VKS_CHATGPT_RECONNECT", "VKS_FORBIDDEN"}:
                self._finish_flight(key, usage_id, False, not_sent_state="queued")
                raise
            self._mark(section_id, "outcome_unknown" if uncertain else "failed", error.code)
            self._finish_flight(key, usage_id, uncertain)

    def prepare(self):
        require_run_enabled()
        with self.service.db() as s:
            s.scalar(select(Project.id).where(Project.id == self.pid).with_for_update())
            run, job, _ = self.active(s)
            job.stage = "EXTRACTING"
            recover_model_flights(s, run.id)
            chapters = work_rows(s, run.id).where(GraphEvolutionChapter.state == "queued")
            limit = 1 if self.window else run.scope["form"]["chapters_per_job"]
            keys = list(s.scalars(chapters.with_only_columns(GraphEvolutionChapter.section_id)
                                  .order_by(GraphEvolutionChapter.section_id).limit(limit)))
            engine = run.scope["form"]["engine"]
            automatic = run.scope.get("evolve", False)
        if engine == "rules":
            for batch in chunks(keys, limit if automatic else 50):
                self._rule_batch(batch)
            return {"run_id": self.identity}
        for section_id in keys:
            require_run_enabled()
            try:
                prepared = self._prepare(section_id)
                if prepared is None:
                    continue
                actor, config, text, key = prepared
                body, excerpt, bound = model_body(config, text)
                self._model(section_id, actor, config, body, excerpt, bound, key, len(text))
            except DomainError as error:
                if error.code == "VKS_CANCELLED" or self.window and (
                    isinstance(error, ai_gateway.ModelNotSent) or error.code in {"VKS_CHATGPT_RECONNECT", "VKS_FORBIDDEN"}
                ):
                    raise
                self._mark(section_id, "limited" if error.status == 413 else "failed", error.code)
        return {"run_id": self.identity}


def run_graph_analysis(service, jid, attempt, pid, payload):
    scan = GraphScanService(GraphEvolution(BusinessGraphService(service)))
    if payload.get("auto_graph"):
        from .graph_auto_evolution import run_auto_job

        return run_auto_job(scan, jid, attempt, pid, payload)
    return ScanWorker(scan, pid, payload["run_id"], jid, attempt).prepare()


def install_graph_runs(app, evolution, actor, envelope, prefix):
    from .graph_evolution_schedule import configure, read_schedule

    runs = GraphScanService(evolution)
    Principal = Annotated[Actor, Depends(actor)]
    Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=90)]
    Window = Annotated[UUID | None, Header(alias="X-VKS-Graph-Window")]
    SourceETag = Annotated[str | None, Header(alias="If-Match", pattern=r'^"[0-9a-f]{64}"$')]

    @app.get(prefix + "/schedule", response_model=PrototypeEnvelope[GraphScheduleView])
    def graph_scan_schedule(pid: UUID, request: Request, a: Principal, analysis_set_id: UUID):
        return envelope(request, read_schedule(runs, a, str(pid), analysis_set_id))

    @app.put(prefix + "/schedule", response_model=PrototypeEnvelope[GraphScheduleView])
    def configure_graph_scan_schedule(
        pid: UUID, form: GraphScheduleInput, request: Request, a: Principal, analysis_set_id: UUID, key: Key,
    ):
        return envelope(request, configure(runs, a, str(pid), analysis_set_id, form, key))

    @app.get(prefix + "/runs", response_model=PrototypeEnvelope[list[GraphRunView]])
    def list_graph_runs(pid: UUID, request: Request, a: Principal, analysis_set_id: UUID):
        return envelope(request, runs.history(a, str(pid), analysis_set_id))

    @app.post(prefix + "/runs/preview", response_model=PrototypeEnvelope[GraphRunScopePreview])
    def preview_graph_run(pid: UUID, form: GraphRunInput, request: Request, a: Principal):
        return envelope(request, runs.preview(a, str(pid), form))

    @app.post(prefix + "/runs", response_model=PrototypeEnvelope[GraphRunView], status_code=202)
    def create_graph_run(
        pid: UUID, form: GraphRunInput, key: Key, request: Request, a: Principal,
        window: Window = None, source_etag: SourceETag = None,
    ):
        if form.engine == "model":
            with studio_plan(evolution.service, request, a, str(pid)):
                return envelope(request, runs.create(a, str(pid), form, key, window, source_etag))
        return envelope(request, runs.create(a, str(pid), form, key, source_etag=source_etag))

    @app.get(prefix + "/runs/{run_id}", response_model=PrototypeEnvelope[GraphRunView])
    def graph_run(pid: UUID, run_id: UUID, request: Request, a: Principal):
        return envelope(request, runs.read(a, str(pid), run_id))

    @app.post(prefix + "/runs/{run_id}/cancel", response_model=PrototypeEnvelope[GraphRunView])
    def cancel_graph_run(pid: UUID, run_id: UUID, request: Request, a: Principal):
        return envelope(request, runs.cancel(a, str(pid), run_id))

    @app.post(prefix + "/runs/{run_id}/resume", response_model=PrototypeEnvelope[GraphRunView], status_code=202)
    def resume_graph_run(pid: UUID, run_id: UUID, key: Key, request: Request, a: Principal, window: Window = None):
        if runs.uses_window(a, str(pid), run_id):
            with studio_plan(evolution.service, request, a, str(pid)):
                return envelope(request, window_step(runs, a, str(pid), run_id, window, key))
        return envelope(request, runs.resume(a, str(pid), run_id, key))
