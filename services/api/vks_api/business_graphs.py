"""Read-only, release-bound projection of the local business graph pilot."""

import json
import logging
import os
from collections import defaultdict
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
from .models import Analysis, Release, Revision
from .prototype_contracts import PrototypeEnvelope
from .prototype_previews import PrototypePreviews
from .reading import chunks
from .service import Actor, DomainError, canonical, sha

MAX_GRAPH_BYTES = 1_048_576
# A stored revision includes graph content and its inputs, and may include a legacy fallback.
MAX_GRAPH_ARCHIVE_BYTES = 4 * MAX_GRAPH_BYTES + 4_096
FRAME_PATH = TypeAdapter(Annotated[list[Annotated[str, Field(min_length=1, max_length=160)]], Field(max_length=8)])
LOG = logging.getLogger(__name__)


def graph_snapshot(s, actor, pid, aid):
    """Opaque comparison token for the same editor's workspace reads."""
    from .versioning.graphs import graph_read_root

    root = graph_read_root(s, pid, None, aid)
    return sha(canonical([actor.id, pid, aid, root])) if root else None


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


def review_evidence(graphs, s, actor, pid, choices, record, evidence):
    refs = supplement_refs(record)
    if not refs:
        return evidence
    return evidence | graphs._evidence(s, actor, pid, choices, refs)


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
        impacts = [] if canvas else [
            row for row in self.graph.impacts
            if resolve_impact and row.scenario_key == scene.key and row.source_step_key in reached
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
        return next(
            (
                row
                for row in self.previews._html_pages(s, actor, pid, choices, package_key=str(menu.package_key))
                if row.page["page_ref"] == menu.page_ref
            ),
            None,
        )

    def _evidence(self, s, actor, pid, choices, refs):
        ids = {str(key) for row in refs for key in (row.document_revision_id, row.section_revision_id)}
        facts = s.info.get("vks_graph_read_facts")
        if facts and all(self.links.service._can(s, actor, pid, scope) for scope in ("source:read", "trace:read")):
            from .graph_progress_evidence import live_revisions, project_evidence

            current = live_revisions(s, pid, ids)
            selected = {rid: row for rid, row in current.items() if choices.get(row.entity_id) == rid}
            verified = project_evidence(self, s, actor, pid, {ref.key: ref for ref in refs}, selected, facts)
            return {key: row[2] for key, row in verified.items()}
        rows = self.links._rows(
            s, actor, pid, choices, types={"document", "section"}, revision_ids=ids, metadata_only=True,
        )
        return self._project_evidence(s, rows, refs)

    def _project_evidence(self, s, candidates, refs):
        rows = {revision.id: (entity, revision) for entity, revision in candidates
                if revision.metadata_json.get("status") != "removed"}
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
                if selected_roots(service, s, pid, scoped):
                    choices = scoped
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
            if facts:
                roots = facts.prepare_history(s, releases, selections=False)
                tree.prefetch_collections(pid, roots, {"workspace", "graphs"})
            for rid in releases:
                selection = self._selected_graphs(s, actor, pid, rid, None, tree=tree)
                if selection:
                    tree, root = selection
                    if any(self._load_selection(s, actor, pid, selection, key)
                           for key, _ in tree.items(pid, root, "graphs")):
                        release = s.get(Release, rid)
                        versions.append(GraphVersionSummary(release_id=rid, release_no=release.change_note or release.release_no))
                    continue
                has_legacy = (self.directory / f"{rid}.json").is_file()
                index = load_active_graph_revisions(self.directory, rid, session=s)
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
                 update_job_id=None, meta=None, canvas=False):
        with self.reading.db() as s, read_facts(s, pid):
            selection = (self._task_graph_selection(s, actor, pid, aid, graph_key, revision_id, update_job_id)
                         if update_job_id else None if revision_id else self._selected_graphs(s, actor, pid, release_id, aid))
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
            initial = self._read_scene(
                s, actor, pid, loaded, selection, release_id, graph_key, default, aid, revision_id, update_job_id,
                canvas=True,
            ) if canvas else None
            return GraphSummary(
                initial_scene=initial, graph_key=graph.graph_key,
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

    def scenario(self, actor, pid, release_id, graph_key, scenario_key, *, aid=None, revision_id=None,
                 update_job_id=None, meta=None, canvas=False, node=None, details=False, part=None, compact=False):
        with self.reading.db() as s, read_facts(s, pid):
            selection = (self._task_graph_selection(s, actor, pid, aid, graph_key, revision_id, update_job_id)
                         if update_job_id else None if revision_id else self._selected_graphs(s, actor, pid, release_id, aid))
            if meta is not None and aid and not revision_id:
                meta["graph_read_sequence"] = _graph_read_sequence(self.links.service, s, actor, pid)
            if revision_id and not update_job_id:
                loaded = self._exact_graph(s, actor, pid, release_id, graph_key, revision_id)
            elif selection:
                loaded = self._load_selection(s, actor, pid, selection, graph_key, narrow=bool(canvas or node))
            else:
                loaded = (
                    self._load(s, actor, pid, release_id, graph_key, include_impacts=True, pinned=False) if not aid else None
                )
            if not loaded:
                raise missing()
            return self._read_scene(
                s, actor, pid, loaded, selection, release_id, graph_key, scenario_key, aid, revision_id,
                update_job_id, canvas=canvas, node=node, details=details, part=part, compact=compact,
            )

    def _read_scene(self, s, actor, pid, loaded, selection, release_id, graph_key, scenario_key,
                    aid, revision_id, update_job_id, *, canvas, node=None, details=False, part=None, compact=False):
        from .business_graph_supplements import GraphSupplements, GraphSupplementTarget

        analysis, release, choices, _, projection = loaded
        scene = next((item for item in projection.scenarios() if item.key == scenario_key), None)
        if not scene:
            raise missing()
        positions = {} if compact and node and getattr(release, "state_root_hash", None) else None
        resolve, resolve_impact = self.reference_resolvers(
            s, actor, pid, analysis, release, choices, selection=selection, positions=positions,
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
                    workspace_graph=(projection.graph, record, choices) if selection else None,
                )
                GraphSupplements(self).apply_statuses(s, actor, pid, [target])
            if selection:
                current_ids = set(choices.values()) if aid and not update_job_id and not release_id else None
                evidence = review_evidence(self, s, actor, pid, choices, record, projection.evidence)
                if current_ids is not None:
                    from .graph_review_sources import proof_evidence

                    evidence = proof_evidence(self, s, actor, pid, choices, record, evidence)
                pending = GraphSupplements(self).pending_reviews(
                    s, actor, pid, projection.graph, record, choices,
                ) if current_ids is not None else set()
                for gap in result.gaps:
                    if gap.key in pending or (current_ids is not None and stale_gap_inputs(record, gap, evidence, current_ids)):
                        gap.status = "待验证"
                        continue
                    gap.status = selected_gap_status(
                        record, gap, evidence, frozen=bool(release_id or update_job_id),
                    )
        return result

    def reference_resolvers(self, s, actor, pid, analysis, release, choices, *, selection=None, positions=None, narrow=False):
        pages = {}
        packages = None

        @cache
        def impact_target(key):
            if selection:
                target = self._load_selection(s, actor, pid, selection, key)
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

    @app.get(prefix + "/gaps/overview", response_model=PrototypeEnvelope[GraphGapOverview | GraphDirectory], response_model_exclude_none=True)
    def business_graph_gap_overview(
        pid: UUID, request: Request, a: ActorDep, background_tasks: BackgroundTasks,
        release_id: UUID | None = None, analysis_set_id: UUID | None = None,
        construction: bool = False, summary: bool = False, directory: bool = False, graph_key: GraphKey | None = None,
    ):
        rid, aid = require_scope(release_id, analysis_set_id)
        service = graphs.links.service

        with graphs.reading.db() as s, read_facts(s, str(pid)) as facts:
            result = gap_overview(
                graphs, a, str(pid), rid, aid, construction=construction, summary=summary,
                directory=directory, session=s, graph_keys={graph_key} if graph_key else None,
            )
            if rid and result.versioned and not summary:
                checks = workspace_checks(graphs, s, a, str(pid), rid, {m.graph_key for m in result.modules if m.has_graph})
                for module in result.modules:
                    if module.graph_key in checks:
                        module.workspace_check = checks[module.graph_key]
            sequence = _graph_read_sequence(service, s, a, str(pid)) if aid else None
            snapshot = graph_snapshot(s, a, str(pid), aid) if summary and result.can_analyze else None
        if facts and facts.dirty:
            background_tasks.add_task(facts.publish, service)
        return envelope(request, result, graph_read_sequence=sequence, **({"graph_snapshot": snapshot} if snapshot else {}))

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
