"""Read-only, release-bound projection of the local business graph pilot."""

import json
import logging
import os
from collections import defaultdict
from contextlib import ExitStack, nullcontext
from functools import cache, partial
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from fastapi import BackgroundTasks, Depends, Query, Request
from pydantic import Field, TypeAdapter, ValidationError
from sqlalchemy import select

from packages.private_files import read_private_file

from .business_graph_contracts import (
    BusinessGraphInput,
    GraphDataObject,
    GraphDigest,
    GraphDirectory,
    GraphEntryResult,
    GraphEvidence,
    GraphEvidenceInput,
    GraphGapComparison,
    GraphGapOverview,
    GraphGapState,
    GraphImpactSidecar,
    GraphKey,
    GraphMenu,
    GraphNodeResult,
    GraphPagePosition,
    GraphScenarioResult,
    GraphScenarioSummary,
    GraphSummary,
    GraphVersions,
    GraphVersionSummary,
    WorkspaceGraphMenus,
    indexed,
    walk,
)
from .graph_read_facts import read_facts
from .models import Analysis, Release, Revision, document_structure
from .owner_snapshot import graph_snapshot as graph_read_snapshot
from .prototype_contracts import PrototypeEnvelope
from .prototype_previews import PrototypePreviews
from .service import Actor, DomainError, canonical, sha

MAX_GRAPH_BYTES = 1_048_576
# A stored revision includes graph content and its inputs, and may include a legacy fallback.
MAX_GRAPH_ARCHIVE_BYTES = 4 * MAX_GRAPH_BYTES + 4_096
FRAME_PATH = TypeAdapter(Annotated[list[Annotated[str, Field(min_length=1, max_length=160)]], Field(max_length=8)])
LOG = logging.getLogger(__name__)


def graph_snapshot(s, actor, pid, aid, service=None):
    """Opaque comparison token for the same editor's workspace reads."""
    from .versioning.graphs import graph_read_root

    root = graph_read_root(s, pid, None, aid)
    if not root:
        return None
    grants = [service._can(s, actor, pid, scope) for scope in (
        "knowledge:read", "knowledge:edit", "source:read", "trace:read",
    )] if service else []
    return sha(canonical([actor.id, pid, aid, root, grants]))


def missing():
    return DomainError("VKS_NOT_FOUND", "当前保存版本未找到可读取的业务图谱", 404)


def unique_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate JSON members")
    return value


def load_graph_file(path, model, *, preview=False, archive=False):
    try:
        limit = MAX_GRAPH_ARCHIVE_BYTES if archive else MAX_GRAPH_BYTES
        raw = read_private_file(path, path.lstat().st_size if preview else limit)
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
        # json.loads accepts lone escaped surrogates and non-JSON numbers.
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return model.model_validate(value)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        LOG.warning("业务图谱配置不可读取或格式无效")
        return None


def load_saved_graph(directory, pid, release, graph_key=None):
    release_key = str(UUID(release.id))
    graph = (
        load_graph_file(directory / "releases" / release_key / f"{graph_key}.json", BusinessGraphInput)
        if graph_key else None
    )
    if graph is None:
        graph = load_graph_file(directory / f"{release_key}.json", BusinessGraphInput)
        if graph is not None and graph_key is not None and graph.graph_key != graph_key:
            return None
    if graph is None:
        return None
    if (
        str(graph.project_id) != pid
        or str(graph.release_id) != release.id
        or graph.manifest_sha256 != release.manifest_sha256
        or (graph_key is not None and graph.graph_key != graph_key)
    ):
        LOG.warning("业务图谱试点资料与保存版本不一致")
        return None
    return graph


def load_impact_sidecar(directory, pid, release, graph_key):
    if graph_key is None:
        return None
    release_key = str(UUID(release.id))
    record = load_graph_file(directory / "impacts" / release_key / f"{graph_key}.json", GraphImpactSidecar)
    if record and (
        str(record.project_id) != pid
        or str(record.release_id) != release.id
        or record.manifest_sha256 != release.manifest_sha256
        or record.graph_key != graph_key
    ):
        LOG.warning("业务图谱影响关系与保存版本不一致")
        return None
    return record


def graph_source_sha256(graph):
    return sha(canonical(graph.model_dump(mode="json", exclude={"impacts"})))


def add_impact_sidecar(graph, sidecar):
    if not sidecar or sidecar.source_graph_sha256 != graph_source_sha256(graph):
        return graph
    data = graph.model_dump()
    for key in ("impacts", "evidence", "gaps"):
        data[key].extend(getattr(sidecar, key))
    try:
        return BusinessGraphInput.model_validate(data)
    except ValidationError:
        LOG.warning("业务图谱影响关系引用无效")
        return graph


def can_read_impact_target(impact, target_projection):
    return bool(target_projection and target_projection.graph.menu.label == impact.target_label and any(
        scene.key == impact.target_scenario_key for scene in target_projection.scenarios()
    ))


def gap_identity(gap):
    return (gap.target_key, gap.question, gap.missing_evidence)


def graph_gap_key(graph_key, gap):
    return sha(canonical([graph_key, *gap_identity(gap)]))


def gap_tracking_id(graph_key, gap):
    # Scope edits change the verification key while preserving the tracked question.
    return sha(canonical([graph_key, gap.target_key, gap.question]))


def supplement_refs(record):
    return [GraphEvidenceInput.model_validate(ref) for judgment in record.get("gap_judgments", {}).values()
            for ref in judgment.get("supplements", ())]


def review_evidence(graphs, s, actor, pid, choices, record, evidence, *, changed=None):
    from .graph_review_sources import resolve_review_refs

    refs = supplement_refs(record)
    if not refs:
        return evidence
    return evidence | resolve_review_refs(
        graphs, s, actor, pid, choices, refs, changed=changed,
    )


def stale_gap_inputs(record, gap, evidence, current_ids):
    from .graph_proofs import proof_keys, proof_map

    judgment = record.get("gap_judgments", {}).get(gap.key)
    keys = judgment["inputs"] if judgment else proof_keys(proof_map(record).get(gap.key))
    if judgment:
        from .graph_review_sources import anchor_key

        pins = {ref["key"] for ref in judgment.get("supplements", ())}
        keys = [k for k in keys if anchor_key(gap.key, k) not in pins]
    return all(k in evidence for k in keys) and any(
        str(rid) not in current_ids for k in keys
        for rid in (evidence[k].document_revision_id, evidence[k].section_revision_id)
    )


def selected_gap_status(record, gap, evidence, *, frozen):
    from .graph_proofs import answers_supported, proof_keys, visible_proof

    judgment = record.get("gap_judgments", {}).get(gap.key)
    if judgment:
        if not visible_proof(judgment["inputs"], evidence):
            return "未补资料"
        if frozen and judgment["answerability"] in ("answerable", "insufficient") and record.get("gap_statuses", {}).get(gap.key) == "待验证":
            return "待验证"
        if judgment.get("supplements") and judgment["answerability"] == "answerable":
            return "已核实" if judgment["quotes"] and answers_supported(judgment["quotes"]) else "待验证"
        if judgment["answerability"] != "answerable":
            return "待补资料" if judgment["answerability"] == "insufficient" else "待验证"
    proof = record.get("gap_proof_sets", {}).get(gap.key) or record.get("auto_resolved_gaps", {}).get(gap.key)
    if proof:
        if not visible_proof(proof, evidence):
            return gap.status
        if frozen and gap.key in record.get("gap_statuses", {}):
            return record["gap_statuses"][gap.key]

        # A legacy match may consist entirely of a question or a request.
        # Re-evaluate the visible quotation without rewriting the saved decision.
        claims = judgment["quotes"] if judgment else [evidence[key].claim for key in proof_keys(proof)]
        if not frozen and not judgment:
            from .graph_gap_verification import legacy_answer_supported

            if not legacy_answer_supported(getattr(gap, "question", ""), claims):
                return "待验证"
        if not answers_supported(claims):
            return "待验证"
        return "已核实"
    if frozen and gap.key in record.get("gap_statuses", {}):
        return record["gap_statuses"][gap.key]
    if not record.get("gap_reviews", {}).get(gap.key) and record.get("gap_materials", {}).get(gap.key, {}).get("evidence"):
        return "待验证"
    reason = record.get("gap_reviews", {}).get(gap.key)
    if reason == "proof_changed":
        return "待验证"
    if gap.status == "未补资料" and reason:
        return "待补资料"
    return gap.status


