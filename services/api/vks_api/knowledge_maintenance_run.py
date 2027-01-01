"""Execute bounded knowledge-maintenance jobs using evidence and change sets."""

from __future__ import annotations

import re
import time
from contextlib import nullcontext

from sqlalchemy import select

from .business_graph_gap_ai import evaluate_gap_materials, gap_model_config
from .business_graph_supplements import GraphSupplements
from .document_change_sets import ChangeSetService
from .document_embeds import document_embeds, may_have_embeds
from .document_references import _index_data, _visible_endpoints, _visible_reference, body_hash
from .documents import DocumentService
from .graph_review_citations import ReplyRejected, proof_passages, quote_positions
from .knowledge_assessments import (
    EVALUATOR_VERSION,
    graph_question,
    require_current_assessment,
    save_assessment,
)
from .knowledge_autopilot import continue_when_idle, identity, insert_evidence, window
from .knowledge_evidence import EvidenceCollect, collect_evidence, require_current_evidence_pack
from .knowledge_maintenance import JOB_KIND, _event_access, _missing, event_matches_subject, list_issues, run_origin
from .knowledge_maintenance_contracts import MaintenanceRuleFields
from .knowledge_maintenance_models import KnowledgeMaintenanceRule, KnowledgeMaintenanceRun
from .knowledge_search import SearchControl
from .knowledge_views import resolve_view_selection
from .knowledge_workbench_contracts import OriginEvent
from .knowledge_workbench_scope import resolve_scope
from .models import Analysis, Entity, Job, KnowledgeOriginEvent, Revision, now
from .reading import ReadingService, revision_policy
from .service import DomainError, canonical, sha

WAIT_CODES = {"VKS_MODEL_NOT_CONFIGURED", "VKS_INVALID_EVIDENCE", "VKS_TARGET_UNAVAILABLE"}
CONFLICT_CODES = {"VKS_EVIDENCE_STALE", "VKS_CHANGESET_STALE", "VKS_VERSION_CONFLICT"}


def _step(action, state="completed", *, code=None, **refs):
    return {"action": action, "state": state, **({"code": code} if code else {}), **refs}


def _markdown_text(text):
    return re.sub(r"([\\`*_\[\]{}<>&#!|])", r"\\\1", text)


def _append_assessment(text, assessment):
    marker = f"<!-- vks:assessment:{assessment['input_fingerprint']} -->"
    if marker in text:
        return text
    quoted = "\n\n".join(
        "\n".join("> " + _markdown_text(line) for line in item["quote"].splitlines()) for item in assessment["quotes"]
    )
    return (
        text.rstrip()
        + "\n\n## 资料依据补充\n\n"
        + marker
        + "\n\n"
        + _markdown_text(assessment["reason"]).replace("\n", " ")
        + "\n\n"
        + quoted
        + f"\n\n判断回执：`{assessment['assessment_id']}`。\n"
    )


def _root_budget(s, run, key, limit, amount):
    s.get(KnowledgeOriginEvent, run.root_event_id, with_for_update=True)
    existing = sum(
        row.checkpoint_json.get(key, 0)
        for row in s.scalars(
            select(KnowledgeMaintenanceRun).where(KnowledgeMaintenanceRun.root_event_id == run.root_event_id)
        )
    )
    return existing + amount <= limit


