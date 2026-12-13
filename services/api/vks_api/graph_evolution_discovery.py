"""Compare verified claims with visible graphs and keep explicit review decisions."""

import re
import unicodedata
from collections import defaultdict
from itertools import batched
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, Query, Request
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import undefer

from .business_graph_contracts import GraphDigest, GraphKey
from .graph_evolution import missing, stale
from .graph_evolution_basis import frozen_selection, load_graph_basis
from .graph_evolution_contracts import (
    FactRevisionRef,
    GraphChange,
    GraphEvolutionPreview,
    GraphEvolutionPreviewInput,
    GraphImpactChange,
    GraphScenarioChange,
    Passage,
)
from .graph_evolution_extraction import fact_identity
from .graph_evolution_models import GraphEvolutionChapter, GraphEvolutionDecision, GraphEvolutionFactRevision
from .graph_evolution_projection import normalized, rule_competition
from .graph_evolution_repairs import local_context, unique_passage
from .graph_evolution_runs import GraphScanService, work_rows
from .graph_evolution_scan_contracts import (
    DiscoveryState,
    GraphAssertion,
    GraphDiscovery,
    GraphDiscoveryConflictSource,
    GraphDiscoveryImpactProposal,
    GraphDiscoveryPage,
    GraphDiscoveryProposal,
    GraphDiscoveryQuery,
    GraphDiscoveryScenarioProposal,
    GraphDiscoverySource,
    GraphMatchTarget,
)
from .graph_evolution_schedule import require_review
from .models import Revision
from .prototype_contracts import PrototypeEnvelope
from .reading import chunks
from .service import Actor, DomainError, canonical, sha


def terms(value):
    clean = unicodedata.normalize("NFKC", value.casefold())
    result = set(re.findall(r"[a-z\d]{2,}", clean))
    for span in re.findall(r"[\u3400-\u9fff]+", clean):
        result.update(span[i:i + 2] for i in range(len(span) - 1))
    return result


def fingerprint(assertion):
    return sha(canonical(assertion.model_dump(mode="json", exclude={"start"})))


def passaged(entry, assertion):
    return Passage(
        document_revision_id=entry.document_revision_id, section_revision_id=entry.section_revision_id,
        start=assertion.start, end=assertion.start + len(assertion.quote), quote=assertion.quote,
    )


def competing_assertion(assertion):
    if assertion.subject and assertion.predicate and assertion.value:
        return ("value", fact_identity(assertion)), normalized(assertion.value)
    if claim := rule_competition(assertion.quote):
        return ("rule", assertion.level, assertion.condition, assertion.applicable_time, *claim[0]), claim[1]
    return None