class BusinessGraphProjection:
    def __init__(self, graph, evidence):
        self.graph = graph
        self.evidence = evidence
        self.steps = indexed(graph.steps)
        self.transitions = indexed(graph.transitions)
        self.modules = indexed(graph.modules)
        self.objects = indexed(graph.data_objects)

    def supported(self, record):
        # A curated summary can depend on multiple documents. Partial
        # visibility must not make the combined summary discoverable.
        return all(key in self.evidence for key in record.evidence_keys)

    def gap_evidence(self, evidence=None, *, by_chapter=True):
        evidence = self.evidence if evidence is None else evidence
        sources = defaultdict(dict)
        for gap in self.graph.gaps:
            if self.supported(gap):
                visible = sources[graph_gap_key(self.graph.graph_key, gap)]
                for key in gap.evidence_keys:
                    row = evidence[key]
                    identity = (row.document_revision_id, row.section_revision_id) if by_chapter else key
                    visible.setdefault(identity, row)
        return {key: list(rows.values()) for key, rows in sources.items()}

    def scenarios(self):
        return [
            self.graph.shown(scene) if isinstance(self.graph, BusinessGraphInput) else scene
            for scene in self.graph.scenarios
            if self.supported(scene) and self.supported(self.steps[scene.start_step])
        ]

    def _display_impact(self, scene, row):
        from .business_graph_contracts import DisplayImpact

        text = getattr(self.graph, "lettering", {}).get(scene.key, {}).get("!" + row.key)
        values = row.model_dump()
        if text:
            values.update(label=text.label or row.label, display_note=text.action)
        return DisplayImpact(**values)

    def _display_effect(self, scene, row):
        from .business_graph_contracts import DisplayEffect

        text = getattr(self.graph, "lettering", {}).get(scene.key, {}).get("#" + row.key)
        return DisplayEffect(**row.model_dump(), display_label=text.label if text else None,
                             display_note=text.action if text else None)

    def scenario(self, scene, resolve_prototype, resolve_impact=None, *, gaps_only=False, canvas=False, node=None, details=False, part=None):
        visible_steps = {key for key in scene.step_keys if self.supported(self.steps[key])}
        adjacency = defaultdict(set)
        edges = []
        for key in scene.transition_keys:
            edge = self.transitions[key]
            if edge.from_step in visible_steps and edge.to_step in visible_steps and self.supported(edge):
                adjacency[edge.from_step].add(edge.to_step)
                edges.append(edge)
        # A visible node beyond a hidden dependency is not an impact of this
        # scenario unless a separate visible path reaches it.
        reached = walk(scene.start_step, adjacency)
        from .graph_effect_quality import visible_effects

        if node is not None:
            if node not in reached:
                raise missing()
            step = self.graph.shown(scene, self.steps[node])
            writes = [] if details else [row for row in visible_effects(self, scene, reached) if row.step_key == node]
            return GraphNodeResult(
                effects=writes,
                data_objects=[self._object(key) for key in dict.fromkeys(row.object_key for row in writes)],
                has_details=bool(step.knowledge) or len(step.action) > 121,
                # Only the canvas uses a truncated action. Keep knowledge lazy on the selected node.
                step=step if details else step.model_copy(update={"knowledge": []}),
                module=(self.modules[step.module_key].model_copy(update={"prototype_refs": []}) if details
                        else self._module(step.module_key, resolve_prototype)),
                evidence=[self.evidence[key] for key in dict.fromkeys(step.evidence_keys)],
            )
        steps = [self.steps[key] for key in scene.step_keys if key in reached]
        edges = [edge for edge in edges if edge.from_step in reached]
        effects = [] if canvas else (
            [row for row in self.graph.effects if row.step_key in reached and self.supported(row)]
            if gaps_only else list(visible_effects(self, scene, reached))
        )
        effect_keys = {row.key for row in effects}
        gap_targets = {gap.target_key for gap in self.graph.gaps} if part == "gaps" else set()
        impacts = [] if canvas else [
            row for row in self.graph.impacts
            if (part != "gaps" or row.key in gap_targets)
            and resolve_impact and row.scenario_key == scene.key and row.source_step_key in reached
            and set(row.source_effect_keys) <= effect_keys and self.supported(row) and resolve_impact(row)
        ]
        module_keys = dict.fromkeys(step.module_key for step in steps)
        object_keys = dict.fromkeys(effect.object_key for effect in effects)
        visible_keys = (
            reached
            | module_keys.keys()
            | object_keys.keys()
            | {self.graph.graph_key, scene.key}
            | {row.key for row in edges}
            | effect_keys
            | {row.key for row in impacts}
        )
        gaps = [] if canvas or part == "related" else [GraphGapState(key=graph_gap_key(self.graph.graph_key, gap), target_key=gap.target_key,
                              question=gap.question, missing_evidence=gap.missing_evidence,
                              progress_note=getattr(gap, "progress_note", None))
                for gap in self.graph.gaps if gap.target_key in visible_keys and self.supported(gap)]
        if gaps_only:
            return gaps
        steps = [self.graph.shown(scene, step) for step in steps]
        source_keys = set()
        if part == "related":
            source_keys = {key for row in (*edges, *effects, *impacts) for key in row.evidence_keys}
        elif not canvas and not part:
            source_keys = {key for row in (scene, *steps, *edges, *effects, *impacts) for key in row.evidence_keys}
        forward = {(edge.from_step, edge.to_step) for edge in edges if edge.kind not in ("check", "retry")}
        main_path = [scene.start_step]
        for target in scene.main_path[1:]:
            if (main_path[-1], target) not in forward:
                break
            main_path.append(target)
        return GraphScenarioResult(
            key=scene.key,
            label=self.graph.shown(scene).label,
            applicability=scene.applicability,
            start_step=scene.start_step,
            terminal_steps=[key for key in scene.terminal_steps if key in reached],
            main_path=main_path,
            modules=[] if part else [self.modules[key].model_copy(update={"prototype_refs": []}) if canvas
                                     else self._module(key, resolve_prototype) for key in module_keys],
            steps=[] if part else [self._brief(step) for step in steps] if canvas else steps,
            transitions=[] if part else edges,
            data_objects=[] if part == "gaps" else [self._object(key) for key in object_keys],
            effects=[] if part == "gaps" else effects,
            impacts=[] if part == "gaps" else [self._display_impact(scene, row) for row in impacts],
            evidence=[source for key, source in self.evidence.items() if key in source_keys],
            gaps=gaps,
        )

    @staticmethod
    def _brief(step):
        return step.model_copy(update={"action": step.action[:121], "knowledge": []})

    def _object(self, key):
        obj = self.objects[key]
        return GraphDataObject(
            key=key, label=obj.label, correlation_keys=obj.correlation_keys if self.supported(obj) else []
        )

    def _module(self, key, resolve_prototype):
        module = self.modules[key]
        refs = [resolved for ref in module.prototype_refs if (resolved := resolve_prototype(ref))]
        return module.model_copy(update={"prototype_refs": refs})


def _canvas_files(service, pid, graph_key, scene):
    """Governance and reading overrides can change independently of the workspace."""
    from .graph_editions import folder
    from .graph_governance import path

    stamps = []
    for source in (path(service, pid, graph_key, scene), folder(service, pid, graph_key, scene) / "active.json"):
        try:
            info = source.stat()
        except FileNotFoundError:
            stamps.append(None)
        except OSError:
            return None
        else:
            stamps.append([info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size])
    return stamps


def _graph_read_sequence(service, s, actor, pid):
    from .versioning.models import ProjectCommit, ProjectHead

    if service._can(s, actor, pid, "knowledge:edit"):
        head = s.get(ProjectHead, pid)
        commit = s.get(ProjectCommit, head.head_commit_id) if head else None
        if commit and commit.project_id == pid:
            return commit.sequence
    return None


def _document_entities(s, pid, ids):
    from .reading import lookup_batches

    facts = s.info.get("vks_graph_read_facts")
    missing = set(ids)
    if facts and facts.project == pid:
        if s.info.get("vks_read_only"):
            # Share the exact ownership and digest rows used by _evidence.
            # The original lookup remains authoritative for other entity types.
            from .graph_progress_evidence import live_revisions

            live_revisions(s, pid, missing)
        for rid in missing.intersection(facts.revisions):
            yield rid, facts.revisions[rid].entity_id
            missing.remove(rid)
    for batch in lookup_batches(s, missing):
        yield from s.execute(select(Revision.id, Revision.entity_id).where(
            Revision.project_id == pid, Revision.id.in_(batch),
        ))