class MaintenanceExecutor:
    def __init__(self, service, job_id, attempt):
        self.service = service
        self.reader = ReadingService(service)
        self.job_id = job_id
        self.attempt = attempt
        self.last_claim = None
        self.blocked_sources = set()
        self.metrics = {}
        self.local_steps = []
        self.review_budget_exhausted = False
        self.pending_graph = None
        self.restored_decisions = []

    def _fence(self, s, *, lock=False):
        from .jobs import current_actor

        job = s.get(Job, self.job_id, populate_existing=True, with_for_update=lock)
        if (
            job is None
            or job.kind != JOB_KIND
            or job.state != "running"
            or job.attempt != self.attempt
            or job.cancel_requested
            or (job.lease_until and job.lease_until <= now())
        ):
            raise DomainError("VKS_CANCELLED", "维护任务已取消或租约已变化", 409)
        run = s.get(KnowledgeMaintenanceRun, job.input_json["run_id"], populate_existing=True, with_for_update=lock)
        if not run or run.job_id != job.id:
            raise _missing()
        actor = current_actor(self.service, job.created_by, job.project_id, s, job=job)
        self.service.require(s, actor, run.project_id, "knowledge:edit")
        rule = s.get(KnowledgeMaintenanceRule, run.rule_id, populate_existing=True, with_for_update=lock)
        if not rule or rule.row_version != run.rule_version or rule.owner_id != run.owner_id:
            raise DomainError("VKS_VERSION_CONFLICT", "维护规则已变化，请按新版本重新运行", 412)
        return job, run, actor, MaintenanceRuleFields.model_validate(rule.definition_json)

    def _validate_job(self, s):
        self._fence(s)

    def _change(self, fn, session=None):
        with nullcontext(session) if session is not None else self.service.db() as s:
            job, run, actor, config = self._fence(s, lock=True)
            checkpoint = dict(run.checkpoint_json)
            result = fn(s, job, run, actor, config, checkpoint)
            run.checkpoint_json = checkpoint
            return result

    def _graph_usage(self, tokens):
        self.metrics["graph_tokens"] = self.metrics.get("graph_tokens", 0) + sum(tokens)

    def _document_usage(self, tokens):
        self.metrics["document_tokens"] = self.metrics.get("document_tokens", 0) + sum(tokens)

    def _timed(self, name, fn, *args):
        start = time.monotonic()
        try:
            return fn(*args)
        finally:
            self.metrics[name] = self.metrics.get(name, 0) + round((time.monotonic() - start) * 1000)
            if name == "discovery_ms":
                self.metrics[name] = max(0, self.metrics[name] - self.metrics.get("graph_ms", 0))

    def _checkpoint_change(self, fn, *, sealing=False):
        from .knowledge_autopilot import SNAPSHOT_INTERVAL
        from .versioning.checkpoint import workspace_session

        with self.reader.db() as s:
            job, run, actor, _ = self._fence(s)
            state = run.checkpoint_json
            event = s.get(KnowledgeOriginEvent, run.event_id)
            if event is None:
                raise _missing()
            inputs = event.inputs_json
            calls = inputs.get("since_snapshot", inputs.get("window_calls", 0)) + state.get("model_calls", 0)
            prepare = state.get("pending_snapshot") and (
                sealing or calls >= SNAPSHOT_INTERVAL or state.get("retry_delay")
            )
            version = state.get("snapshot_version", job.input_json["expected_selection_version"])
        if not prepare:
            return self._change(fn)
        payload = {"analysis_set_id": run.analysis_set_id, "expected_selection_version": version}
        # Retain the job, lease, policy and version fences in the same transaction
        # as the idempotent release and checkpoint. Concurrent commits discard preparation.
        start = time.monotonic()
        with workspace_session(self.service, actor, run.project_id, payload, "maintenance." + run.id) as writer:
            if not sealing:
                self.metrics["checkpoint_ms"] = round((time.monotonic() - start) * 1000)
            return self._change(fn, writer)

    def _read_context(self):
        with self.reader.db() as s:
            job, run, actor, config = self._fence(s)
            event = s.get(KnowledgeOriginEvent, run.event_id)
            if event is None or not _event_access(self.service, s, actor, run.project_id, event):
                raise _missing()
            pid, aid = run.project_id, run.analysis_set_id
            analysis, _, scope = resolve_scope(self.service, s, actor, pid, {"analysis_set_id": aid})
            self.service._version(analysis.selection_version, job.input_json["expected_selection_version"])
            view = config.scope.model_dump(mode="json", include={"view_id", "view_row_version"}, exclude_none=True)
            if view:
                resolved_scope, document_revs, _, selection_hash = resolve_view_selection(
                    self.service,
                    s,
                    actor,
                    pid,
                    {"analysis_set_id": aid, **view},
                )
                if resolved_scope != scope:
                    raise DomainError("VKS_VERSION_CONFLICT", "维护视图不再对应当前工作草稿", 412)
                selected = set(document_revs)
            else:
                selection_hash = scope["scope_fingerprint"]
                selected = None
            choices, _ = self.reader.selections(s, analysis, None)
            explicit = {choices[str(eid)] for eid in config.scope.target_document_ids if str(eid) in choices}
            if selected is not None:
                explicit &= selected
            filtered = bool(config.scope.target_document_ids)
            targets, changed = self._targets(s, actor, pid, analysis, scope, selected, explicit, filtered, config)
            graph_key, gap_key = config.scope.graph_key, config.scope.gap_key
            graph_release = str(config.scope.graph_release_id) if config.scope.graph_release_id else None
            if event.kind == "assessment_current":
                graph_key = graph_key or event.inputs_json.get("graph_key")
                gap_key = gap_key or event.inputs_json.get("gap_key")
                graph_release = graph_release or event.inputs_json.get("graph_release_id")
            auto = run.rule_id == identity(pid, aid, actor.id)
            size = config.limits.max_model_calls
            # Newly imported sources may resolve a gap even if none of its old citations changed.
            self.refresh_sources = auto and (
                event.kind in {"source_imported", "documents_changed"} or event.inputs_json.get("refresh_sources", False)
            )
            self.pending_graph = run.checkpoint_json.get("pending_graph") if auto else None
            if self.pending_graph:
                from .knowledge_graph_batches import restore_graph_writes

                self.restored_decisions, issues = restore_graph_writes(
                    self, s, actor, pid, aid, config, self.pending_graph
                )
                self.batch_start = self.pending_graph["next_offset"]
                self.review_budget_exhausted = self.pending_graph["pending_review"]
                return (pid, aid, actor, config, scope, view, selection_hash, run_origin(run),
                        targets, changed, issues, self.batch_start)
            scan = auto and size and not graph_release and not gap_key and "reevaluate" in config.actions and "collect_evidence" in config.actions
            # GapReview bounds a source-only read to 120 identities. The
            # model budget is independent and remains unchanged.
            limit = 120 if scan else size
            offset = window(s, run) if auto and not gap_key else 0
            if event.kind in {"source_imported", "documents_changed", "watch_catchup"}:
                offset = 0
            if (
                auto
                and event.kind == "ai_continue"
                and ("after_document" in event.inputs_json or ("prototype_tried" in event.inputs_json
                     and not event.inputs_json.get("prototype_first")))
            ):
                issues = []
            else:
                issues = list_issues(
                    self.service,
                    s,
                    actor,
                    pid,
                    None if graph_release else aid,
                    release_id=graph_release,
                    graph_key=graph_key,
                    gap_key=gap_key,
                    offset=offset,
                    limit=limit + 1 if auto else max(1, size + config.limits.max_documents),
                )
            if auto and event.kind != "ai_continue" and offset and not issues:
                issues = list_issues(self.service, s, actor, pid, aid, limit=limit + 1)
                offset = 0
            self.batch_start = offset
            take = size
            if scan and issues:
                self.blocked_sources = self._blocked_sources(s, actor, pid, aid, issues[:size])
                if len(issues) > size and all((k, g.gap_id) in self.blocked_sources for _, k, g in issues[:size]):
                    self.blocked_sources.update(self._blocked_sources(s, actor, pid, aid, issues[size:limit]))
                # Extend only over a consecutive run of locally blocked gaps.
                # An eligible question always retains its original model budget.
                blocked = 0
                for _, key, gap in issues[:limit]:
                    if (key, gap.gap_id) not in self.blocked_sources:
                        break
                    blocked += 1
                take = max(size, blocked)
            next_offset = offset + take if auto and len(issues) > take else 0
            if auto:
                issues = issues[:take]
                if scan and len(issues) > size:
                    self.local_steps = self._timed("graph_ms", self._local_review, s, actor, pid, aid, issues)
                    if not self.local_steps:
                        issues = issues[:size]
                        next_offset = offset + size
            return (
                pid,
                aid,
                actor,
                config,
                scope,
                view,
                selection_hash,
                run_origin(run),
                targets,
                changed,
                issues,
                next_offset,
            )

    def _local_review(self, s, actor, pid, aid, issues):
        """Batch only negative decisions. Any usable receipt takes the normal path."""
        from .assessment_inheritance import scoped_assessments
        from .graph_read_facts import read_facts
        from .graph_review_dispatch import pending_for_graphs

        with read_facts(s, pid, actor=actor, aid=aid):
            try:
                subjects = [self._current_subject(s, actor, pid, aid, issue) for issue in issues]
                prior = scoped_assessments(self.service, s, actor, pid, subjects, aid=aid)
            except DomainError as error:
                if error.code in WAIT_CODES:
                    return []
                raise
            if any(row["origin"] == "external_agent" for row in prior.values()):
                return []
            pending = pending_for_graphs(s, pid, {key for _, key, _ in issues})
            if None in pending:
                return []
            steps = []
            for _, key, gap in issues:
                held = any(sha(canonical([key, item])) in pending for item in (gap.gap_id, gap.key) if item)
                steps.append(_step("reevaluate", "waiting_input",
                                   code="REVIEW_DELIVERY_PENDING" if held else "GRAPH_SOURCE_PENDING"))
            return steps

    def _blocked_sources(self, s, actor, pid, aid, issues):
        from .business_graphs import BusinessGraphService
        from .graph_gap_review import GapReview, source_blockers

        graphs = BusinessGraphService(self.service)
        if not graphs._selected_graphs(s, actor, pid, None, aid):
            return set()
        try:
            settings = gap_model_config(self.service, actor, pid, session=s, background=True)
        except DomainError as error:
            if error.code == "VKS_MODEL_NOT_CONFIGURED":
                return set()
            raise
        groups = {}
        for _, key, gap in issues:
            if gap.gap_id:
                groups.setdefault(key, []).append(gap.gap_id)
        blocked = set()
        for key, ids in groups.items():
            form = GapReview(analysis_set_id=aid, graph_key=key, gap_ids=ids)
            try:
                blocked.update((key, gid) for gid in source_blockers(graphs, s, actor, pid, form, settings))
            except DomainError as error:
                # A gap may only exist in the selected historical release.
                # In that case the normal per-question path is authoritative.
                if error.code not in {"VKS_TARGET_UNAVAILABLE", "VKS_NOT_FOUND"}:
                    raise
        return blocked

    def _targets(self, s, actor, pid, analysis, scope, selected, explicit, filtered, config):
        wants_refs = (
            config.trigger == "referenced_content_changed" or "acknowledge_handled_references" in config.actions
        )
        if not wants_refs:
            return explicit, []
        _, _, refs, details = _index_data(self.service, s, analysis, None)
        candidates = [
            row
            for row in refs
            if row["content_status"] == "changed"
            and row["resolution_status"] == "resolved"
            and not row["excluded"]
            and (selected is None or row["source"]["document_revision_id"] in selected)
            and (not filtered or row["source"]["document_revision_id"] in explicit)
        ]
        visible = _visible_endpoints(self.service, s, actor, pid, candidates, load_body=False)
        changed = []
        sources = set()
        for row in candidates:
            projected = _visible_reference(row, visible, details.get(row["id"]))
            if projected is None or projected["resolution_status"] != "resolved":
                continue
            endpoint = projected["target"]
            doc_id = endpoint["document_revision_id"]
            sid = endpoint["section_revision_id"]
            doc = visible[doc_id]
            revision = visible.get(sid) or doc
            entity = s.get(Entity, doc.entity_id)
            if not entity:
                continue
            embeds = (
                document_embeds(
                    self.service, s, actor, analysis, None, doc_id, section_revision_id=sid, include_content=False
                )
                if may_have_embeds(doc)
                else {
                    "truncated": False,
                    "items": [],
                    "composite_content_fingerprint": None,
                    "final_content_fingerprint": None,
                }
            )
            if embeds["truncated"] or any(item["resolution_status"] != "resolved" for item in embeds["items"]):
                continue
            target = {
                "document_id": entity.id,
                "document_revision_id": doc_id,
                "document_key": entity.stable_key,
                "section_revision_id": sid,
                "section_key": s.get(Entity, revision.entity_id).stable_key if sid else None,
                "content_sha256": body_hash(revision),
                "composite_content_fingerprint": embeds["composite_content_fingerprint"],
                "source_scope": scope,
                "scope_relation": "root",
            }
            source_id = row["source"]["document_revision_id"]
            sources.add(source_id)
            changed.append((visible[source_id].entity_id, projected, target, embeds["final_content_fingerprint"]))
            if len(changed) >= 96:
                break
        return (sources if config.trigger == "referenced_content_changed" else explicit or sources), changed

    def _record_step(self, step, *, assessment_id=None):
        def save(s, job, run, actor, config, checkpoint):
            checkpoint["steps"] = [*checkpoint.get("steps", []), step]
            if assessment_id:
                checkpoint["assessment_ids"] = list(
                    dict.fromkeys([*checkpoint.get("assessment_ids", []), assessment_id])
                )
            job.stage = "MAINTENANCE_" + step["action"].upper()

        self._change(save)

    def _claim_model(self, item, input_fingerprint, session=None, *, reserve=None):
        def claim(s, job, run, actor, config, checkpoint):
            calls = dict(checkpoint.get("evaluation_calls", {}))
            if item in calls and checkpoint.get("retry_item") != item:
                return calls[item] if calls[item] != "inflight" else None
            if not _root_budget(s, run, "model_calls", config.limits.max_model_calls, 1):
                if session is not None:
                    self.review_budget_exhausted = True
                return None
            if checkpoint.get("retry_item") == item:
                del checkpoint["retry_item"]
                if checkpoint.pop("retry_input_sha256", None) != input_fingerprint:
                    raise DomainError("VKS_EVIDENCE_STALE", "重试前依据已变化", 412)
            if reserve and not reserve(s, actor):
                return None
            self.last_claim = item
            calls[item] = "inflight"
            checkpoint["evaluation_calls"] = calls
            checkpoint["model_calls"] = checkpoint.get("model_calls", 0) + 1
            checkpoint["evaluation_input_sha256"] = input_fingerprint
            return True

        return self._change(claim, session)

    def _current_subject(self, s, actor, pid, aid, selected):
        """An edited graph may contain gaps absent from its original source release."""
        from .business_graphs import BusinessGraphService
        from .models import Release

        release_id, key, gap = selected
        subject = (release_id, key, gap.key)
        try:
            candidate, _ = graph_question(self.service, s, actor, pid, *subject)
            if (candidate.gap_id != gap.gap_id or candidate.question != gap.question
                    or candidate.missing_evidence != gap.missing_evidence):
                raise DomainError("VKS_TARGET_UNAVAILABLE", "问题身份已变化", 404)
            return subject
        except DomainError as error:
            if error.code != "VKS_TARGET_UNAVAILABLE":
                raise
            latest = s.scalar(
                select(Release.id).where(Release.project_id == pid, Release.storage_format == "state_root")
                .order_by(Release.created_at.desc()).limit(1)
            )
            if not latest or latest == release_id:
                raise
            graphs = BusinessGraphService(self.service)
            hashes = []
            for rid, analysis in ((None, aid), (latest, None)):
                selection = graphs._selected_graphs(s, actor, pid, rid, analysis)
                if not selection:
                    raise
                tree, root = selection
                ref = tree.find(pid, root, "graphs", key)
                if not ref:
                    raise
                hashes.append(tree.record(ref)["payload_hash"])
            if hashes[0] != hashes[1]:
                raise
            candidate, _ = graph_question(self.service, s, actor, pid, latest, key, gap.key)
            if (candidate.gap_id != gap.gap_id or candidate.question != gap.question
                    or candidate.missing_evidence != gap.missing_evidence):
                raise
            return latest, key, gap.key

    def _assessment(self, pid, aid, actor, config, scope, view, origin, selected):
        from .maintenance_targets import target_lock

        release_id, graph_key, gap = selected
        with target_lock(self.service, pid, aid, "gap", release_id, graph_key, gap.key):
            return self._assess_current(pid, aid, actor, config, scope, view, origin, selected)

    def _assess_current(self, pid, aid, actor, config, scope, view, origin, selected):
        release_id, graph_key, gap = selected
        if origin["rule_id"] == identity(pid, aid, actor.id) and not config.scope.graph_release_id:
            try:
                with self.reader.db() as s:
                    release_id, _, _ = self._current_subject(s, actor, pid, aid, selected)
            except DomainError as error:
                if error.code not in WAIT_CODES:
                    raise
                self._record_step(_step("reevaluate", "waiting_input", code=error.code))
                return None
        subject = (release_id, graph_key, gap.key)
        autonomous = origin["rule_id"] == identity(pid, aid, actor.id)
        try:
            with self.reader.db() as s:
                from .assessment_inheritance import scoped_assessments
                from .maintenance_evidence import validate_document_receipt

                current = scoped_assessments(self.service, s, actor, pid, [subject], aid=aid).get(subject)
                reusable = (current and not self.refresh_sources and current["validity"] == "current"
                            and current["origin"] in config.conditions.assessment_origin
                            and (current["origin"] == "external_agent" or "reevaluate" not in config.actions)
                            and validate_document_receipt(self.service, s, actor, pid, aid, subject, gap,
                                                          current, view, autonomous))
            if reusable:
                self._record_step(
                    _step("assessment", assessment_id=current["assessment_id"]), assessment_id=current["assessment_id"]
                )
                return current
        except DomainError as error:
            if error.code not in WAIT_CODES:
                raise
        if "collect_evidence" not in config.actions:
            self._record_step(_step("collect_evidence", "skipped", code="NO_CURRENT_ASSESSMENT"))
            return None
        if "reevaluate" in config.actions:
            from .graph_review_dispatch import pending_slots

            with self.reader.db() as s:
                pending = pending_slots(s, pid, graph_key)
            if None in pending:
                raise DomainError("VKS_STATE_CONFLICT", "历史请求范围不明确，已停止模型复核。", 409)
            if any(sha(canonical([graph_key, key])) in pending for key in (gap.gap_id, gap.key) if key):
                self._record_step(_step("reevaluate", "waiting_input", code="REVIEW_DELIVERY_PENDING"))
                return None
        if autonomous and (graph_key, gap.gap_id) in self.blocked_sources:
            self._record_step(_step("reevaluate", "waiting_input", code="GRAPH_SOURCE_PENDING"))
            return None
        prompt = f"{gap.question} {gap.missing_evidence}" if autonomous else gap.question
        request = EvidenceCollect(
            analysis_set_id=aid,
            question=prompt[:1000],
            max_items=16,
            max_total_chars=8000,
            page_size=8,
            max_page_chars=3600,
            dependency_scope="within_view" if view else "within_release",
            **view,
        ).model_dump(mode="json", exclude_none=True)
        page = collect_evidence(self.service, actor, pid, request, control=SearchControl(background=True))
        pack_id = page["pack_id"]
        self._record_step(_step("collect_evidence", pack_id=pack_id))
        if "reevaluate" not in config.actions:
            return None
        try:
            settings = gap_model_config(self.service, actor, pid, background=True)
            from .graph_gap_rules import rejection
            from .knowledge_assessments import _stored_receipt, same_model_material
            from .knowledge_evidence import persist_pack
            from .maintenance_evidence import assemble, latest_for_reuse, original_context, receipt_positions

            search_id = pack_id

            def inputs(session, principal):
                pack = require_current_evidence_pack(self.service, session, principal, pid, search_id)
                checked, supporting = graph_question(self.service, session, principal, pid, *subject)
                if (pack["scope"]["scope_fingerprint"] != scope["scope_fingerprint"]
                        or checked.gap_id != gap.gap_id or checked.question != gap.question
                        or checked.missing_evidence != gap.missing_evidence):
                    raise DomainError("VKS_EVIDENCE_STALE", "维护范围已变化", 412)
                extras = self._approved(session, principal, pid, settings, supporting, pack["items"], required=True)
                built = assemble(self.service, session, principal, pid, aid, release_id, graph_key, checked, pack, extras,
                                 settings, view=view, autonomous=autonomous)
                return pack, checked, supporting, built

            with self.reader.db() as s:
                try:
                    pack, checked_gap, supporting, built = inputs(s, actor)
                except DomainError as error:
                    if not autonomous or error.code != "VKS_EVIDENCE_STALE" or error.details.get("source_issue") not in (
                        "outdated_reference", "unresolved_association", "note_only", "context_only",
                    ):
                        raise
                    self._record_step(_step("reevaluate", "waiting_input", code="GRAPH_SOURCE_PENDING"))
                    return None
                from .graph_review_dispatch import billing_cursors

                identity_key = checked_gap.gap_id or gap.key
                cursor = billing_cursors(s, pid, graph_key, [identity_key])[identity_key]
                current = latest_for_reuse(self.service, s, actor, pid, aid, graph_key, checked_gap) if built else None
                reusable = suppressed = foreign = scope_changed = False
                if built:
                    eligible, material = built.items, built.material
                    context, fingerprint, menu, prior = built.context, built.binding, built.menu, built.prior
                    # Existing negative receipts over exactly the same search
                    # inputs suppress a repeat only. They confer no authority
                    # to resolve, restore, or write an answer.
                    if current and current["origin"] in config.conditions.assessment_origin:
                        saved = _stored_receipt(self.service, s, actor, pid, current["assessment_id"])
                        legacy = current["answerability"] == "insufficient" and not saved.get("review_context")
                        items = self._approved(
                            s, actor, pid, settings, supporting, pack["items"]) if legacy else eligible
                        if same_model_material(self.service, s, actor, pid, current, checked_gap,
                                               supporting, items, settings):
                            foreign = current["actor_id"] != actor.id
                            suppressed = legacy and not foreign
                            from .maintenance_evidence import eligible_citations

                            scope_changed = saved.get("review_context") != context or not eligible_citations(saved, built)
                            reusable = not foreign and not scope_changed
            if not built:
                self._record_step(_step("reevaluate", "skipped", code="GRAPH_RECOVERY_AVAILABLE"))
                return None

            def validate(verdict, quotes, positions):
                if verdict != "answerable":
                    return
                with self.reader.db() as session:
                    passages, positions = original_context(
                        self.service, session, actor, pid, [i["source"] for i in eligible],
                        proof_passages(material), positions,
                    )
                if rejection(
                    material["question"], quotes, missing=material["missing"],
                    target={**material["target"], "menu": menu}, passages=passages,
                    quote_positions=positions,
                ):
                    raise ReplyRejected("insufficient_support", "引文未完整覆盖问题或与业务条件冲突")

            if suppressed:
                # Report the previous negative as history, never add its ID to
                # completed assessments or use it to generate document changes.
                self._record_step(_step("reevaluate", "skipped", code="LEGACY_INPUT_ALREADY_EVALUATED"))
                return current
            if (prior["status"] == "已核实" or gap.status == "已核实"
                    or (prior.get("gap_judgments") or {}).get("answerability") == "answerable"
                    or prior.get("auto_resolved_gaps") or prior.get("gap_proof_sets")):
                # A rule upgrade can flag a retained result without new business material.
                # It must not turn an old paid judgment into an automatic retry.
                self._record_step(_step("reevaluate", "skipped", code="GRAPH_ALREADY_VERIFIED"))
                return None
            if foreign:
                self._record_step(_step("reevaluate", "waiting_input", code="ASSESSMENT_ACTOR_CHANGED"))
                return None
            if scope_changed:
                # An incompatible scope or a restricted quotation is not a
                # license to charge again, even without a modern dispatch row.
                self._record_step(_step("reevaluate", "waiting_input", code="ASSESSMENT_NOT_AUTHORITATIVE"))
                return None
            if reusable:
                previous = prior.get("assessment")
                if (prior.get("gap_judgments") or prior.get("gap_invalidations") or (previous and (
                        previous.get("validity") != "current" or previous.get("assessment_id") != current["assessment_id"]))):
                    self._record_step(_step("reevaluate", "waiting_input", code="ASSESSMENT_NOT_AUTHORITATIVE"))
                    return None
                validate(current["answerability"], [q["quote"] for q in current["quotes"]],
                         receipt_positions(saved, proof_passages(material)))
                rid = current["assessment_id"]
                self._record_step(_step("assessment", assessment_id=rid), assessment_id=rid)
                return current
            with self.service.db() as s:
                pack = dict(pack, items=eligible, max_page_chars=24000, page_size=1)
                persist_pack(self.service, s, actor, pid, pack)
                pack_id = pack["pack_id"]
            call_key = sha(canonical(subject))
            dispatches = []

            def reserve(session, usage_id):
                # Count only actual reservations, in the same transaction as
                # the delivery guard. Cached reads never consume a task slot.
                phase = dispatches[-1].phase
                key = call_key if phase == "original" else call_key + ".correction"
                permit = self._claim_model(key, fingerprint, session)
                if permit is not True:
                    code = "ASSESSMENT_INPUT_CHANGED" if isinstance(permit, str) else "MODEL_CALL_LIMIT_OR_INTERRUPTED"
                    raise DomainError("VKS_BUDGET_EXCEEDED", "维护调用额度不足或原调用未完成", 409,
                                      {"reason": code})

            def recheck(session, principal):
                if inputs(session, principal)[3] != built:
                    raise DomainError("VKS_EVIDENCE_STALE", "模型分析输入已变化", 412)

            def preflight():
                with self.reader.db() as s:
                    self._fence(s)
                    recheck(s, actor)

            decision = evaluate_gap_materials(
                self.service, actor, pid, [material],
                on_usage=self._graph_usage,
                preflight=preflight,
                on_dispatch=dispatches.append,
                on_reserved=reserve,
                expected_config=settings,
                dispatch_context=("maintenance", [aid, graph_key, gap.key], fingerprint,
                                  sha(canonical([graph_key, identity_key])), checked_gap.gap_id, cursor),
                structured=True,
            )[material["key"]]
            resolved = decision["_resolved"]
            validate(decision["answerability"], [q for _, _, q in resolved], quote_positions(material, resolved))
            # Resolution already disambiguated identical passages. A single
            # source can support several distinct, non-overlapping facts.
            quotes = []
            for _, index, quotation in decision["_resolved"]:
                item = eligible[index]
                if quotation not in item["quote"]:
                    raise DomainError("VKS_INVALID_EVIDENCE", "评估引文无法回到实际发送的原文", 422)
                quotes.append({"pack_id": pack_id, "item_id": item["item_id"], "quote": quotation})
            supplied = dict(
                decision,
                quotes=quotes,
                graph_release_id=release_id,
                graph_key=graph_key,
                gap_key=gap.key,
                pack_id=pack_id,
                evaluator_version=EVALUATOR_VERSION,
            )

            def install(s, job, run, principal, policy, checkpoint):
                if settings != gap_model_config(self.service, principal, pid, session=s, background=True):
                    raise DomainError("VKS_EVIDENCE_STALE", "模型配置已变化", 412)

                def confirm(session, final_gap, evidence, items):
                    dispatches[-1].require_current(session)
                    recheck(session, principal)
                    if list(items.values()) != eligible:
                        raise DomainError("VKS_EVIDENCE_STALE", "保存前模型输入已变化", 412)

                receipt = save_assessment(
                    self.service,
                    s,
                    principal,
                    pid,
                    supplied,
                    model_config=settings,
                    run_id=run.id,
                    origin=OriginEvent.model_validate(origin),
                    used_item_ids={item["item_id"] for item in eligible},
                    permission_check=confirm,
                    review_context=context,
                )
                rid = receipt["assessment_id"]
                checkpoint["evaluation_calls"] = {**checkpoint.get("evaluation_calls", {}), call_key: rid}
                checkpoint["assessment_ids"] = [*checkpoint.get("assessment_ids", []), rid]
                checkpoint["steps"] = [
                    *checkpoint.get("steps", []),
                    _step("reevaluate", assessment_id=rid, pack_id=pack_id),
                ]
                return receipt

            return self._change(install)
        except DomainError as error:
            reason = error.details.get("reason")
            if reason == "input_already_evaluated":
                self._record_step(_step("reevaluate", "skipped", code="INPUT_ALREADY_EVALUATED", pack_id=pack_id))
                return None
            if error.code in WAIT_CODES or error.code == "VKS_BUDGET_EXCEEDED":
                code = reason if reason in {"ASSESSMENT_INPUT_CHANGED", "MODEL_CALL_LIMIT_OR_INTERRUPTED"} else error.code
                self._record_step(_step("reevaluate", "waiting_input", code=code, pack_id=pack_id))
                return None
            raise

    def _approved(self, s, actor, pid, config, supporting, items, *, required=False):
        def can_send(rid):
            row = s.get(Revision, rid)
            return self.service._visible_revision(s, actor, pid, row) and GraphSupplements._may_send(
                s,
                pid,
                row,
                config["allow_source"],
            )

        if not all(
            can_send(item["document_revision_id"]) and can_send(item["section_revision_id"]) for item in supporting
        ):
            if required:
                raise DomainError("VKS_TARGET_UNAVAILABLE", "原图谱依据无法完整发送", 404)
            return []
        return [
            item
            for item in items
            if "**资料原文** ·" not in item["quote"]
            and "**引用更新** ·" not in item["quote"]
            and can_send(item["source"]["document_revision_id"])
            and (not item["source"].get("section_revision_id") or can_send(item["source"]["section_revision_id"]))
        ]

    @staticmethod
    def _target_matches(assessment, target):
        fields = "document_revision_id", "section_revision_id", "content_sha256", "composite_content_fingerprint"
        return any(all(ref.get(field) == target.get(field) for field in fields) for ref in assessment["evidence_refs"])

    def _prepare(self, pid, aid, actor, config, scope, origin, targets, changed, assessments):
        if not assessments or not targets or "prepare_document_changes" not in config.actions:
            return None
        writes, operations = [], []
        with self.reader.db() as s:
            _, run, _, _ = self._fence(s)
            auto = run.rule_id == identity(pid, aid, actor.id)
            rows = [row for rid in sorted(targets) if (row := s.get(Revision, rid)) is not None]
            for row in rows:
                if len(writes) >= config.limits.max_documents:
                    break
                if not self.service._visible_revision(s, actor, pid, row):
                    continue
                entity = s.get(Entity, row.entity_id)
                if not entity or entity.type != "document":
                    continue
                chapters = DocumentService._sections(s, entity, row, aid)
                if any(not self.service._visible_revision(s, actor, pid, chapter) for chapter in chapters):
                    continue
                refs = [(ref, target, final) for doc_id, ref, target, final in changed if doc_id == entity.id]
                findings = [
                    assessment
                    for assessment in assessments
                    if (not refs and config.trigger != "referenced_content_changed")
                    or any(
                        self._target_matches(assessment, target) and target["document_id"] != entity.id
                        for _, target, _ in refs
                    )
                ]
                if not findings:
                    continue
                content = row.content
                handled = {}
                applied = []
                for assessment in findings:
                    require_current_assessment(self.service, s, actor, pid, assessment["assessment_id"])
                    if not auto:
                        content = _append_assessment(content, assessment)
                        applied.append(assessment)
                        continue
                    for ref, target, _ in refs:
                        if target["document_id"] == entity.id or not self._target_matches(assessment, target):
                            continue
                        chapter = next((c for c in chapters if c.id == ref["source"]["section_revision_id"]), None)
                        source = s.get(Revision, target["section_revision_id"] or target["document_revision_id"])
                        if not chapter or not source or any(revision_policy(s, source).values()):
                            continue
                        if any(revision_policy(s, s.get(Revision, target["document_revision_id"])).values()):
                            continue
                        revised = insert_evidence(
                            content, chapter.content, assessment, source.content, _markdown_text, target, ref["id"]
                        )
                        if revised != content:
                            applied.append(assessment)
                            handled[ref["id"]] = assessment
                            content = revised
                            break
                findings = applied
                if content == row.content:
                    continue
                writes.append(
                    {
                        "document_id": entity.id,
                        "base_revision_id": row.id,
                        "row_version": row.metadata_json.get("row_version", 1),
                        "expected_body_sha256": body_hash(row),
                        "markdown": content,
                        "assessment_ids": [item["assessment_id"] for item in findings],
                        "reason": "用当前图谱评估的准确依据补充说明",
                    }
                )
                if "acknowledge_handled_references" in config.actions:
                    for ref, target, final in refs:
                        if target["document_id"] == entity.id:
                            continue
                        assessment = next((value for value in findings if self._target_matches(value, target)), None)
                        if auto:
                            assessment = handled.get(ref["id"])
                        if not assessment:
                            continue
                        operations.append(
                            {
                                "source_document_id": entity.id,
                                "reference_id": ref["id"],
                                "op": "acknowledge_content",
                                "expected_source_declaration_sha256": ref["declaration_sha256"],
                                "expected_target_before": target,
                                "expected_target_after": {
                                    "document_id": target["document_id"],
                                    "section_key": target["section_key"],
                                    "content_sha256": target["content_sha256"],
                                    "composite_content_fingerprint": final or target["content_sha256"],
                                },
                                "assessment_id": assessment["assessment_id"],
                                "reason": "具备当前证据，确认已处理引用",
                            }
                        )
        if not writes:
            return None
        # An evidence producer edited in the same plan cannot be assumed
        # unchanged. Leave that occurrence for the next accurately based run.
        edited_ids = {write["document_id"] for write in writes}
        operations = [op for op in operations if op["expected_target_before"]["document_id"] not in edited_ids]
        payload = {
            "analysis_set_id": aid,
            "expected_selection_version": scope["selection_version"],
            "writes": writes,
            "reference_operations": operations,
            "mode": "atomic",
        }
        if auto:
            from .knowledge_graph_batches import prepare_graph_writes

            return prepare_graph_writes(self, actor, pid, payload, origin)[0]
        return ChangeSetService(self.service).prepare(
            actor, pid, payload, "maintenance-prepare." + origin["origin_run_id"], origin=origin,
        )

    def _seal_prototypes(self, s, job, run, actor, config, checkpoint):
        """Freeze completed work before unrelated graph/document failures can interrupt it."""
        from .knowledge_prototype_review import save_prototypes

        checkpoint["prototype_checked_version"] = job.input_json["expected_selection_version"]
        if not checkpoint.get("pending_snapshot"):
            return
        analysis = s.get(Analysis, run.analysis_set_id, with_for_update=True)
        expected = checkpoint.get("snapshot_version", job.input_json["expected_selection_version"])
        self.service._version(analysis.selection_version, expected)
        if analysis.state == "frozen" or not _event_access(
            self.service, s, actor, run.project_id, s.get(KnowledgeOriginEvent, run.event_id)
        ):
            raise _missing()
        save_prototypes(self.service, s, actor, run, checkpoint, expected, _step)
        checkpoint["prototype_release_id"] = checkpoint["release_id"]

    def _needs_prototype_pass(self, version):
        with self.reader.db() as s:
            _, run, _, _ = self._fence(s)
            state = run.checkpoint_json
            return ("after_document" not in state and not state.get("prototype_first")
                    and state.get("prototype_checked_version") != version)

    def _complete(self, *, state, code=None):
        def finish(s, job, run, actor, config, checkpoint, state=state):
            if code:
                step_state = state if state in {"conflict", "waiting_input", "failed"} else "skipped"
                checkpoint["steps"] = [*checkpoint.get("steps", []), _step("maintenance", step_state, code=code)]
            autonomous = run.rule_id == identity(run.project_id, run.analysis_set_id, run.owner_id)
            if autonomous and state in {"completed", "waiting_input"}:
                checkpoint["covered_version"] = checkpoint.get(
                    "current_selection_version", checkpoint.get("snapshot_version", job.input_json["expected_selection_version"])
                )
            if autonomous and (state in {"completed", "waiting_input"} or code == "EVIDENCE_CONFLICT"):
                if checkpoint.get("waiting_for_model") or any(
                    item.get("code") == "VKS_MODEL_NOT_CONFIGURED" for item in checkpoint.get("steps", [])
                ):
                    from .knowledge_autopilot import background_ready

                    checkpoint["waiting_for_model"] = not background_ready(self.service, s, actor, run.project_id)
                continue_when_idle(s, run, checkpoint)
            if checkpoint.get("release_id") and state == "waiting_input" and any(
                step["action"] == "repair_graph_effect" for step in checkpoint.get("steps", [])
            ):
                state = "completed"
            if autonomous and state == "completed" and not checkpoint.get("new_revision_ids") and not checkpoint.get("release_id"):
                blocked = {step["state"] for step in checkpoint.get("steps", [])}
                checkpoint["state"] = (
                    "conflict" if "conflict" in blocked else ("waiting_input" if "waiting_input" in blocked else state)
                )
            else:
                checkpoint["state"] = state
            if autonomous:
                if (checkpoint.get("pending_snapshot") and not checkpoint.get("new_revision_ids")
                        and not (checkpoint.get("prototype_first") and checkpoint.get("continuation")
                                 and not checkpoint.get("snapshot_due"))
                        and state in ("completed", "waiting_input")):
                    from .knowledge_prototype_review import save_prototypes
                    self._timed("checkpoint_ms", save_prototypes, self.service, s, actor, run, checkpoint,
                                checkpoint["covered_version"], _step)
                if checkpoint.get("release_id") and not checkpoint.get("prototype_first"):
                    checkpoint["pending_snapshot"] = False
                totals = dict(checkpoint.get("totals", {}))
                for name, value in self.metrics.items():
                    totals[name] = totals.get(name, 0) + value
                for step in checkpoint.get("steps", []):
                    if step.get("code") == "GRAPH_SOURCE_PENDING":
                        totals["pending_graph_sources"] = totals.get("pending_graph_sources", 0) + 1
                    if step["state"] == "completed":
                        action = step["action"]
                        totals[action] = totals.get(action, 0) + 1
                    if step["state"] in ("waiting_input", "conflict", "failed"):
                        if step["action"] == "prototype" and step["state"] == "waiting_input":
                            checkpoint["prototype_attention"] = True
                            continue
                        checkpoint["attention"] = True
                if not checkpoint.get("continuation") and state in ("completed", "waiting_input"):
                    from .knowledge_prototype_review import verify_prototypes

                    s.flush()
                    verified = verify_prototypes(self.service, s, actor, run)
                    checkpoint["enrichment_version"] = 1
                    totals.update(verified)
                    checkpoint.pop("prototype_attention", None)
                    if any(v for k, v in verified.items() if k.startswith("remaining_")):
                        if (not checkpoint.get("reference_cursor") and "next_offset" in checkpoint
                                and checkpoint.get("prototype_checked_version") != checkpoint["covered_version"]
                                and not any(step.get("code") == "NO_PROGRESS" for step in checkpoint.get("steps", []))):
                            # A last document write may invalidate a binding.
                            # Recheck the new selection without restarting the sweep.
                            checkpoint.update(prototype_first=True, prototype_only=True)
                            continue_when_idle(s, run, checkpoint)
                        if not checkpoint.get("continuation"):
                            checkpoint["attention"] = True
                checkpoint["totals"] = totals
            return self._completion_result(run, checkpoint)

        return self._checkpoint_change(finish)

    @staticmethod
    def _completion_result(run, checkpoint):
        issues = []
        if checkpoint["state"] in {"conflict", "waiting_input", "failed"} or (
            checkpoint.get("attention") and not checkpoint.get("continuation") and checkpoint["state"] == "completed"
        ):
            steps = checkpoint.get("steps", [])
            code = steps[-1].get("code") if steps and steps[-1]["action"] == "maintenance" else None
            issues.append({"code": code or "VKS_MAINTENANCE_INCOMPLETE"})
        return {"result_refs": [{"kind": "maintenance_run", "id": run.id}], "issues": issues}

    def _apply(self, plan, actor, pid, config, origin, *, aid, selection_hash, view):
        service = self.service
        should_apply = config.mode == "automatic" and "apply_changes" in config.actions
        if not should_apply:
            return self._complete(state="prepared")

        def reserve(s, job, run, principal, policy, checkpoint):
            if not checkpoint.get("reserved_documents"):
                if not _root_budget(s, run, "reserved_documents", policy.limits.max_documents, plan["write_total"]):
                    raise DomainError("VKS_LIMIT_EXCEEDED", "本次因果链文档写入额度已耗尽", 413)
                checkpoint["reserved_documents"] = plan["write_total"]

        self._change(reserve)

        def validate(s):
            _, current_run, principal, _ = self._fence(s)
            if current_run.checkpoint_json.get("reference_writes"):
                from .knowledge_reference_review import validate_reference_plan

                validate_reference_plan(service, s, principal, current_run)
            if view:
                _, _, _, fingerprint = resolve_view_selection(service, s, actor, pid, {"analysis_set_id": aid, **view})
                if fingerprint != selection_hash:
                    raise DomainError("VKS_CHANGESET_STALE", "维护视图的当前匹配范围已变化", 412)

        result = ChangeSetService(service).apply(
            actor,
            pid,
            plan["change_set_id"],
            {
                "plan_fingerprint": plan["plan_fingerprint"],
                "expected_selection_version": plan["base_selection_version"],
                "mode": "atomic",
            },
            "maintenance-apply." + origin["origin_run_id"],
            validate=validate,
        )
        if result["state"] != "applied":
            return self._complete(state="conflict", code="VKS_CHANGESET_STALE")
        applied = [rid for receipt in result["receipts"] for rid in receipt["new_revision_ids"]]

        def record(s, job, run, principal, policy, checkpoint):
            if "current_selection_version" in checkpoint:
                return
            # A graph scan can park this job before the final snapshot.
            # Persist already incurred costs with the apply receipt exactly once.
            totals = dict(checkpoint.get("totals", {}))
            for name, value in self.metrics.items():
                totals[name] = totals.get(name, 0) + value
            checkpoint["totals"] = totals
            if count := checkpoint.get("reference_writes"):
                totals["references_fixed"] = totals.get("references_fixed", 0) + count
                totals["references_pending"] = max(0, totals.get("references_pending", 0) - count)
            checkpoint["new_revision_ids"] = applied
            checkpoint["current_selection_version"] = result["current_selection_version"]
            checkpoint["steps"] = [*checkpoint.get("steps", []), _step("apply_changes")]
            if result["acknowledged_references"]:
                checkpoint["steps"].append(_step("acknowledge_handled_references"))

        self._change(record)
        self.metrics.clear()
        if "save_snapshot" in config.actions and applied:
            from .materials import MaterialService, SaveMaterialVersion

            def snapshot(s, job, run, principal, policy, checkpoint):
                if checkpoint.get("release_id") and checkpoint["release_id"] not in (
                    checkpoint.get("graph_release_id"), checkpoint.get("prototype_release_id"),
                ):
                    return
                release = MaterialService(service).save_workspace_version(
                    principal,
                    pid,
                    # The rule name is already validated. The generated prefix
                    # is outside the length limit for names entered in Studio.
                    SaveMaterialVersion.model_construct(
                        analysis_set_id=aid,
                        name="自动维护 · " + config.name,
                        expected_selection_version=result["current_selection_version"],
                    ),
                    ("maintenance-doc." if checkpoint.get("prototype_release_id") else "maintenance.") + run.id,
                    session=s,
                )
                checkpoint["release_id"] = release["id"]
                checkpoint["steps"] = [*checkpoint.get("steps", []), _step("save_snapshot")]

            from .versioning.checkpoint import workspace_session

            def save_document_version():
                payload = {"analysis_set_id": aid, "expected_selection_version": result["current_selection_version"]}
                with self.reader.db() as reader:
                    _, current_run, principal, _ = self._fence(reader)
                    prefix = "maintenance-doc." if current_run.checkpoint_json.get("prototype_release_id") else "maintenance."
                with workspace_session(service, principal, pid, payload, prefix + current_run.id) as writer:
                    self._change(snapshot, writer)

            self._timed("checkpoint_ms", save_document_version)
        return self._complete(state="completed")

    def _repair_graphs(self, s, job, run, actor, config, checkpoint, *, semantic=None):
        from .graph_effect_quality import repair_workspace
        from .materials import MaterialService, SaveMaterialVersion

        pid, aid = run.project_id, run.analysis_set_id
        analysis = s.get(Analysis, aid, with_for_update=True)
        self.service._version(analysis.selection_version, job.input_json["expected_selection_version"])
        if analysis.state == "frozen" or not _event_access(self.service, s, actor, pid, s.get(KnowledgeOriginEvent, run.event_id)):
            raise _missing()
        from .prototype_retirement import retire

        retire(self.service, s, actor, analysis, run, checkpoint, job, semantic)
        fixed = repair_workspace(self.service, s, actor, pid, aid)
        if fixed:
            release = MaterialService(self.service).save_workspace_version(
                actor, pid, SaveMaterialVersion.model_construct(
                    analysis_set_id=aid, name="自动维护 · 图谱数据变化", expected_selection_version=analysis.selection_version
                ), "graph-repair." + run.id, session=s,
            )
            checkpoint["graph_release_id"] = checkpoint["release_id"] = release["id"]
            checkpoint["steps"] = [*checkpoint.get("steps", []),
                *[_step("repair_graph_effect") for _, count in fixed for _ in range(count)], _step("save_snapshot")]
        checkpoint["graphs_checked"] = True

    def _recover_model_failure(self, error):
        from .ai_gateway import ModelNotSent
        from .knowledge_prototype_review import save_prototypes

        def recover(s, job, run, actor, config, checkpoint):
            if run.rule_id != identity(run.project_id, run.analysis_set_id, actor.id):
                return
            expected = job.input_json["expected_selection_version"]
            analysis = s.get(Analysis, run.analysis_set_id, with_for_update=True)
            self.service._version(analysis.selection_version, expected)
            if analysis.state == "frozen":
                return
            if checkpoint.get("pending_snapshot") and not checkpoint.get("release_id"):
                save_prototypes(self.service, s, actor, run, checkpoint, expected, _step)
            if "reference_ms" in self.metrics:
                totals = dict(checkpoint.get("totals", {}))
                for name in ("reference_ms", "reference_tokens"):
                    totals[name] = totals.get(name, 0) + self.metrics.pop(name, 0)
                checkpoint["totals"] = totals
            # A timeout or a dropped response does not prove non-submission.
            attempt = job.attempt
            if self.last_claim and self.last_claim.startswith("reference."):
                attempt += checkpoint.get("reference_previous_attempts", 0)
            if (self.last_claim and error.retryable and attempt <= 3
                    and isinstance(error, ModelNotSent)):
                checkpoint["retry_item"] = self.last_claim
                checkpoint["retry_input_sha256"] = checkpoint["evaluation_input_sha256"]
                checkpoint["retry_attempt_number"] = job.attempt

        self._change(recover)

    def run(self):
        try:
            with self.reader.db() as s:
                _job, row, actor, config = self._fence(s)
                origin = run_origin(row)
                aid, pid = row.analysis_set_id, row.project_id
                checkpoint = dict(row.checkpoint_json)
                existing = checkpoint.get("change_set_id")
                event = s.get(KnowledgeOriginEvent, row.event_id)
                if event is None or not _event_access(self.service, s, actor, pid, event):
                    raise _missing()
                if checkpoint.get("state"):
                    return self._completion_result(row, checkpoint)
                matches = event_matches_subject(config, event)
            if (checkpoint.get("pending_snapshot") and "snapshot_version" in checkpoint
                    and not existing and not checkpoint.get("retry_item")):
                # A worker stopped after committing an edit but before scheduling its successor.
                # Only close out the recorded edit, never rerun its model call.
                self._change(lambda s, j, r, a, c, state: state.update(prototype_first=True))
                return self._complete(state="completed")
            if not matches:
                return self._complete(state="skipped", code="EVENT_OUTSIDE_RULE_SCOPE")
            scoped = event.inputs_json.get("enrichment")
            if (not scoped and not existing and not checkpoint.get("graphs_checked") and event.kind != "ai_continue"
                    and row.rule_id == identity(pid, aid, actor.id) and not config.scope.view_id):
                from functools import partial

                from .prototype_semantics import review

                self._change(partial(self._repair_graphs, semantic=review(self, pid, aid)))
            if (not scoped and not existing and row.rule_id == identity(pid, aid, actor.id) and not config.scope.view_id
                    and (event.kind != "ai_continue" or event.inputs_json.get("references_first"))):
                from .knowledge_reference_review import review_references

                try:
                    plan, more = self._timed("reference_ms", review_references, self, actor, pid, aid, origin,
                                             event, config, _step)
                except DomainError as error:
                    # No change set was applied. Preserve the failed review and
                    # its receipts, then give independent work a fresh budget.
                    if error.retryable or error.code not in {
                        "VKS_LIMIT_EXCEEDED", "VKS_INVALID_INPUT", "VKS_INVALID_EVIDENCE", "VKS_TARGET_UNAVAILABLE"
                    }:
                        raise
                    self._record_step(_step("match_reference", "waiting_input", code=error.code))
                    self._change(lambda s, j, r, a, c, state: state.update(prototype_first=True))
                    return self._complete(state="waiting_input")
                if plan:
                    return self._apply(plan, actor, pid, config, origin, aid=aid, selection_hash=None, view={})
                if more:
                    return self._complete(state="completed")
            # Start with prototype gaps so a large graph backlog cannot starve them.
            if (not existing and row.rule_id == identity(pid, aid, actor.id)
                    and (event.kind != "ai_continue" or event.inputs_json.get("prototype_first"))
                    and not (event.inputs_json.get("references_first")
                             and checkpoint.get("prototype_checked_version") == _job.input_json["expected_selection_version"])):
                from .knowledge_prototype_review import maintain_prototype

                with self.reader.db() as s:
                    _job, _, _, _ = self._fence(s)
                    version = s.get(Analysis, aid).selection_version
                    self.service._version(version, _job.input_json["expected_selection_version"])
                if self._timed("prototype_ms", maintain_prototype, self, actor, pid, aid, version, _step):
                    self._change(lambda s, j, r, a, c, state: state.update(prototype_first=True))
                    return self._complete(state="completed")
                with self.reader.db() as s:
                    _, current_run, _, _ = self._fence(s)
                    continuing = "prototype_tried" in current_run.checkpoint_json
                if continuing:
                    self._change(lambda s, j, r, a, c, state: state.update(prototype_first=True))
                    return self._complete(state="waiting_input")
                self._timed("checkpoint_ms", lambda: self._checkpoint_change(self._seal_prototypes, sealing=True))
                if (event.inputs_json.get("prototype_only")
                        or event.inputs_json.get("reference_cursor") and not event.inputs_json.get("references_first")):
                    # Never let the borrowed prototype turn consume graph or
                    # document work before the pending reference page returns.
                    return self._complete(state="completed")
            if existing:
                plan = ChangeSetService(self.service).read(actor, pid, existing)
                return self._apply(
                    plan,
                    actor,
                    pid,
                    config,
                    origin,
                    aid=aid,
                    selection_hash=checkpoint["view_fingerprint"],
                    view=checkpoint["view"],
                )
            pid, aid, actor, config, scope, view, view_hash, origin, targets, changed, issues, offset = (
                self._timed("discovery_ms", self._read_context)
            )
            auto = origin["rule_id"] == identity(pid, aid, actor.id)
            if auto:
                self._change(lambda s, j, r, a, c, state: state.update(next_offset=offset, batch_start=self.batch_start, refresh_sources=self.refresh_sources))
                self._record_step(_step("discover"))
                if changed:
                    self._record_step(_step("changed_references"))
            if config.trigger == "referenced_content_changed" and not changed:
                return self._complete(state="skipped", code="NO_CHANGED_REFERENCES")
            if not issues and not auto:
                return self._complete(state="waiting_input", code="NO_VISIBLE_GRAPH_ISSUE")
            decisions = list(self.restored_decisions)
            if self.pending_graph:
                for decision in decisions:
                    self._record_step(_step("assessment", assessment_id=decision["assessment_id"]),
                                      assessment_id=decision["assessment_id"])
                if self.review_budget_exhausted:
                    self._change(lambda s, j, r, a, c, state: state.update(pending_review=True))
            conflicting = False
            if self.local_steps:
                def record_local(s, job, run, principal, policy, state):
                    self.service._version(s.get(Analysis, aid).selection_version, scope["selection_version"])
                    state["steps"] = [*state.get("steps", []), *self.local_steps]
                self._change(record_local)
            for position, issue in enumerate(() if self.local_steps or self.pending_graph else issues):
                try:
                    assessment = self._timed("graph_ms", self._assessment, pid, aid, actor, config, scope, view, origin, issue)
                except ReplyRejected:
                    if not auto:
                        raise
                    self._record_step(_step("reevaluate", "waiting_input", code="MODEL_REPLY_INVALID"))
                    continue
                if auto and self.review_budget_exhausted:
                    # A correction may use the last slot. Resume on the first
                    # unsent phase, even when this was the last question.
                    offset = self.batch_start + position
                    self._change(lambda s, j, r, a, c, state, start=offset:
                                 state.update(next_offset=start, pending_review=True))
                    break
                if assessment and assessment["validity"] == "current":
                    if assessment["answerability"] == "conflicting":
                        conflicting = True
                    if (
                        assessment["origin"] in config.conditions.assessment_origin
                        and assessment["answerability"] == "answerable"
                    ):
                        decisions.append(assessment)
            if conflicting:
                if not auto or not decisions:
                    return self._complete(state="conflict", code="EVIDENCE_CONFLICT")
                self._record_step(_step("reevaluate", "conflict", code="EVIDENCE_CONFLICT"))
            if auto and decisions:
                gaps = {(graph, gap.key): gap.gap_id for _, graph, gap in issues}
                self.assessment_gaps = {
                    d["assessment_id"]: gaps.get((d["subject"]["graph_key"], d["subject"]["gap_key"]))
                    for d in decisions
                }
            plan = None
            if not self.pending_graph or not self.pending_graph["notes"]:
                plan = self._prepare(pid, aid, actor, config, scope, origin, targets, changed, decisions)
            if plan is None and auto and decisions and (not self.pending_graph or self.pending_graph["notes"]):
                from .knowledge_graph_notes import graph_plan

                plan = graph_plan(self, actor, pid, aid, scope, origin, issues, decisions, _markdown_text)
            if self.pending_graph and not plan:
                self._record_step(_step("prepare_document_changes", "waiting_input", code="NO_APPLICABLE_CURRENT_ASSESSMENT"))
            graph_write = plan is not None
            if plan is None and auto and not offset and not self.review_budget_exhausted:
                from .knowledge_document_review import document_plan

                if not event.inputs_json.get("prototype_tried") or event.inputs_json.get("prototype_first"):
                    plan = self._timed("document_ms", document_plan, self, actor, pid, aid, scope, view, origin, _markdown_text, _step)
                if not plan and self._needs_prototype_pass(scope["selection_version"]):
                    # A fresh batch has the full model budget and carries the
                    # previous attempts, even after many document pages.
                    self._change(lambda s, j, r, a, c, state: state.update(prototype_first=True, prototype_only=True))
                    return self._complete(state="completed")
                if not issues and not plan:
                    return self._complete(state="completed")
            if plan is None:
                return self._complete(
                    state="completed" if decisions and not targets else "waiting_input",
                    code="NO_APPLICABLE_CURRENT_ASSESSMENT" if not decisions or targets else None,
                )

            def remember(s, job, row, principal, policy, state):
                if (auto and graph_write and not offset and not state.get("pending_review") and issues
                        and not state.get("graph_remainder") and "after_document" not in state):
                    # A final graph write must not starve the independent document/prototype pass.
                    state["after_document"] = ""
                state["change_set_id"] = plan["change_set_id"]
                state["view_fingerprint"] = view_hash
                state["view"] = view
                state["steps"] = [*state.get("steps", []), _step("prepare_document_changes")]

            self._change(remember)
            return self._apply(plan, actor, pid, config, origin, aid=aid, selection_hash=view_hash, view=view)
        except DomainError as error:
            if error.code == "VKS_DEPENDENCY_UNAVAILABLE":
                self._recover_model_failure(error)
            if error.code in CONFLICT_CODES:
                return self._complete(state="conflict", code=error.code)
            if error.code in WAIT_CODES | {"VKS_LIMIT_EXCEEDED"}:
                return self._complete(state="waiting_input", code=error.code)
            raise