class GraphDiscoveries:
    def __init__(self, runs):
        self.runs = runs
        self.evolution = runs.evolution

    def targets(self, s, actor, pid, run, graph_key=None, *, live=False, readable_graphs=None):
        keys = run.scope["graph_keys"]
        if graph_key:
            if graph_key not in keys:
                raise missing()
            keys = [graph_key]
        selection = None if live else frozen_selection(self.evolution, s, actor, pid, run)
        targets = []
        for key in keys:
            try:
                if live:
                    graph, _, revision = self.evolution._base(s, actor, pid, run.scope["form"]["analysis_set_id"], key)
                else:
                    graph, _, revision = load_graph_basis(self.evolution, s, actor, pid, run, key, selection)
                version = self.evolution._version(graph, revision)
            except DomainError as error:
                if error.status not in (403, 404, 409):
                    raise
                continue
            if readable_graphs is not None:
                readable_graphs[key] = graph
            steps = {row.key: row for row in graph.steps}
            modules = {row.key: row.label for row in graph.modules}
            refs = {ref.key: str(ref.document_revision_id) for ref in graph.evidence}
            for scene in graph.scenarios:
                for step_key in scene.step_keys:
                    step = steps[step_key]
                    context = f"{graph.menu.label} {scene.label} {scene.applicability} {modules[step.module_key]}"
                    targets.append((
                        GraphMatchTarget(
                            graph_key=key, graph_version=version, graph_title=graph.title,
                            scenario_key=scene.key, scenario_label=scene.label, step_key=step.key, step_label=step.label,
                        ), terms(f"{step.action} {step.label}"), terms(context),
                        {refs[key] for key in step.evidence_keys},
                    ))
        return targets

    def _rank(self, targets, assertion, document):
        source = terms(assertion.quote)
        qualifiers = terms(" ".join(filter(None, (assertion.subject, assertion.condition, assertion.object))))
        ranked = []
        for target, step, context, docs in targets:
            local = len(step & source)
            scoped = len(context & (qualifiers or source))
            linked = document.id in docs
            if (local >= 2 and scoped >= 1) or (linked and local >= 1):
                ranked.append((local * 2 + scoped + (3 if linked else 0), target))
        return sorted(ranked, key=lambda item: (-item[0], item[1].graph_key, item[1].scenario_key, item[1].step_key))[:5]

    @staticmethod
    def _visible_entry(visible, entry):
        source = visible.get((entry.section_id, entry.section_revision_id)) if entry else None
        return source is not None and source.document.id == entry.document_revision_id

    @staticmethod
    def _candidates(entry):
        if entry.state == "removed":
            return [(key, True) for key in entry.prior_fact_keys]
        keys = [(key, False) for key in entry.fact_keys]
        if entry.state in ("analyzed", "reused"):
            keys += [(key, True) for key in set(entry.prior_fact_keys) - set(entry.fact_keys)]
        return keys

    def _item(self, s, actor, run, visible, entry, fact, invalid, targets, *, decisions=None):
        source = visible.get((entry.section_id, entry.section_revision_id))
        if source is None:
            return None
        doc, section, release, _ = source
        if doc.id != entry.document_revision_id:
            return None
        assertion = GraphAssertion.model_validate(fact.statement)
        if section.content[assertion.start:assertion.start + len(assertion.quote)] != assertion.quote:
            if invalid and entry.state != "removed":
                return None
            raise DomainError("VKS_INTEGRITY_ERROR", "保存的图谱发现引文与章节不一致", 409)
        identity = (entry.section_id, fact.fact_id)
        mapped = (s.get(GraphEvolutionDecision, (run.project_id, actor.id, *identity))
                  if decisions is None else decisions.get(identity))
        current_decision = mapped if mapped and mapped.fact_digest == fingerprint(assertion) else None
        state, matched, reason = "unassigned", [], None
        if invalid:
            state = "evidence_changed"
        elif current_decision and current_decision.decision["action"] == "ignore":
            state, reason = "ignored", current_decision.decision["reason"]
        elif current_decision and current_decision.decision["action"] == "map":
            saved = current_decision.decision["target"]
            matches = [target for target, *_ in targets if (
                target.graph_key, target.scenario_key, target.step_key, target.graph_version
            ) == (saved["graph_key"], saved["scenario_key"], saved["step_key"], saved["graph_version"])]
            if matches:
                state, matched, reason = "mapped", matches, current_decision.decision["reason"]
        if state == "unassigned":
            ranked = self._rank(targets, assertion, doc)
            matched = [item for _, item in ranked]
            if ranked:
                state = "suggested" if len(ranked) == 1 or ranked[0][0] > ranked[1][0] else "ambiguous"
            elif assertion.level == "requirement":
                state = "verification_needed"
        return GraphDiscovery(
            id=sha(canonical([entry.section_id, fact.digest])), fact_id=fact.fact_id, fact_digest=fact.digest,
            section_id=entry.section_id, release_id=release, document_label=doc.name, section_label=section.name,
            passage=passaged(entry, assertion), assertion=assertion, state=state, targets=matched, reason=reason,
        )

    @staticmethod
    def _previous_sources(run, visible):
        previous = run.scope.get("previous_release") or run.scope.get("previous_commit")
        if not previous:
            return {}
        return {entity: source for (entity, _), source in visible.items() if str(source.scope_id) == previous}

    def _prior_source(self, entry, fact, prior_sources):
        source = prior_sources.get(entry.section_id)
        if source is None or source[1].id == entry.section_revision_id:
            return None
        assertion = GraphAssertion.model_validate(fact.statement)
        chapter = source[1]
        if chapter.content[assertion.start:assertion.start + len(assertion.quote)] != assertion.quote:
            return None
        return GraphEvolutionChapter(
            run_id=entry.run_id, section_id=entry.section_id, section_revision_id=chapter.id,
            document_revision_id=source[0].id, body_sha256=chapter.semantic_content_sha256, state="removed",
        )

    def _discovery(self, s, actor, run, visible, entry, fact, invalid, targets, prior_sources, *, decisions=None):
        if entry.state != "removed" and fact.digest in entry.prior_fact_keys:
            prior = self._prior_source(entry, fact, prior_sources)
            if prior is None:
                return None if invalid else self._item(s, actor, run, visible, entry, fact, False, targets, decisions=decisions)
            chapter = visible.get((entry.section_id, entry.section_revision_id))
            if chapter is not None:
                quote = fact.statement["quote"]
                original = visible[(prior.section_id, prior.section_revision_id)]
                from_passage = unique_passage(original[0], original[1], quote)
                to_passage = unique_passage(chapter[0], chapter[1], quote)
                if from_passage and to_passage and local_context(original[1], from_passage) == local_context(chapter[1], to_passage):
                    return None if invalid else self._item(s, actor, run, visible, entry, fact, False, targets, decisions=decisions)
            entry, invalid = prior, True
        return self._item(s, actor, run, visible, entry, fact, invalid, targets, decisions=decisions)

    def _published_targets(self, s, actor, pid, run, targets):
        selection = frozen_selection(self.evolution, s, actor, pid, run)
        if not selection:
            return {}
        tree, root = selection
        by_graph = {}
        for target, *_ in targets:
            by_graph.setdefault(target.graph_key, {}).setdefault(target.step_key, []).append(target)
        matches = {}
        for graph_key, steps in by_graph.items():
            if not (ref := tree.find(pid, root, "graphs", graph_key)):
                continue
            snapshot = self.evolution._snapshot(s, tree.record(ref))
            if not snapshot:
                continue
            for link in snapshot.fact_targets:
                neighbors = steps.get(link.element_key, ()) if link.element_kind == "step" else ()
                if neighbors:
                    selected = matches.setdefault((link.fact.section_id, link.fact.digest), {})
                    for target in neighbors:
                        selected[target.graph_key, target.scenario_key, target.step_key] = target
        return matches

    def _discovery_batches(self, s, actor, run, visible, prior_sources, after):
        after_section, _, after_digest = (after or "").partition(":")
        query = work_rows(s, run.id).order_by(GraphEvolutionChapter.section_id)
        if after_section:
            query = query.where(GraphEvolutionChapter.section_id >= after_section)
        entries = (entry for entry in s.scalars(query).yield_per(32) if self._visible_entry(visible, entry))
        for group in batched(entries, 32):
            rows = [(entry, {digest: invalid for digest, invalid in self._candidates(entry)
                             if entry.section_id != after_section or digest > after_digest}) for entry in group]
            rows = [(entry, candidates) for entry, candidates in rows if candidates]
            facts = {}
            for batch in chunks({digest for _, candidates in rows for digest in candidates}):
                facts.update((fact.digest, fact) for fact in s.scalars(select(GraphEvolutionFactRevision).where(
                    GraphEvolutionFactRevision.project_id == run.project_id, GraphEvolutionFactRevision.digest.in_(batch),
                )))
            if not facts:
                continue
            decisions = {(row.section_id, row.fact_id): row for row in s.scalars(select(GraphEvolutionDecision).where(
                GraphEvolutionDecision.project_id == run.project_id, GraphEvolutionDecision.actor_id == actor.id,
                GraphEvolutionDecision.section_id.in_([entry.section_id for entry, _ in rows]),
            ))}
            chapters = {entry.section_revision_id: visible[(entry.section_id, entry.section_revision_id)].chapter
                        for entry, _ in rows}
            for entry, candidates in rows:
                if set(candidates).intersection(entry.prior_fact_keys) and (prior := prior_sources.get(entry.section_id)):
                    chapters[prior.chapter.id] = prior.chapter
            self.runs.graphs.reading.preload_document_bodies(s, chapters.values())
            inline = [chapter.id for chapter in chapters.values() if not chapter.external_content_hash]
            if inline:
                s.scalars(select(Revision).where(Revision.id.in_(inline))
                          .options(undefer(Revision.inline_content))).all()
            yield rows, facts, decisions

    def list(self, actor, pid, identity, after, limit, state):
        with self.runs.graphs.reading.db() as s:
            run = self.runs.row(s, actor, pid, identity)
            visible = self.runs._visible_manifest(s, actor, pid, run)
            prior_sources = self._previous_sources(run, visible)
            targets = self.targets(s, actor, pid, run)
            if state == "conflict":
                return self.conflicts(s, actor, run, visible, prior_sources, targets, after, limit)
            items = []
            published = None
            for rows, facts, decisions in self._discovery_batches(s, actor, run, visible, prior_sources, after):
                for entry, candidates in rows:
                    for digest in sorted(candidates.keys() & facts.keys()):
                        item = self._discovery(s, actor, run, visible, entry, facts[digest], candidates[digest], targets,
                                               prior_sources, decisions=decisions)
                        if item is None or (state and item.state != state):
                            continue
                        if len(items) == limit:
                            last = items[-1]
                            return GraphDiscoveryPage(items=items, next_cursor=f"{last.section_id}:{last.fact_digest}")
                        if item.state == "evidence_changed":
                            if published is None:
                                published = self._published_targets(s, actor, pid, run, targets)
                            item.targets = list(published.get((item.section_id, item.fact_digest), {}).values())
                        items.append(item)
            return GraphDiscoveryPage(items=items)

    def conflicts(self, s, actor, run, visible, prior_sources, targets, after, limit, *, focus=None):
        entries = defaultdict(list)
        candidates = work_rows(s, run.id).where(GraphEvolutionChapter.state.in_(("analyzed", "reused", "limited")))
        for entry in s.scalars(candidates).yield_per(64):
            if self._visible_entry(visible, entry):
                for digest in entry.fact_keys:
                    entries[digest].append(entry)
        alternatives = defaultdict(list)
        for batch in chunks(entries):
            rows = select(GraphEvolutionFactRevision).where(
                GraphEvolutionFactRevision.project_id == run.project_id, GraphEvolutionFactRevision.digest.in_(batch),
            )
            for fact in s.scalars(rows):
                if (claim := competing_assertion(GraphAssertion.model_validate(fact.statement))) and (
                    focus is None or claim[0] == focus
                ):
                    alternatives[claim[0]].append((claim[1], fact))

        ordered = {}
        for facts in alternatives.values():
            if len({value for value, _ in facts}) < 2:
                continue
            verified = []
            for value, fact in facts:
                for entry in entries[fact.digest]:
                    item = self._discovery(s, actor, run, visible, entry, fact, False, targets, prior_sources)
                    if item is not None and item.state not in {"ignored", "evidence_changed"}:
                        verified.append((value, item))
            verified.sort(key=lambda row: (str(row[1].section_id), row[1].fact_digest))
            if len({value for value, _ in verified}) < 2:
                continue
            by_value = defaultdict(list)
            for value, item in verified:
                by_value[value].append(item)
            for value, item in verified:
                cursor = f"{item.section_id}:{item.fact_digest}"
                if after and cursor <= after:
                    continue
                other = (peer for different, items in by_value.items() if different != value for peer in items)
                sources = [GraphDiscoveryConflictSource(
                    **peer.model_dump(include={"section_id", "fact_digest", "release_id", "document_label", "section_label", "passage"}),
                    condition=peer.assertion.condition, applicable_time=peer.assertion.applicable_time,
                ) for peer in next(batched(other, 5), ())]
                ordered[cursor] = item.model_copy(update={"state": "conflict", "conflicting_sources": sources})
        cursors = sorted(ordered)
        return GraphDiscoveryPage(items=[ordered[cursor] for cursor in cursors[:limit]],
                                  next_cursor=cursors[limit - 1] if len(cursors) > limit else None)

    def source(self, actor, pid, identity, section_id, digest):
        with self.runs.graphs.reading.db() as s:
            run = self.runs.row(s, actor, pid, identity)
            visible = self.runs._visible_manifest(s, actor, pid, run)
            entry = s.get(GraphEvolutionChapter, (run.id, str(section_id)))
            if not self._visible_entry(visible, entry):
                raise missing()
            candidates = dict(self._candidates(entry))
            if digest not in candidates:
                raise missing()
            fact = s.get(GraphEvolutionFactRevision, (pid, digest))
            item = self._discovery(s, actor, run, visible, entry, fact, candidates[digest], [],
                                   self._previous_sources(run, visible)) if fact else None
            if not item:
                raise missing()
            passage = item.passage
            document, chapter, release, commit = visible[str(section_id), str(passage.section_revision_id)]
            offset = max(0, passage.start - 5000)
            return GraphDiscoverySource(
                document_label=document.name, section_label=chapter.name, release_id=release, commit_id=commit,
                passage=passage, text=chapter.content[offset:passage.end + 5000], offset=offset,
            )

    def decision(self, actor, pid, identity, form):
        with self.evolution.authoring.generator._write_session(pid) as s:
            run = self.runs.row(s, actor, pid, identity)
            require_review(s, run)
            visible = self.runs._visible_manifest(s, actor, pid, run)
            entry = s.get(GraphEvolutionChapter, (run.id, str(form.section_id)))
            fact = s.get(GraphEvolutionFactRevision, (pid, form.fact_digest))
            if not entry or not fact or fact.digest not in entry.fact_keys:
                raise missing()
            item = self._item(s, actor, run, visible, entry, fact, False, [])
            if not item:
                raise missing()
            target = None
            if form.target is not None:
                choices = self.targets(s, actor, pid, run, form.target.graph_key)
                target = next((option for option, *_ in choices if (
                    option.scenario_key, option.step_key
                ) == (form.target.scenario_key, form.target.step_key)), None)
                if target is None or target.graph_version != form.target.graph_version:
                    raise stale()
                graph, _, revision = self.evolution._base(s, actor, pid, run.scope["form"]["analysis_set_id"], target.graph_key)
                if self.evolution._version(graph, revision) != target.graph_version:
                    raise DomainError("VKS_VERSION_CONFLICT", "图谱已更新，请在项目发现中重新分析后再确认步骤", 412)
            key = (pid, actor.id, entry.section_id, fact.fact_id)
            row = s.get(GraphEvolutionDecision, key)
            if form.action == "reset":
                if row is not None:
                    s.delete(row)
            else:
                record = {"action": form.action, "reason": form.reason,
                          "target": target.model_dump(mode="json") if target else None}
                digest = fingerprint(item.assertion)
                if row is None:
                    row = GraphEvolutionDecision(project_id=pid, actor_id=actor.id, section_id=entry.section_id,
                                                 fact_id=fact.fact_id, fact_digest=digest, decision=record)
                    s.add(row)
                else:
                    row.decision, row.fact_digest = record, digest
            self.evolution.service.audit(s, actor, pid, f"graph.discovery.{form.action}", item.id)
            s.flush()
            return self._item(s, actor, run, visible, entry, fact, False, self.targets(s, actor, pid, run))

    def _read_proof(self, s, actor, pid, identity, form):
        run = self.runs.row(s, actor, pid, identity)
        require_review(s, run)
        entry = s.get(GraphEvolutionChapter, (run.id, str(form.section_id)))
        fact = s.get(GraphEvolutionFactRevision, (pid, form.fact_digest))
        if not entry or not fact or fact.digest not in entry.fact_keys:
            raise missing()
        visible = self.runs._visible_manifest(s, actor, pid, run)
        if not self._visible_entry(visible, entry):
            raise missing()
        item = self._discovery(s, actor, run, visible, entry, fact, False, [], self._previous_sources(run, visible))
        if not item:
            raise missing()
        if item.state == "evidence_changed":
            raise DomainError("VKS_STATE_CONFLICT", "请先重新核对已经变化的依据", 409)
        proof = FactRevisionRef(id=fact.fact_id, digest=fact.digest, section_id=entry.section_id)
        _, _, selected = self.evolution._release(s, actor, pid, form.target_release_id)
        section_id = selected.get(entry.section_id)
        if not section_id:
            raise DomainError("VKS_INVALID_SCOPE", "目标保存版未包含此章节，请先保存包含该资料的版本", 422)
        scope = self.runs.choices(s, actor, pid, run)
        old = self.evolution._rows(s, actor, pid, scope, {entry.document_revision_id})
        document_id = selected.get(old[0][0].id) if old else None
        current = list(self.evolution._sources(s, actor, pid, selected, {section_id, document_id} - {None}))
        if len(current) != 1 or current[0][1].id != entry.section_id:
            raise DomainError("VKS_INVALID_SCOPE", "目标保存版未包含此引文的原始文档", 422)
        document, _, section = current[0]
        passage = item.passage
        offset = passage.start
        if section.id != str(passage.section_revision_id):
            offset = section.content.find(passage.quote)
            if offset < 0 or section.content.find(passage.quote, offset + 1) >= 0:
                raise DomainError("VKS_INVALID_EVIDENCE", "目标版本无法唯一定位原句，请重新选取依据", 422)
        source = Passage(document_revision_id=document.id, section_revision_id=section.id, quote=passage.quote,
                         start=offset, end=offset + len(passage.quote))
        return run, item, source, proof, visible

    def _mapped_step(self, s, actor, pid, run, proof, assertion):
        mapped = s.get(GraphEvolutionDecision, (pid, actor.id, str(proof.section_id), proof.id))
        if not mapped or mapped.decision["action"] != "map" or mapped.fact_digest != fingerprint(assertion):
            raise DomainError("VKS_STATE_CONFLICT", "请先确认发现所对应的图谱步骤", 409)
        graph = GraphMatchTarget.model_validate(mapped.decision["target"])
        choices = self.targets(s, actor, pid, run, graph.graph_key)
        if not any((target.scenario_key, target.step_key, target.graph_version) ==
                   (graph.scenario_key, graph.step_key, graph.graph_version) for target, *_ in choices):
            raise stale()
        return graph

    def proposal(self, actor, pid, identity, form, key):
        expected_graph_version = None
        with self.runs.graphs.reading.db() as s:
            run, item, source, proof, visible = self._read_proof(s, actor, pid, identity, form)
            if isinstance(form, GraphDiscoveryProposal) and form.kind == "rule" and (
                claim := competing_assertion(item.assertion)
            ):
                unresolved = self.conflicts(s, actor, run, visible, self._previous_sources(run, visible), [], None, 1,
                                            focus=claim[0])
                if unresolved.items:
                    raise DomainError("VKS_STATE_CONFLICT", "同一适用范围存在冲突依据，请在项目发现中核对冲突后，前往节点预览所选依据", 409)
            if isinstance(form, GraphDiscoveryScenarioProposal):
                if item.state in ("ignored", "evidence_changed"):
                    raise DomainError("VKS_STATE_CONFLICT", "请先恢复发现或重新核对变化的依据", 409)
                graph_key = form.graph_key
                change = GraphScenarioChange(kind="scenario", menu=form.menu, scene=form.scene, source=source)
            else:
                graph = self._mapped_step(s, actor, pid, run, proof, item.assertion)
                graph_key = graph.graph_key
                expected_graph_version = graph.graph_version
                step = {"step_key": graph.step_key, "scenario_key": graph.scenario_key, "source": source}
                if isinstance(form, GraphDiscoveryImpactProposal):
                    change = GraphImpactChange(kind="impact", impact=form.impact, **step)
                else:
                    args = form.model_dump(exclude={"section_id", "fact_digest", "target_release_id"})
                    try:
                        change = GraphChange(**args, **step)
                    except ValidationError:
                        raise DomainError("VKS_INVALID_INPUT", "请填写拟更新的图谱字段", 422) from None
            payload = GraphEvolutionPreviewInput(
                analysis_set_id=run.scope["form"]["analysis_set_id"], target_release_id=form.target_release_id,
                graph_key=graph_key, changes=[change],
            )
        return self.evolution.create(
            actor, pid, payload, key, fact=proof, expected_graph_version=expected_graph_version,
            origin_run_id=run.id if run.scope.get("automatic") else None,
        )