class BusinessGraphService:
    def __init__(self, service):
        self.previews = PrototypePreviews(service)
        self.links = self.previews.links
        self.reading = self.previews.reader.reading
        setting = os.getenv("VKS_BUSINESS_GRAPH_DIR")
        self.directory = Path(setting) if setting else service.data_dir / "business-graphs"
        if not self.directory.is_absolute():
            raise ValueError("VKS_BUSINESS_GRAPH_DIR 需要绝对路径")

    def _menu_page(self, s, actor, pid, choices, menu):
        return next(self.previews._html_pages(
            s, actor, pid, choices, package_key=str(menu.package_key), page_ref=menu.page_ref,
        ), None)

    def _evidence(self, s, actor, pid, choices, refs):
        ids = {str(key) for row in refs for key in (row.document_revision_id, row.section_revision_id)}
        facts = s.info.get("vks_graph_read_facts")
        if facts and all(self.links.service._can(s, actor, pid, scope) for scope in ("source:read", "trace:read")):
            from .graph_progress_evidence import live_revisions, project_evidence

            current = live_revisions(s, pid, ids)
            if hasattr(choices, "prefetch"):
                choices.prefetch(row.entity_id for row in current.values())
            selected = {rid: row for rid, row in current.items() if choices.get(row.entity_id) == rid}
            verified = project_evidence(self, s, actor, pid, {ref.key: ref for ref in refs}, selected, facts)
            return {key: row[2] for key, row in verified.items()}
        rows = self.links._rows(
            s, actor, pid, choices, types={"document", "section"}, revision_ids=ids, metadata_only=True,
        )
        return self._project_evidence(s, rows, refs)

    def _project_evidence(self, s, candidates, refs):
        rows = {revision.id: (entity, revision) for entity, revision in candidates
                if document_structure(revision).get("status") != "removed"}
        wanted = defaultdict(set)
        for ref in refs:
            did, rid = str(ref.document_revision_id), str(ref.section_revision_id)
            if did in rows and rid in rows and rows[did][0].type == "document" and rows[rid][0].type == "section":
                wanted[did].add(rid)
        self.links.documents.prefetch_section_members(s, [rows[key] for key in wanted])
        members = {}
        for key, section_ids in wanted.items():
            entity, document = rows[key]
            try:
                members[key] = self.links.documents.section_members(s, entity, document, section_ids)
            except DomainError as error:
                if error.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
                    raise
        visible = {}
        for ref in refs:
            did, rid = str(ref.document_revision_id), str(ref.section_revision_id)
            if rid not in members.get(did, ()):
                continue
            section = rows[rid][1]
            if section.content_sha256 == ref.content_sha256:
                visible[ref.key] = GraphEvidence(
                    key=ref.key,
                    label=section.name,
                    document_label=rows[did][1].name,
                    claim=ref.claim,
                    document_revision_id=ref.document_revision_id,
                    section_revision_id=ref.section_revision_id,
                )
        return visible

    def _selected_graphs(self, s, actor, pid, release_id, aid, *, tree=None):
        from .versioning.graphs import graph_read_root, graph_workspace
        from .versioning.state_tree import StateTree

        tree = tree or StateTree.for_read(self.links.service.objects, s)
        root = graph_read_root(s, pid, release_id, aid)
        facts = s.info.get("vks_graph_read_facts")
        if root and facts and facts.project == pid and s.info.get("vks_read_only"):
            if not tree.read_keys():
                facts.prefetch_tree(self.links.service, s, actor.id, root)
        if not graph_workspace(tree, pid, root):
            return None
        if release_id:
            from .versioning.service import VersionService

            versions = VersionService(self.links.service)
            versions.authorize_read_scope(s, actor, pid, release_id)
            versions._named(s, pid, release_id)
        else:
            self.reading.baseline(s, actor, pid, analysis_set_id=aid, graph=True)
        return tree, root

    def _load_selection(self, s, actor, pid, selection, graph_key, *, entry_target=None, narrow=False):
        from .versioning.graphs import graph_revision

        tree, root = selection
        ref = tree.find(pid, root, "graphs", graph_key) if graph_key else None
        if ref is None:
            return None
        record = tree.record(ref)
        analysis, release = self.reading.baseline(s, actor, pid, release_id=record["release_id"], graph=True)
        stored = graph_revision(self.links.service, s, pid, record)
        choices = None
        if narrow and getattr(release, "graph_read", False):
            # Request only package roots and cited revisions. Binding projections
            # and legacy archives can depend on the full selection.
            from .interactive_targets import package_root_ids, selected_roots

            candidates = [g for g in (stored.graph, getattr(stored, "fallback_graph", None)) if g]
            if not any(ref.binding_id for g in candidates for module in g.modules for ref in module.prototype_refs):
                service = self.links.service
                refs = [*stored.inputs, *(ref for g in candidates for ref in g.evidence)]
                ids = {str(key) for ref in refs for key in (ref.document_revision_id, ref.section_revision_id)}
                entities = set(package_root_ids(service, s, pid))
                entities.update(entity for _, entity in _document_entities(s, pid, ids))
                scoped = release.selections_for(tree, entities)
                from .interactive_targets import prefetch_menu_roots

                prefetch_menu_roots(service, s, pid, [scoped])
                if selected_roots(service, s, pid, scoped, prototype_only=True):
                    choices = scoped
            if choices is None:
                # Bindings may touch siblings outside the graph. This mapping
                # can still enumerate the complete immutable selection.
                choices = release.origin_selections
        if choices is None:
            choices, _ = self.reading.selections(s, analysis, release)

        def menu_page(menu):
            page = self._menu_page(s, actor, pid, choices, menu)
            if not page or entry_target and not self._matches_entry(page, *entry_target):
                return None
            return page

        result = self._project_graph(
            stored, lambda: None, lambda refs: self._evidence(s, actor, pid, choices, refs), menu_page,
        )
        return (analysis, release, choices, *result) if result else None

    def _load(self, s, actor, pid, release_id, graph_key=None, *, entry_target=None, include_impacts=False, pinned=True, narrow=False):
        selection = self._selected_graphs(s, actor, pid, release_id, None) if pinned else None
        if selection:
            return self._load_selection(s, actor, pid, selection, graph_key, entry_target=entry_target, narrow=narrow)
        analysis, release = self.reading.baseline(s, actor, pid, release_id=release_id, graph=True)
        if narrow and getattr(release, "graph_read", False):
            choices = release.origin_selections
        else:
            choices, _ = self.reading.selections(s, analysis, release)
        loaded = self._project_in_release(
            s, actor, pid, release, choices, graph_key, entry_target=entry_target, include_impacts=include_impacts,
        )
        return (analysis, release, choices, *loaded) if loaded else None

    def _project_in_release(self, s, actor, pid, release, choices, graph_key, *, entry_target=None, include_impacts=False, narrow=False):
        from .business_graph_generation import load_generated_graph

        def resolve_page(menu):
            page = self._menu_page(s, actor, pid, choices, menu)
            if page and (entry_target is None or self._matches_entry(page, *entry_target)):
                return page
            return None

        def evidence(refs):
            # Impact targets belong to this same release but can cite different
            # chapters. Reuse the package roots and resolve their own evidence.
            if narrow and getattr(release, "graph_read", False):
                ids = {str(key) for ref in refs for key in (ref.document_revision_id, ref.section_revision_id)}
                entities = {entity for _, entity in _document_entities(s, pid, ids)}
                selected = release.selections_for(release.state_tree, entities)
                return self._evidence(s, actor, pid, selected, refs)
            return self._evidence(s, actor, pid, choices, refs)

        generated = load_generated_graph(self.directory, pid, release, graph_key, session=s, objects=self.links.service.objects)
        return self._project_graph(
            generated,
            lambda: load_saved_graph(self.directory, pid, release, graph_key),
            evidence,
            resolve_page,
            lambda: load_impact_sidecar(self.directory, pid, release, graph_key) if include_impacts else None,
        )

    @staticmethod
    def _project_graph(generated, saved, evidence, page, impact_sidecar=None):
        use_stored = generated is not None and (
            generated.origin in {"authored", "legacy"} or len(evidence(generated.inputs)) == len(generated.inputs)
        )
        if use_stored:
            graph = generated.graph
        elif generated is not None and generated.origin == "legacy_generated":
            graph = generated.fallback_graph
        else:
            graph = saved()
        if graph is None:
            return None
        menu_page = page(graph.menu)
        if not menu_page:
            return None
        if impact_sidecar and (generated is None or generated.origin != "legacy_generated") and (
            not use_stored or generated.origin == "generated"
        ):
            graph = add_impact_sidecar(graph, impact_sidecar())
        projection = BusinessGraphProjection(graph, evidence(graph.evidence))
        if not projection.supported(graph) or not projection.scenarios():
            return None
        return menu_page, projection

    def _active_choices(self, s, actor, pid):
        from .materials import StudioWorkspace

        if not self.links.service._can(s, actor, pid, "knowledge:edit"):
            return {}
        workspace = s.get(StudioWorkspace, pid)
        analysis = s.get(Analysis, workspace.analysis_set_id) if workspace else None
        choices, _ = self.reading.selections(s, analysis, None)
        return choices

    def _active_menu_pages(self, s, actor, pid, package_key):
        choices = self._active_choices(s, actor, pid)
        return {
            page.page["page_ref"]: page
            for page in self.previews._html_pages(s, actor, pid, choices, package_key=package_key)
        }

    def _registry(self, pid):
        registry = load_graph_file(self.directory / "projects" / f"{UUID(pid)}.json", WorkspaceGraphMenus)
        return registry.menus if registry and str(registry.project_id) == pid else []

    @staticmethod
    def _menu_in_scope(row, release, pages, references, stored_graph, current_page):
        if row.menu.page_ref in references:
            return row.menu
        if not release:
            return None
        if str(row.source_release_id) == release.id and row.source_page_ref:
            if row.source_page_ref in references:
                return row.menu.model_copy(update={"page_ref": row.source_page_ref})
            return None
        stored = stored_graph()
        if stored and stored.menu.package_key == row.menu.package_key and stored.menu.page_ref in references:
            return row.menu.model_copy(update={"page_ref": stored.menu.page_ref})
        current = current_page()
        if current:
            same_slot = [
                page for page in pages if
                (page.page["route"], page.page["frame_path"]) == (current.page["route"], current.page["frame_path"])
            ]
            if len(same_slot) == 1 and (reference := same_slot[0].page["page_ref"]) in references:
                return row.menu.model_copy(update={"page_ref": reference})
        return None

    def _registered_menu(self, s, actor, pid, choices, *, target=None, graph_key=None, release=None):
        candidates = [
            row for row in self._registry(pid)
            if (not target or str(row.menu.package_key) == target[0])
            and (not graph_key or row.graph_key == graph_key)
        ]
        if not candidates:
            return None
        package_key = target[0] if target else str(candidates[0].menu.package_key)
        selected_pages = list(self.previews._html_pages(s, actor, pid, choices, package_key=package_key))
        pages = {page.page["page_ref"]: page for page in selected_pages}
        if target:
            pages = {ref: page for ref, page in pages.items() if self._matches_entry(page, *target)}
        if not pages:
            return None
        active_pages = None

        def original(row):
            nonlocal active_pages
            if active_pages is None:
                active_pages = self._active_menu_pages(s, actor, pid, package_key)
            return active_pages.get(row.menu.page_ref)

        def stored(row):
            from .business_graph_generation import load_generated_graph

            generated = load_generated_graph(self.directory, pid, release, row.graph_key, session=s, objects=self.links.service.objects)
            return generated.graph if generated else load_saved_graph(self.directory, pid, release, row.graph_key)

        for row in candidates:
            menu = self._menu_in_scope(
                row, release, selected_pages, pages, partial(stored, row), partial(original, row),
            )
            if menu:
                return row.model_copy(update={"menu": menu})
        return None

    def _workspace_menu(self, s, actor, pid, aid, **selector):
        from .materials import StudioWorkspace

        analysis, release = self.reading.baseline(s, actor, pid, analysis_set_id=aid)
        workspace = s.get(StudioWorkspace, pid)
        if release or not workspace or workspace.analysis_set_id != analysis.id or analysis.state == "frozen":
            return None
        choices, _ = self.reading.selections(s, analysis, None)
        return self._registered_menu(s, actor, pid, choices, **selector)

    @staticmethod
    def _workspace_releases(s, pid):
        from .versioning.service import _active_release

        return list(s.scalars(
            select(Release.id).where(
                Release.project_id == pid, (Release.storage_format == "legacy_manifest") | _active_release(),
            )
            .order_by(Release.created_at.desc(), Release.id.desc())
        ))

    @staticmethod
    def _same_menu_slot(current, saved):
        return current is not None and (
            current.package["package_key"], current.page["route"], current.page["frame_path"]
        ) == (
            saved.package["package_key"], saved.page["route"], saved.page["frame_path"]
        )

    def _linked_release_ids(self, releases, row, *, indexes=None, session=None):
        from .business_graph_generation import generated_graph_exists, load_active_graph_revisions

        pinned = str(row.source_release_id) if row.source_release_id else None
        applicable = releases[:releases.index(pinned) + 1] if pinned in releases else releases
        if indexes is None:
            indexes = {rid: load_active_graph_revisions(self.directory, rid, session=session) for rid in applicable}
        generated = [rid for rid in applicable if generated_graph_exists(self.directory, rid, row.graph_key, indexes[rid])]
        candidates = [*generated, *([pinned] if pinned in releases else []), *(
            rid for rid in releases if (self.directory / "releases" / rid / f"{row.graph_key}.json").is_file()
        )]
        return list(dict.fromkeys(candidates))

    def versions(self, actor, pid):
        from .business_graph_generation import load_active_graph_revisions
        from .graph_read_facts import read_facts
        from .versioning.state_tree import StateTree

        with self.reading.db() as s, read_facts(s, pid) as facts:
            self.links.service.require(s, actor, pid)
            registered = {item.graph_key for item in self._registry(pid)}
            versions = []
            releases = self._workspace_releases(s, pid)
            tree = StateTree.for_read(self.links.service.objects, s)
            first = {}
            active = None
            if facts:
                from .versioning.models import GraphSelection

                roots = facts.prepare_history(s, releases, selections=False)
                tree.prefetch_collections(pid, roots, {"workspace", "graphs"})
                first = tree.first_items(pid, roots, "graphs")
                # A legacy file may exist even without a database selection.
                active = set(s.scalars(select(GraphSelection.release_id).join(
                    Release, Release.id == GraphSelection.release_id
                ).where(Release.project_id == pid).distinct()))
            for rid in releases:
                selection = self._selected_graphs(s, actor, pid, rid, None, tree=tree)
                if selection:
                    tree, root = selection
                    # Check visibility with the same reader as individual graphs.
                    # Only walk siblings when the first graph cannot be shown.
                    candidate = first.get(root)
                    if (candidate and self._load_selection(s, actor, pid, selection, candidate[0])) or any(
                        self._load_selection(s, actor, pid, selection, key)
                        for key, _ in tree.items(pid, root, "graphs") if not candidate or key != candidate[0]
                    ):
                        release = s.get(Release, rid)
                        versions.append(GraphVersionSummary(release_id=rid, release_no=release.change_note or release.release_no))
                    continue
                has_legacy = (self.directory / f"{rid}.json").is_file()
                index = load_active_graph_revisions(
                    self.directory, rid, session=s if active is None or rid in active else None,
                )
                candidates = set(index.revisions) if index else set()
                for storage in ("generated", "releases"):
                    candidates.update(item.stem for item in (self.directory / storage / rid).glob("*.json"))
                candidates.intersection_update(registered)
                if not candidates and not has_legacy:
                    continue

                analysis, release = self.reading.baseline(s, actor, pid, release_id=rid, graph=True)
                try:
                    choices, _ = self.reading.selections(s, analysis, release)
                except DomainError as error:
                    if error.code != "VKS_INTEGRITY_ERROR":
                        raise
                    continue
                legacy = load_saved_graph(self.directory, pid, release) if has_legacy else None
                if legacy:
                    candidates.add(legacy.graph_key)
                for key in sorted(candidates):
                    loaded = self._project_in_release(s, actor, pid, release, choices, key)
                    if not loaded:
                        continue
                    row = self._registered_menu(s, actor, pid, choices, graph_key=key, release=release)
                    menu = row.menu if row else legacy.menu if legacy and legacy.graph_key == key else None
                    saved_menu = loaded[1].graph.menu
                    if menu and (menu.package_key, menu.page_ref) == (saved_menu.package_key, saved_menu.page_ref):
                        versions.append(GraphVersionSummary(release_id=release.id, release_no=release.release_no))
                        break
            return GraphVersions(versions=versions)

    def _linked_graph(self, s, actor, pid, row):
        current = self._active_menu_pages(s, actor, pid, str(row.menu.package_key)).get(row.menu.page_ref)
        releases = self._workspace_releases(s, pid)
        for rid in self._linked_release_ids(releases, row, session=s):
            loaded = self._load(s, actor, pid, rid, row.graph_key)
            if loaded and self._same_menu_slot(current, loaded[3]):
                return loaded
        return None

    def entry(self, actor, pid, release_id, package_key, page_ref, route, frames, state, *, aid=None):
        with self.reading.db() as s:
            if state:
                self.reading.baseline(s, actor, pid, analysis_set_id=aid, release_id=release_id, graph=True)
                return GraphEntryResult(eligible=False)
            if aid:
                target = (package_key, page_ref, route, frames)
                row = self._workspace_menu(s, actor, pid, aid, target=target)
                selection = self._selected_graphs(s, actor, pid, None, aid)
                if row is None:
                    if selection:
                        return self._workspace_entry(s, actor, pid, aid, selection, target)
                    return GraphEntryResult(eligible=False)
                source = self._linked_graph(s, actor, pid, row) if not selection else None
                return GraphEntryResult(
                    eligible=True, graph_key=row.graph_key, analysis_set_id=aid,
                    release_id=source[1].id if source else None,
                    menu=GraphMenu.model_validate(row.menu.model_dump(exclude={"kind"})),
                )
            target = (package_key, page_ref, route, frames)
            analysis, release = self.reading.baseline(s, actor, pid, release_id=release_id, graph=True)
            choices, _ = self.reading.selections(s, analysis, release)
            selection = self._selected_graphs(s, actor, pid, release_id, None)
            if selection:
                tree, root = selection
                for key, record in tree.records(pid, root, "graphs"):
                    if menu_data := record.get("menu"):
                        menu = GraphMenu.model_validate(menu_data)
                        page = self._menu_page(s, actor, pid, choices, menu)
                        if not page or not self._matches_entry(page, *target):
                            continue
                        if self._load_selection(s, actor, pid, selection, key):
                            return GraphEntryResult(eligible=True, graph_key=key, release_id=release_id, menu=menu)
                    elif self._load_selection(s, actor, pid, selection, key, entry_target=target):
                        return GraphEntryResult(eligible=True, graph_key=key, release_id=release_id)
                return GraphEntryResult(eligible=False)
            row = self._registered_menu(s, actor, pid, choices, target=target, release=release)
            if row:
                return GraphEntryResult(
                    eligible=True, graph_key=row.graph_key, release_id=release.id,
                    menu=GraphMenu.model_validate(row.menu.model_dump(exclude={"kind"})),
                )
            loaded = self._load(s, actor, pid, release_id, entry_target=target)
            if not loaded:
                return GraphEntryResult(eligible=False)
            _, release, _, _, projection = loaded
            return GraphEntryResult(eligible=True, graph_key=projection.graph.graph_key, release_id=release.id)

    def _workspace_entry(self, s, actor, pid, aid, selection, target):
        from .versioning.graphs import graph_origin

        choices = self._active_choices(s, actor, pid)
        pages = [page for page in self.previews._html_pages(s, actor, pid, choices, package_key=str(target[0]))
                 if self._matches_entry(page, *target)]
        if len(pages) != 1:
            return GraphEntryResult(eligible=False)
        current = pages[0]
        matches = []
        tree, root = selection
        for key, record in tree.records(pid, root, "graphs"):
            menu_data = record.get("menu")
            if not menu_data or menu_data.get("package_key") != current.package["package_key"]:
                continue
            menu = GraphMenu.model_validate(menu_data)
            _, _, origin = graph_origin(self, s, actor, pid, record["release_id"])
            old = self._menu_page(s, actor, pid, origin, menu)
            if self._same_menu_slot(old, current) and self._load_selection(s, actor, pid, selection, key):
                matches.append((key, menu))
        if len(matches) != 1:
            return GraphEntryResult(eligible=False)
        key, menu = matches[0]
        return GraphEntryResult(
            eligible=True, graph_key=key, analysis_set_id=aid,
            menu=menu.model_copy(update={"page_ref": current.page["page_ref"]}),
        )

    @staticmethod
    def _matches_entry(page, package_key, page_ref, route, frames):
        return package_key in (page.package["id"], page.package.get("package_key")) and (
            page_ref == page.page["page_ref"]
            if page_ref
            else (route, frames) == (page.page["route"], page.page["frame_path"])
        )

    def _exact_graph(self, session, actor, pid, release_id, graph_key, revision_id):
        from .business_graph_generation import GraphGenerator
        from .graph_preview_jobs import load_checkpoint
        from .integration_models import OperationLink
        from .integration_sync import graph_receipt

        service = self.previews.service
        service.require(session, actor, pid)
        link = session.scalar(select(OperationLink).where(
            OperationLink.project_id == pid, OperationLink.target_kind == "graph",
            OperationLink.target_id == revision_id, OperationLink.stable_id == graph_key,
            OperationLink.scope_id == release_id,
        ).limit(1))
        if link and all(service._can(session, actor, pid, scope) for scope in ("audit:read", "source:read", "trace:read")):
            analysis, release, choices, proposal = graph_receipt(service, session, actor, pid, link)
        else:
            checkpoint = load_checkpoint(GraphGenerator(self), session, actor, pid, graph_key, revision_id)
            if not checkpoint:
                raise missing()
            job, proposal = checkpoint
            if str(proposal.graph.release_id) != release_id or job.result_json.get("adopted_revision_id") != revision_id:
                raise missing()
            self.reading.job_dto(session, actor, job)
            analysis, release = self.reading.baseline(session, actor, pid, release_id=release_id, graph=True)
            choices, _ = self.reading.selections(session, analysis, release)
            if len(self._evidence(session, actor, pid, choices, proposal.inputs)) != len(proposal.inputs):
                raise missing()
        result = self._project_graph(
            proposal, lambda: None, lambda refs: self._evidence(session, actor, pid, choices, refs),
            lambda menu: self._menu_page(session, actor, pid, choices, menu),
        )
        if not result:
            raise missing()
        return analysis, release, choices, *result

    def _task_graph_selection(self, s, actor, pid, aid, graph_key, revision_id, job_id):
        from .graph_auto_evolution import auto_graph_commit
        from .versioning.state_tree import StateTree

        service = self.links.service
        commit = auto_graph_commit(service, s, actor, pid, aid, job_id, graph_key, revision_id)
        tree = StateTree(service.objects, s)
        ref = tree.find(pid, commit.root_hash, "graphs", graph_key)
        if not ref or tree.record(ref).get("revision_id") != revision_id:
            raise missing()
        return tree, commit.root_hash

    def summary(self, actor, pid, release_id, graph_key, *, aid=None, revision_id=None,
                 update_job_id=None, meta=None, canvas=False, _session=None):
        session = self.reading.db() if _session is None else nullcontext(_session)
        with session as s, read_facts(s, pid, actor=actor, aid=aid), ExitStack() as builds:
            # Share the directory's authorization and invalidation rules. Exact
            # revision, saved version and live job reads always resolve afresh.
            projections = self.links.service.projections
            canvas_key = None
            if canvas and aid and not (release_id or revision_id or update_job_id) and projections.enabled:
                _, scope = workspace_projection_key(self, s, actor, pid, aid)
                if scope:
                    canvas_key = [scope, graph_key]
                    # Never wait for a second stripe while preparing from inspection.
                    if not builds.enter_context(projections.building("canvas", canvas_key, wait=_session is None)):
                        return None
                    if cached := projections.get("canvas", canvas_key):
                        scene = cached["summary"]["default_scenario_key"]
                        if cached["files"] == _canvas_files(self.links.service, pid, graph_key, scene):
                            if meta is not None:
                                meta["graph_read_sequence"] = _graph_read_sequence(self.links.service, s, actor, pid)
                            return GraphSummary.model_validate(cached["summary"])
            selection = (self._task_graph_selection(s, actor, pid, aid, graph_key, revision_id, update_job_id)
                         if update_job_id else None if revision_id else self._selected_graphs(s, actor, pid, release_id, aid))
            facts = s.info.get("vks_graph_read_facts")
            if canvas and selection and facts and aid and not revision_id and s.info.get("vks_read_only"):
                from .interactive_targets import prefetch_menu_roots
                from .object_store import ObjectCatalog

                tree, root = selection
                from .versioning.graphs import graph_revision

                ref = tree.find(pid, root, "graphs", graph_key)
                records = [tree.record(ref)] if ref else []
                if records:
                    # Only warm targets reachable from this graph. Never open
                    # unrelated graph archives just to render a single canvas.
                    archive = graph_revision(self.links.service, s, pid, records[0])
                    targets = {i.target_graph_key for i in archive.graph.impacts}
                    if targets and len(targets) <= 128:
                        refs = tree.find_many(pid, root, "graphs", targets)
                        records.extend(tree.record_values((r for r in refs.values() if r), batch_size=128).values())
                s.info["vks_read_batch"] = True
                roots = facts.prepare_history(s, {r["release_id"] for r in records})
                prefetch_menu_roots(self.links.service, s, pid, (facts.selections.get(key, {}) for key in roots))
                hashes = {r["payload_hash"] for r in records}
                catalog = s.info.setdefault("vks_graph_catalog", {})
                hashes.difference_update(catalog)
                if 0 < len(hashes) <= 256:
                    for item in s.scalars(select(ObjectCatalog).where(
                        ObjectCatalog.hash.in_(hashes), ObjectCatalog.stored_size <= 65536
                    )):
                        catalog[item.hash] = item
            if meta is not None and aid and not revision_id:
                meta["graph_read_sequence"] = _graph_read_sequence(self.links.service, s, actor, pid)
            if revision_id and not update_job_id:
                loaded = self._exact_graph(s, actor, pid, release_id, graph_key, revision_id)
            elif selection:
                loaded = self._load_selection(s, actor, pid, selection, graph_key, narrow=True)
            else:
                loaded = (
                    self._load(s, actor, pid, release_id, graph_key, include_impacts=canvas, pinned=False) if not aid else None
                )
            if not loaded and revision_id:
                raise missing()
            if not loaded and aid:
                row = self._workspace_menu(s, actor, pid, aid, graph_key=graph_key)
                if not row:
                    raise missing()
                return GraphSummary(
                    graph_key=row.graph_key, title=row.menu.label, analysis_set_id=aid,
                    menu=GraphMenu.model_validate(row.menu.model_dump(exclude={"kind"})), scenarios=[],
                )
            if not loaded:
                if selection:
                    raise missing()
                analysis, release = self.reading.baseline(s, actor, pid, release_id=release_id, graph=True)
                choices, _ = self.reading.selections(s, analysis, release)
                row = self._registered_menu(s, actor, pid, choices, graph_key=graph_key, release=release)
                if not row:
                    raise missing()
                return GraphSummary(
                    graph_key=graph_key, title=row.menu.label, release_id=release.id, release_no=release.release_no,
                    menu=GraphMenu.model_validate(row.menu.model_dump(exclude={"kind"})), scenarios=[],
                )
            _, release, _, _, projection = loaded
            graph = projection.graph
            scenarios = projection.scenarios()
            keys = {scene.key for scene in scenarios}
            default = graph.default_scenario_key if graph.default_scenario_key in keys else scenarios[0].key
            files = _canvas_files(self.links.service, pid, graph_key, default) if canvas_key else None
            initial = self._read_scene(
                s, actor, pid, loaded, selection, release_id, graph_key, default, aid, revision_id, update_job_id,
                canvas=True,
            ) if canvas else None
            first_node = None
            first_gaps = None
            if initial and initial.start_step and selection:
                first_node = self._read_scene(
                    s, actor, pid, loaded, selection, release_id, graph_key, default, aid, revision_id, update_job_id,
                    canvas=False, node=initial.start_step, compact=True,
                )
                if aid and not revision_id:
                    first_gaps = self._read_scene(
                        s, actor, pid, loaded, selection, release_id, graph_key, default, aid, revision_id, update_job_id,
                        canvas=False, part="gaps",
                    ).gaps
            if canvas and selection and facts and aid and not revision_id:
                facts.remember_tree(self.links.service, actor.id, selection[1], selection[0])
            result = GraphSummary(
                initial_gaps=first_gaps, initial_node=first_node, initial_scene=initial, graph_key=graph.graph_key,
                title=graph.title,
                menu=GraphMenu(
                    label=graph.menu.label, package_key=graph.menu.package_key, page_ref=graph.menu.page_ref
                ),
                release_id=release_id, analysis_set_id=aid,
                release_no=(s.get(Release, release_id).change_note if selection and release_id else
                            release.release_no if release_id else None),
                source_release_id=release.id if selection else None,
                default_scenario_key=default,
                scenarios=[GraphScenarioSummary(key=scene.key, label=scene.label) for scene in scenarios],
            )
            if (canvas_key and selection and files is not None
                    and files == _canvas_files(self.links.service, pid, graph_key, default)
                    and canvas_key[0] == workspace_projection_key(self, s, actor, pid, aid)[1]):
                projections.put("canvas", canvas_key, {"files": files, "summary": result.model_dump(mode="json")})
                if initial and len(initial.main_path) > 1:
                    # Reuse the verified scene while the graph is open, never its ORM rows.
                    node = initial.main_path[1]
                    try:
                        detail = self._read_scene(
                            s, actor, pid, loaded, selection, None, graph_key, default, aid, None, None,
                            canvas=False, node=node, compact=True,
                        )
                    except (DomainError, OSError, ValueError):
                        # An unavailable optional node must not block the canvas.
                        return result
                    if (files == _canvas_files(self.links.service, pid, graph_key, default)
                            and canvas_key[0] == workspace_projection_key(self, s, actor, pid, aid)[1]):
                        projections.put("canvas-node", [canvas_key[0], graph_key, default, node, files],
                                        detail.model_dump(mode="json"))
            return result

    def scenario(self, actor, pid, release_id, graph_key, scenario_key, *, aid=None, revision_id=None,
                 update_job_id=None, meta=None, canvas=False, node=None, details=False, part=None, compact=False):
        with self.reading.db() as s, read_facts(s, pid, actor=actor, aid=aid), ExitStack() as builds:
            service = self.links.service
            projections = service.projections
            node_key = None
            if node and compact and aid and not (release_id or revision_id or update_job_id or details or canvas or part):
                _, scope = workspace_projection_key(self, s, actor, pid, aid)
                if scope and (files := _canvas_files(service, pid, graph_key, scenario_key)) is not None:
                    node_key = [scope, graph_key, scenario_key, node, files]
                    builds.enter_context(projections.building("canvas-node", node_key))
                    if cached := projections.get("canvas-node", node_key):
                        if meta is not None:
                            meta["graph_read_sequence"] = _graph_read_sequence(service, s, actor, pid)
                        return GraphNodeResult.model_validate(cached)
            selection = (self._task_graph_selection(s, actor, pid, aid, graph_key, revision_id, update_job_id)
                         if update_job_id else None if revision_id else self._selected_graphs(s, actor, pid, release_id, aid))
            if meta is not None and aid and not revision_id:
                meta["graph_read_sequence"] = _graph_read_sequence(self.links.service, s, actor, pid)
            if revision_id and not update_job_id:
                loaded = self._exact_graph(s, actor, pid, release_id, graph_key, revision_id)
            elif selection:
                facts = s.info.get("vks_graph_read_facts")
                if node and facts and s.info.get("vks_read_only"):
                    tree, root = selection
                    if ref := tree.find(pid, root, "graphs", graph_key):
                        s.info["vks_read_batch"] = True
                        facts.prepare_history(s, [tree.record(ref)["release_id"]], selections=False)
                loaded = self._load_selection(s, actor, pid, selection, graph_key, narrow=bool(canvas or node or part == "gaps"))
            else:
                loaded = (
                    self._load(s, actor, pid, release_id, graph_key, include_impacts=True, pinned=False) if not aid else None
                )
            if not loaded:
                raise missing()
            result = self._read_scene(
                s, actor, pid, loaded, selection, release_id, graph_key, scenario_key, aid, revision_id,
                update_job_id, canvas=canvas, node=node, details=details, part=part, compact=compact,
            )
            if (node_key and selection and files == _canvas_files(service, pid, graph_key, scenario_key)
                    and scope == workspace_projection_key(self, s, actor, pid, aid)[1]):
                projections.put("canvas-node", node_key, result.model_dump(mode="json"))
            return result

    def _read_scene(self, s, actor, pid, loaded, selection, release_id, graph_key, scenario_key,
                    aid, revision_id, update_job_id, *, canvas, node=None, details=False, part=None, compact=False):
        from .business_graph_supplements import GraphSupplements, GraphSupplementTarget

        analysis, release, choices, _, projection = loaded
        if selection and not revision_id and not update_job_id:
            from .graph_gap_materials import project as project_materials

            tree, root = selection
            projection = project_materials(self, s, actor, pid, tree.record(tree.find(pid, root, "graphs", graph_key)), projection)
        scene = next((item for item in projection.scenarios() if item.key == scenario_key), None)
        if not scene:
            raise missing()
        positions = {} if compact and node and getattr(release, "state_root_hash", None) else None
        resolve, resolve_impact = self.reference_resolvers(
            s, actor, pid, analysis, release, choices, selection=selection, positions=positions, narrow=part == "gaps",
        )
        from .graph_governance import governed
        view = projection
        if not revision_id and not update_job_id and not release_id:
            view, scene = governed(self.links.service, pid, projection, scene)
        result = view.scenario(scene, resolve, resolve_impact, canvas=canvas, node=node, details=details, part=part)
        if node is not None:
            from .graph_editions import project
            if details:
                result.step = project(self.links.service, pid, projection.graph, scene, [result.step], projection.evidence)[0]
            elif not result.has_details:
                full_step = view.graph.shown(scene, view.steps[node])
                result.has_details = project(self.links.service, pid, projection.graph, scene, [full_step],
                                             projection.evidence)[0] != full_step
            if compact:
                result.evidence_count = len(result.evidence)
                if not details:
                    primary = {}
                    for ref in result.evidence:
                        primary.setdefault(ref.document_revision_id, ref)
                        if len(primary) == 3:
                            break
                    result.evidence = list(primary.values())
                    result.step = result.step.model_copy(update={"evidence_keys": [r.key for r in result.evidence]})
                ids = [str(r.document_revision_id) for r in result.evidence]
                result.document_ids = {UUID(rid): UUID(eid) for rid, eid in _document_entities(s, pid, ids)}
                result.pages = positions
            return result
        if result.gaps and (not revision_id or update_job_id):
            if selection:
                tree, root = selection
                record = tree.record(tree.find(pid, root, "graphs", graph_key))
                if not update_job_id:
                    workspace, saved = self.reading.baseline(
                        s, actor, pid, analysis_set_id=aid, release_id=release_id, graph=True,
                    )
                    choices, _ = self.reading.selections(s, workspace, saved)
            if not (selection and (release_id or update_job_id)):
                target = GraphSupplementTarget(
                    release, graph_key, projection.graph.menu.page_ref, result.gaps, projection.gap_evidence(),
                    projection=projection, workspace_graph=(projection.graph, record, choices) if selection else None,
                )
                GraphSupplements(self).apply_statuses(s, actor, pid, [target])
            if selection:
                current_ids = set(choices.values()) if aid and not update_job_id and not release_id else None
                from .graph_review_sources import needs_recheck

                changed = set()
                evidence = review_evidence(self, s, actor, pid, choices, record, projection.evidence, changed=changed)
                if current_ids is not None:
                    from .graph_review_sources import proof_evidence

                    evidence = proof_evidence(self, s, actor, pid, choices, record, evidence)
                pending = GraphSupplements(self).pending_reviews(
                    s, actor, pid, projection.graph, record, choices,
                ) if current_ids is not None else set()
                from .graph_review_validation import live_checks

                failures = live_checks(
                    self, s, actor, pid, projection.graph, record, choices, evidence, result.gaps,
                ) if current_ids is not None else {}
                for gap in result.gaps:
                    judgment = record.get("gap_judgments", {}).get(gap.key)
                    if (gap.key in pending or needs_recheck(judgment, evidence, changed)
                            or (current_ids is not None and stale_gap_inputs(record, gap, evidence, current_ids))):
                        gap.status = "待验证"
                        continue
                    gap.status = selected_gap_status(
                        record, gap, evidence, frozen=bool(release_id or update_job_id),
                    )
                    if gap.key in failures:
                        gap.status = "未补资料" if failures[gap.key] == "source_unproven" else "待验证"
        return result

    def reference_resolvers(self, s, actor, pid, analysis, release, choices, *, selection=None, positions=None, narrow=False):
        pages = {}
        packages = None

        @cache
        def impact_target(key):
            if selection:
                target = self._load_selection(s, actor, pid, selection, key, narrow=narrow)
                return target[4] if target else None
            target = self._project_in_release(s, actor, pid, release, choices, key, narrow=narrow)
            return target[1] if target else None

        def resolve(ref):
            nonlocal packages
            key = str(ref.package_key)
            if ref.page_ref:
                if key not in pages:
                    pages[key] = {
                        row.page["page_ref"]: row
                        for row in self.previews._html_pages(s, actor, pid, choices, package_key=key)
                    }
                target = pages[key].get(ref.page_ref)
                if target and positions is not None:
                    positions[ref.page_ref] = GraphPagePosition(
                        release_id=release.id, package_id=target.package["id"], sha256=target.package["sha256"],
                        format=target.package["format"], route=target.page["route"], frame_path=target.page["frame_path"],
                    )
                return ref if target else None
            if packages is None:
                packages = self.links._packages(s, actor, pid, choices, kind="prototype")
            package = next(
                (row for row in packages if key in (row["id"], row.get("package_key"))),
                None,
            )
            if not package or not self.previews._package_visible(s, actor, pid, package):
                return None
            try:
                binding = self.previews._binding(
                    s, actor, pid, analysis, release, choices, str(ref.binding_id), package["id"]
                )
            except DomainError as error:
                if error.status == 404:
                    return None
                raise
            return ref if binding["validity_status"] == "valid" and not binding["excluded"] else None

        def resolve_impact(impact):
            return can_read_impact_target(impact, impact_target(impact.target_graph_key))

        return resolve, resolve_impact


def install_business_graphs(app, service, actor, envelope):
    graphs = BusinessGraphService(service)
    prefix = "/api/v3/projects/{pid}/business-graphs"
    ActorDep = Annotated[Actor, Depends(actor)]

    from .business_graph_authoring import install_graph_authoring
    from .business_graph_gap_assessment import install_gap_assessment
    from .business_graph_generation import install_graph_generation
    from .business_graph_import import install_graph_import
    from .business_graph_overview import gap_overview, workspace_checks
    from .business_graph_supplements import install_graph_supplements
    from .graph_auto_evolution import install_auto_evolution

    install_graph_generation(app, graphs, actor, envelope)
    install_graph_authoring(app, graphs, actor, envelope)
    install_graph_import(app, graphs, actor, envelope)
    install_graph_supplements(app, graphs, actor, envelope)
    install_gap_assessment(app, graphs, actor, envelope)
    install_auto_evolution(app, graphs, actor, envelope)

    def require_scope(release_id, analysis_set_id):
        if (release_id is None) == (analysis_set_id is None):
            raise DomainError("VKS_INVALID_INPUT", "请选择当前资料或一个已保存版本", 422)
        return (str(release_id) if release_id else None, str(analysis_set_id) if analysis_set_id else None)

    from .chatgpt_plan import studio_plan
    from .graph_editions import EditionRequest, run
    from .graph_inspection import Inspection, InspectionInput, inspect_graphs

    @app.post(prefix + "/reading-editions", response_model=PrototypeEnvelope[dict])
    def graph_reading_edition(pid: UUID, form: EditionRequest, request: Request, a: ActorDep):
        with studio_plan(service, request, a, str(pid)):
            return envelope(request, run(graphs, a, str(pid), form))

    @app.post(prefix + "/inspection", response_model=PrototypeEnvelope[Inspection])
    def inspect_business_graph(pid: UUID, form: InspectionInput, request: Request, a: ActorDep):
        return envelope(request, inspect_graphs(graphs, a, str(pid), form))

    @app.post(prefix + "/improvement-plan", response_model=PrototypeEnvelope[Inspection])
    def graph_improvement_plan(pid: UUID, form: InspectionInput, request: Request, a: ActorDep):
        return envelope(request, inspect_graphs(graphs, a, str(pid), form, plan=True))

    @app.get(prefix + "/versions", response_model=PrototypeEnvelope[GraphVersions])
    def business_graph_versions(pid: UUID, request: Request, a: ActorDep):
        return envelope(request, graphs.versions(a, str(pid)))

    @app.get(prefix + "/gaps/comparison", response_model=PrototypeEnvelope[GraphGapComparison], response_model_exclude_none=True)
    @graph_read_snapshot
    def business_graph_gap_comparison(
        pid: UUID, analysis_set_id: UUID, release_id: UUID, request: Request, a: ActorDep, background_tasks: BackgroundTasks,
    ):
        project = str(pid)
        service = graphs.links.service
        with graphs.reading.db() as s, read_facts(s, project, actor=a, aid=str(analysis_set_id)) as facts:
            result = workspace_comparison(graphs, s, a, project, str(analysis_set_id), str(release_id), facts)
            sequence = _graph_read_sequence(service, s, a, project)
        if facts and facts.dirty:
            background_tasks.add_task(facts.publish, service)
        return envelope(request, result, graph_read_sequence=sequence)

    @app.get(prefix + "/gaps/overview", response_model=PrototypeEnvelope[GraphGapOverview | GraphDirectory], response_model_exclude_none=True)
    @graph_read_snapshot
    def business_graph_gap_overview(
        pid: UUID, request: Request, a: ActorDep, background_tasks: BackgroundTasks,
        release_id: UUID | None = None, analysis_set_id: UUID | None = None,
        construction: bool = False, summary: bool = False, directory: bool = False, graph_key: GraphKey | None = None,
    ):
        rid, aid = require_scope(release_id, analysis_set_id)
        service = graphs.links.service

        cache = service.projections
        if (cache.inspections and aid and summary and not construction and not directory and not graph_key
                and request.cookies.get("vks_session") and not request.headers.get("authorization")):
            with graphs.reading.db() as s, read_facts(s, str(pid), actor=a, aid=aid):
                _, key = workspace_projection_key(graphs, s, a, str(pid), aid)
                waiter = cache.dashboard_waiter(key)
            # Never wait with the request snapshot, pool lease or a stripe lock held.
            if waiter:
                waiter.wait(timeout=6)
            a = service.authenticate(request.cookies["vks_session"], "session")
        with graphs.reading.db() as s, read_facts(s, str(pid), actor=a, aid=aid) as facts:
            extra = {}
            combined = aid and summary and construction and not directory and not graph_key and (
                request.headers.get("prefer") == "include-inspection"
            )
            if combined:
                result, extra = management_summary(graphs, s, a, str(pid), aid)
            elif summary and not construction and not graph_key and aid:
                result = workspace_summary(graphs, s, a, str(pid), aid, directory=directory)
            else:
                result = gap_overview(
                    graphs, a, str(pid), rid, aid, construction=construction, summary=summary,
                    directory=directory, session=s, graph_keys={graph_key} if graph_key else None,
                )
            if aid and isinstance(result, GraphGapOverview) and service._can(s, a, str(pid), "knowledge:edit"):
                from .graph_review_dispatch import mark_review_holds

                mark_review_holds(s, str(pid), result)
            if rid and result.versioned and not summary:
                checks = workspace_checks(graphs, s, a, str(pid), rid, {m.graph_key for m in result.modules if m.has_graph})
                for module in result.modules:
                    if module.graph_key in checks:
                        module.workspace_check = checks[module.graph_key]
            sequence = _graph_read_sequence(service, s, a, str(pid)) if aid else None
            snapshot = graph_snapshot(s, a, str(pid), aid, service) if summary and result.can_analyze else None
        if facts and facts.dirty:
            background_tasks.add_task(facts.publish, service)
        if sequence is not None and not (summary or construction or directory or graph_key):
            extra["graph_review_batch"] = True
        return envelope(request, result, graph_read_sequence=sequence, **extra, **({"graph_snapshot": snapshot} if snapshot else {}))

    @app.get(prefix + "/entry", response_model=PrototypeEnvelope[GraphEntryResult], response_model_exclude_none=True)
    def business_graph_entry(
        pid: UUID,
        package_key: UUID,
        request: Request,
        a: ActorDep,
        release_id: UUID | None = None,
        analysis_set_id: UUID | None = None,
        page_ref: Annotated[GraphDigest | None, Query()] = None,
        route: Annotated[str | None, Query(min_length=1, max_length=1000)] = None,
        frame_path: Annotated[str | None, Query(min_length=2, max_length=2000)] = None,
        state: Annotated[str, Query(max_length=1000)] = "",
    ):
        if (route is None) != (frame_path is None) or (page_ref is None) == (route is None):
            raise DomainError("VKS_INVALID_INPUT", "请选择一种页面定位方式", 422)
        try:
            frames = None if frame_path is None else FRAME_PATH.validate_json(frame_path)
        except ValidationError:
            raise DomainError("VKS_INVALID_INPUT", "页面 frame 标识无效", 422) from None
        rid, aid = require_scope(release_id, analysis_set_id)
        return envelope(request, graphs.entry(a, str(pid), rid, str(package_key), page_ref, route, frames, state, aid=aid))

    @app.get(prefix + "/{graph_key}", response_model=PrototypeEnvelope[GraphSummary], response_model_exclude_none=True)
    @graph_read_snapshot
    def business_graph_summary(
        pid: UUID, graph_key: GraphKey, request: Request, a: ActorDep,
        release_id: UUID | None = None, analysis_set_id: UUID | None = None,
        revision_id: UUID | None = None, update_job_id: UUID | None = None,
        canvas: bool = False,
    ):
        rid, aid = require_scope(release_id, analysis_set_id)
        if update_job_id and (not aid or not revision_id) or revision_id and not (rid or update_job_id):
            raise missing()
        meta = {}
        result = graphs.summary(
            a, str(pid), rid, graph_key, aid=aid, canvas=canvas,
            revision_id=str(revision_id) if revision_id else None,
            update_job_id=str(update_job_id) if update_job_id else None, meta=meta,
        )
        return envelope(request, result, **meta)

    @app.get(
        prefix + "/{graph_key}/scenarios/{scenario_key}",
        response_model=PrototypeEnvelope[GraphScenarioResult],
        response_model_exclude_none=True,
    )
    def business_graph_scenario(
        pid: UUID, graph_key: GraphKey, scenario_key: GraphKey, request: Request, a: ActorDep,
        release_id: UUID | None = None, analysis_set_id: UUID | None = None,
        revision_id: UUID | None = None, update_job_id: UUID | None = None,
        canvas: bool = False, part: Literal["gaps", "related"] | None = None,
    ):
        if canvas and part:
            raise DomainError("VKS_INVALID_INPUT", "画布和补充资料须分别读取")
        rid, aid = require_scope(release_id, analysis_set_id)
        if update_job_id and (not aid or not revision_id) or revision_id and not (rid or update_job_id):
            raise missing()
        meta = {}
        result = graphs.scenario(
            a, str(pid), rid, graph_key, scenario_key, aid=aid, canvas=canvas, part=part,
            revision_id=str(revision_id) if revision_id else None,
            update_job_id=str(update_job_id) if update_job_id else None, meta=meta,
        )
        return envelope(request, result, **meta)

    @app.get(
        prefix + "/{graph_key}/scenarios/{scenario_key}/nodes/{node_key}",
        response_model=PrototypeEnvelope[GraphNodeResult],
        response_model_exclude_none=True,
    )
    @graph_read_snapshot
    def business_graph_node(
        pid: UUID, graph_key: GraphKey, scenario_key: GraphKey, node_key: GraphKey, request: Request, a: ActorDep,
        release_id: UUID | None = None, analysis_set_id: UUID | None = None,
        revision_id: UUID | None = None, update_job_id: UUID | None = None,
        details: bool = False, compact: bool = False,
    ):
        rid, aid = require_scope(release_id, analysis_set_id)
        if update_job_id and (not aid or not revision_id) or revision_id and not (rid or update_job_id):
            raise missing()
        meta = {}
        result = graphs.scenario(
            a, str(pid), rid, graph_key, scenario_key, aid=aid, node=node_key, details=details, compact=compact,
            revision_id=str(revision_id) if revision_id else None,
            update_job_id=str(update_job_id) if update_job_id else None, meta=meta,
        )
        return envelope(request, result, **meta)