def install_graph_discoveries(app, evolution, actor, envelope, prefix):
    discoveries = GraphDiscoveries(GraphScanService(evolution))
    Principal = Annotated[Actor, Depends(actor)]
    Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=90)]
    endpoint = prefix + "/runs/{run_id}/discoveries"

    @app.get(endpoint, response_model=PrototypeEnvelope[GraphDiscoveryPage])
    def graph_discoveries(
        pid: UUID, run_id: UUID, request: Request, a: Principal,
        after: Annotated[str | None, Query(pattern=r"^[0-9a-f-]{36}:[0-9a-f]{64}$")] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 30, state: DiscoveryState | None = None,
    ):
        return envelope(request, discoveries.list(a, str(pid), run_id, after, limit, state))

    @app.get(endpoint + "/{section_id}/{fact_digest}/source", response_model=PrototypeEnvelope[GraphDiscoverySource])
    def graph_discovery_source(
        pid: UUID, run_id: UUID, section_id: UUID, fact_digest: GraphDigest, request: Request, a: Principal,
    ):
        return envelope(request, discoveries.source(a, str(pid), run_id, section_id, fact_digest))

    @app.patch(endpoint + "/decisions", response_model=PrototypeEnvelope[GraphDiscovery])
    def set_graph_discovery_decision(pid: UUID, run_id: UUID, form: GraphDiscoveryQuery, request: Request, a: Principal):
        return envelope(request, discoveries.decision(a, str(pid), run_id, form))

    @app.get(endpoint + "/targets/{graph_key}", response_model=PrototypeEnvelope[list[GraphMatchTarget]])
    def graph_discovery_targets(pid: UUID, run_id: UUID, graph_key: GraphKey, request: Request, a: Principal):
        with evolution.graphs.reading.db() as s:
            run = discoveries.runs.row(s, a, str(pid), run_id)
            if run.actor_id != a.id:
                discoveries.runs._visible_manifest(s, a, str(pid), run)
            return envelope(request, [target for target, *_ in discoveries.targets(s, a, str(pid), run, graph_key)])

    @app.post(endpoint + "/proposal", response_model=PrototypeEnvelope[GraphEvolutionPreview], status_code=201)
    def propose_from_graph_discovery(
        pid: UUID, run_id: UUID, form: GraphDiscoveryProposal, key: Key, request: Request, a: Principal,
    ):
        return envelope(request, discoveries.proposal(a, str(pid), run_id, form, key))

    @app.post(endpoint + "/scenario", response_model=PrototypeEnvelope[GraphEvolutionPreview], status_code=201)
    def propose_scenario_from_graph_discovery(
        pid: UUID, run_id: UUID, form: GraphDiscoveryScenarioProposal, key: Key, request: Request, a: Principal,
    ):
        return envelope(request, discoveries.proposal(a, str(pid), run_id, form, key))

    @app.post(endpoint + "/impact", response_model=PrototypeEnvelope[GraphEvolutionPreview], status_code=201)
    def propose_impact_from_graph_discovery(
        pid: UUID, run_id: UUID, form: GraphDiscoveryImpactProposal, key: Key, request: Request, a: Principal,
    ):
        return envelope(request, discoveries.proposal(a, str(pid), run_id, form, key))