def workspace_comparison(graphs, s, a, project, analysis_set_id, release_id, facts):
    """Compare one authorized snapshot, also used by idle projection maintenance."""
    from .business_graph_overview import compare_statuses, gap_overview

    service = graphs.links.service
    # Keep both projections in one permission snapshot. Checklist links,
    # assessment badges and workspace checks do not determine status.
    s.info["vks_graph_comparison"] = True

    def overview(rid, aid):
        return gap_overview(graphs, a, project, rid, aid, session=s,
                            include_checklist=False, include_assessments=False, expand_evidence=False)

    if facts:
        service.require(s, a, project)
        facts.prepare_history(s, [release_id])
    s.info["vks_read_batch"] = True
    from .graph_read_facts import workspace_key
    from .read_projections import owner

    key = workspace_key(graphs, s, a, project, analysis_set_id)
    comparison = None
    if key and owner(service, a) and service.projections.enabled:
        # Revalidate the saved version, including retention, before looking up derived changes.
        graphs.reading.baseline(s, a, project, release_id=release_id, graph=True)
        from .versioning.graphs import graph_read_root
        root = graph_read_root(s, project, release_id, None)
        if root:
            comparison = [key[0], sorted(key[1]), *key[2:], release_id, root,
                          service._can(s, a, project, "knowledge:edit")]

    def changes():
        saved = overview(release_id, None)
        prior = getattr(service, "_graph_comparison_source", None)
        current = prior[1] if key and prior and prior[0] == key else overview(None, analysis_set_id)
        return compare_statuses(saved, current).model_dump(mode="json")

    return GraphGapComparison.model_validate(service.projections.read("comparison", comparison, changes))


def workspace_projection_key(graphs, s, actor, pid, aid):
    from .graph_read_facts import workspace_key
    from .read_projections import owner

    service = graphs.links.service
    before = workspace_key(graphs, s, actor, pid, aid)
    if before and owner(service, actor) and service.projections.enabled:
        return before, [before[0], sorted(before[1]), *before[2:], service._can(s, actor, pid, "knowledge:edit")]
    return before, None


def workspace_summary(graphs, s, actor, pid, aid, *, directory):
    """Dashboard counts include live proof checks. A directory cannot supply them."""
    from .business_graph_overview import gap_overview

    cache = graphs.links.service.projections
    kind, schema = ("directory", GraphDirectory) if directory else ("dashboard", GraphGapOverview)
    _, key = workspace_projection_key(graphs, s, actor, pid, aid)
    with cache.building(kind, key):
        if cached := cache.get(kind, key):
            return schema.model_validate(cached)
        materials = {} if key and not directory else None
        result = gap_overview(graphs, actor, pid, None, aid, summary=True, directory=directory, session=s,
                              review_materials=materials)
        if key and result.versioned and key == workspace_projection_key(graphs, s, actor, pid, aid)[1]:
            cache.put(kind, key, result.model_dump(mode="json"))
            if materials:
                # One small, owner-only handoff. No sessions, decisions or ORM rows.
                graphs.links.service._review_materials = key, materials
        return result


def management_summary(graphs, s, a, pid, aid):
    """Shared by interactive reads and the idle worker with a fresh permission snapshot."""
    from .business_graph_contracts import GraphGapOverview
    from .business_graph_overview import gap_overview
    from .graph_inspection import InspectionInput

    service = graphs.links.service
    extra = {}
    from .graph_inspection import inspect_projection
    from .graph_read_facts import workspace_key

    before, cache_key = workspace_projection_key(graphs, s, a, pid, aid)
    with service.projections.building("inspection", cache_key):
        cached = service.projections.get("inspection", cache_key)
        if cached:
            full = GraphGapOverview.model_validate(cached[0])
            extra.update(cached[1])
        else:
            from .graph_inspection import InspectionScenes
            from .knowledge_search import release_large_keyword_index

            if cache_key:
                release_large_keyword_index(service)
            scenes = InspectionScenes()
            s.info["vks_inspection_batch"] = True
            s.info["vks_read_batch"] = True
            if cache_key:
                analysis, _ = graphs.reading.baseline(s, a, pid, analysis_set_id=aid, graph=True)
                selection = graphs.reading._draft_selection(s, a, analysis)
                if selection and selection[0] == selection[1]:
                    s.info["vks_share_corpus"] = graphs.reading._selection_key(s, analysis)
                del selection
            previous, materials = getattr(service, "_review_materials", (None, None))
            with service.projections.preparing_dashboard(cache_key):
                full = gap_overview(graphs, a, str(pid), None, aid, construction=True, session=s,
                                    scene_sink=scenes, include_checklist=False, include_assessments=False,
                                    review_materials=materials if cache_key and previous == cache_key else None)
                if (cache_key and full.versioned and len(full.modules) <= 100
                        and before == workspace_key(graphs, s, a, str(pid), aid)
                        and not service.projections.on_disk("dashboard", cache_key)):
                    dashboard = full.model_copy(update={"modules": [
                        m.model_copy(update={"gaps": [], "dependency_status": None}) for m in full.modules
                    ]})
                    service.projections.put("dashboard", cache_key, dashboard.model_dump(mode="json"))
            if cache_key and full.versioned:
                from .read_projections import landing_module

                if module := landing_module(full.modules):
                    try:
                        if graphs.summary(a, pid, None, module.graph_key, aid=aid, canvas=True, _session=s):
                            s.info["vks_prepared_landing"] = module.graph_key
                    except (DomainError, OSError, ValueError):
                        # The optional canvas resolves independently on demand.
                        pass
            graphs.reading.release_overview_rows(s)
        result = full.model_copy(update={"modules": [
            module.model_copy(update={"gaps": []}) for module in full.modules
        ]})
        if not cached and len(full.modules) <= 100:
            form = InspectionInput(analysis_set_id=aid, summary=True, limit=100)
            report = inspect_projection(graphs, s, a, str(pid), form, full, scenes)
            extra["inspection"] = report.model_dump(mode="json")
        if full.versioned and before and before == workspace_key(graphs, s, a, str(pid), aid):
            # Keep at most one bounded projection, never ORM instances.
            if sum(len(m.gaps) for m in full.modules) <= 1024 and len(full.model_dump_json()) <= 2_000_000:
                service._graph_comparison_source = before, full
                if cache_key and "inspection" in extra and not service.projections.on_disk("dashboard", cache_key):
                    # The dashboard displays the same authorized gap counts, but
                    # neither the construction-only status nor the inspection rows.
                    dashboard = result.model_copy(update={"modules": [
                        m.model_copy(update={"dependency_status": None}) for m in result.modules
                    ]})
                    service.projections.put("dashboard", cache_key, dashboard.model_dump(mode="json"))
                if not cached and "inspection" in extra:
                    service.projections.put("inspection", cache_key, [full.model_dump(mode="json"), extra])
                    # Directory and inspection have the same authorized menus and scenarios.
                    # Do not replay graph decoding for the immediately following canvas.
                    directory = GraphDirectory(
                        versioned=full.versioned, can_analyze=full.can_analyze,
                        analysis_set_id=full.analysis_set_id, module_count=full.module_count,
                        available_count=full.available_count,
                        modules=[m.model_copy(update={"open_gap_count": None, "dependency_status": None})
                                 for m in result.modules],
                    )
                    service.projections.put("directory", cache_key, directory.model_dump(mode="json"))
    return result, extra
