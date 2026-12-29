"""Analyze saved project material and apply selected changes to a working graph."""

import json
import os
from collections import Counter, defaultdict
from types import SimpleNamespace
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import Depends, Header, Query, Request
from sqlalchemy import select, tuple_

from .business_graph_authoring import GraphAuthoring
from .business_graph_contracts import GraphDigest, GraphEvidenceInput, GraphKey
from .business_graph_generation import GenerationTarget, encode_graph_archive
from .business_graphs import MAX_GRAPH_ARCHIVE_BYTES, BusinessGraphService
from .graph_evolution_contracts import (
    EvidenceReviewPage,
    EvidenceTransfer,
    EvolutionMenuPage,
    EvolutionRelease,
    EvolutionSource,
    EvolutionSourcePage,
    EvolutionSourceText,
    EvolutionWorkspace,
    FactRevisionRef,
    GraphEvolutionApply,
    GraphEvolutionPreview,
    GraphEvolutionPreviewInput,
    GraphEvolutionReceipt,
    GraphEvolutionSnapshot,
    GraphRebaseInput,
    GraphRebaseMapping,
    GraphRebaseResult,
    GraphRevertChange,
    GraphRevertInput,
    SupportingPassage,
)
from .graph_evolution_menus import empty_graph_target, menu_choices
from .graph_evolution_models import GraphEvolutionFactTarget, GraphEvolutionProposal, GraphEvolutionRun
from .graph_evolution_projection import (
    EffectIndex,
    claim_passages,
    competing_change,
    contains_statement,
    describe_change,
    describe_structure,
    evidence_for,
    fact_targets,
    group_evidence,
    group_id,
    link_groups,
    passage_key,
    project,
    rule_text,
    seed_graph,
)
from .graph_evolution_repairs import affected_fields, apply_repairs, describe_repair, inspect_citations, rules_after
from .graph_evolution_revert import COLLECTIONS, historical_sources, plan_reversion, read_record
from .materials import StudioWorkspace
from .models import Analysis, Release, Revision
from .prototype_contracts import PrototypeEnvelope
from .service import Actor, DomainError, canonical, sha
from .versioning.commits import working_analysis
from .versioning.graphs import graph_origin, graph_revision
from .versioning.models import ProjectHead
from .versioning.service import _active_release, _listed_release

MAX_EVOLUTION_SNAPSHOT_BYTES = MAX_GRAPH_ARCHIVE_BYTES
MAX_EXPANDED_EVOLUTION_BYTES = 4 * MAX_EVOLUTION_SNAPSHOT_BYTES
_SHARED_GROUP_FIELDS = ("step_label", "document_label", "section_label", "before", "after")
_COMPACT_SNAPSHOT = "vks.graph-evolution.compact.v1"


def _group_text_slots(data):
    for group in data["groups"] + data["alternative_groups"]:
        for field in _SHARED_GROUP_FIELDS:
            yield group, field
        change = group["change"]
        if not isinstance(change, dict):
            raise ValueError("Invalid graph history change")
        source = change.get("source")
        if source is not None:
            yield source, "quote"


def _encode_snapshot(snapshot):
    raw = snapshot.model_dump_json().encode()
    if len(raw) <= 1024 * 1024:
        return raw
    if len(raw) <= MAX_EXPANDED_EVOLUTION_BYTES:
        data = json.loads(raw)
        counts = Counter(row[field] for row, field in _group_text_slots(data))
        shared = {value: index for index, value in enumerate(
            value for value, count in counts.items() if count > 1 and len(value) >= 8
        )}
        if shared:
            # Repeated descriptions are for display. Keep each original value
            # once without merging the evidence or losing the history of a node.
            for row, field in _group_text_slots(data):
                if row[field] in shared:
                    row[field] = shared[row[field]]
            compact = canonical({"format": _COMPACT_SNAPSHOT, "text": list(shared), "snapshot": data}).encode()
            if len(compact) < len(raw):
                raw = compact
        if len(raw) <= MAX_EVOLUTION_SNAPSHOT_BYTES:
            return raw
    raise DomainError("VKS_LIMIT_EXCEEDED", "这张图谱的差异记录超出保存容量，请缩小资料范围后重新分析。", 413)


def _decode_snapshot(raw):
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("format") != _COMPACT_SNAPSHOT:
        return GraphEvolutionSnapshot.model_validate(data)
    text = data["text"]
    if not isinstance(text, list) or not all(isinstance(value, str) for value in text):
        raise ValueError("Invalid shared graph history text")
    data = data["snapshot"]
    sizes = [len(canonical(value).encode()) for value in text]
    remaining = MAX_EXPANDED_EVOLUTION_BYTES - len(canonical(data).encode())
    for row, field in _group_text_slots(data):
        reference = row[field]
        if type(reference) is int:
            if not 0 <= reference < len(text):
                raise ValueError("Invalid shared graph history text")
            remaining -= sizes[reference] - len(str(reference))
            if remaining < 0:
                raise ValueError("Expanded graph history exceeds the size limit")
            row[field] = text[reference]
    return GraphEvolutionSnapshot.model_validate(data)


def missing():
    return DomainError("VKS_NOT_FOUND", "未找到可读取的关联图谱资料或候选", 404)


def stale():
    return DomainError("VKS_VERSION_CONFLICT", "图谱或工作区已变化，请按当前版本重新核对差异", 412)


class GraphEvolution:
    def __init__(self, graphs, *, scoped_origins=False):
        self.graphs = graphs
        self.authoring = GraphAuthoring(graphs)
        self.service = graphs.links.service
        self.scoped_origins = scoped_origins

    def _analysis(self, s, actor, pid, aid):
        self.service.require(s, actor, pid, "knowledge:edit")
        workspace = s.get(StudioWorkspace, pid)
        analysis = s.get(Analysis, str(aid)) if workspace and workspace.analysis_set_id == str(aid) else None
        if analysis is None or analysis.project_id != pid or analysis.state != "draft":
            raise missing()
        return analysis

    def _release(self, s, actor, pid, rid, *, by_entity=False):
        if not s.scalar(select(Release.id).where(Release.project_id == pid, Release.id == str(rid), _active_release())):
            raise missing()
        return graph_origin(self.graphs, s, actor, pid, str(rid), by_entity=by_entity or self.scoped_origins)

    def _versioned_base(self, s, actor, pid, selection, graph_key):
        tree, root = selection
        ref = tree.find(pid, root, "graphs", graph_key)
        if ref is None:
            raise missing()
        record = tree.record(ref)
        analysis, origin, choices = self._release(s, actor, pid, record["release_id"])
        proposal = graph_revision(self.service, s, pid, record)
        self._visible(s, actor, pid, choices, proposal.inputs)
        graph = proposal.graph
        if not self.graphs._menu_page(s, actor, pid, choices, graph.menu):
            raise missing()
        target = SimpleNamespace(release=origin, analysis=analysis, choices=choices)
        self.authoring._validate_links(s, actor, pid, target, graph, existing=True, selection=selection)
        return graph, target, proposal.preview_id

    def _base(self, s, actor, pid, aid, graph_key):
        selection = self.graphs._selected_graphs(s, actor, pid, None, str(aid))
        if selection:
            return self._versioned_base(s, actor, pid, selection, graph_key)
        registered = self.graphs._workspace_menu(s, actor, pid, str(aid), graph_key=graph_key)
        loaded = self.graphs._linked_graph(s, actor, pid, registered) if registered else None
        if loaded is None:
            raise missing()
        analysis, origin, choices, _, projection = loaded
        self._release(s, actor, pid, origin.id)
        graph = projection.graph
        target = SimpleNamespace(release=origin, analysis=analysis, choices=choices)
        self.authoring._validate_links(s, actor, pid, target, graph, existing=True)
        return graph, target, None

    def _visible(self, s, actor, pid, choices, evidence):
        if len(self.graphs._evidence(s, actor, pid, choices, evidence)) != len(evidence):
            raise missing()

    def workspace(self, actor, pid, aid):
        with self.graphs.reading.db() as s:
            if aid is None:
                workspace = s.get(StudioWorkspace, pid)
                aid = workspace.analysis_set_id if workspace else None
            self._analysis(s, actor, pid, aid)
            selection = self.graphs._selected_graphs(s, actor, pid, None, str(aid))
            releases = s.execute(select(Release.id, Release.release_no, Release.change_note).where(
                Release.project_id == pid, _listed_release(),
            ).order_by(Release.created_at.desc(), Release.id.desc()).limit(50))
            return EvolutionWorkspace(
                releases=[EvolutionRelease(id=rid, release_no=label or number) for rid, number, label in releases],
                can_apply=bool(selection) and os.getenv("VKS_GRAPH_EVOLUTION_APPLY", "1") != "0",
            )

    def menus(self, actor, pid, aid, rid):
        with self.graphs.reading.db() as s:
            self._analysis(s, actor, pid, aid)
            return EvolutionMenuPage(items=menu_choices(self, s, actor, pid, aid, rid))

    def evidence_changes(self, actor, pid, aid, rid, graph_key):
        with self.graphs.reading.db() as s:
            self._analysis(s, actor, pid, aid)
            base, origin, revision = self._base(s, actor, pid, aid, graph_key)
            target = self._target(s, actor, pid, base, origin, rid, self._version(base, revision))
            aligned = inspect_citations(self, s, actor, pid, base, origin, target)
            return EvidenceReviewPage(
                origin_release_id=origin.release.id, target_release_id=target.release.id,
                items=[item.review for item in aligned.values() if item.review],
                available_evidence={key: item.current.claim for key, item in aligned.items() if item.current},
            )

    def _rows(self, s, actor, pid, choices, revision_ids=None, *, metadata_only=False):
        return [
            (entity, revision) for entity, revision in self.graphs.links._rows(
                s, actor, pid, choices, types={"document", "section"}, revision_ids=revision_ids, metadata_only=metadata_only,
            ) if revision.metadata_json.get("status") != "removed"
        ]

    def _sources(self, s, actor, pid, choices, revision_ids=None, *, document_revision_ids=None, metadata_only=None, inspection=False):
        if metadata_only is None:
            metadata_only = revision_ids is None
        if document_revision_ids is not None and revision_ids is None:
            if not document_revision_ids:
                return
            selected = self.graphs.links._rows(s, actor, pid, choices, types={"document"},
                                              revision_ids=document_revision_ids, metadata_only=True)
            members = [row.metadata_json.get("section_revision_ids") for _, row in selected]
            if all(isinstance(group, list) and all(isinstance(rid, str) for rid in group) for group in members):
                revision_ids = set(document_revision_ids).union(*members)
        docs, sections = {}, defaultdict(dict)
        rows = (self.graphs.reading.inspection_rows(s, actor, pid, choices)
                if inspection and revision_ids is None and document_revision_ids is None else None)
        if rows is None:
            rows = self._rows(s, actor, pid, choices, revision_ids, metadata_only=metadata_only)
        for entity, revision in rows:
            if entity.type == "document":
                if document_revision_ids is None or revision.id in document_revision_ids:
                    docs[entity.stable_key] = (entity, revision)
            else:
                sections[revision.metadata_json.get("document_key")][revision.id] = (entity, revision)
        documents = self.graphs.links.documents
        documents.prefetch_section_members(s, list(docs.values()))
        for key, (entity, document) in docs.items():
            if not sections[key]:
                continue
            try:
                members = documents.section_members(s, entity, document, sections[key])
            except DomainError as error:
                if error.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
                    raise
                continue
            for rid in sorted(members):
                section_entity, section = sections[key][rid]
                yield document, section_entity, section

    def _source_scope(self, s, actor, pid, aid, rid):
        analysis = self._analysis(s, actor, pid, aid)
        if rid:
            return self._release(s, actor, pid, rid)[2]
        return self.graphs.reading.selections(s, analysis, None)[0]

    @staticmethod
    def _source_dto(document, section, state="new"):
        return EvolutionSource(
            document_revision_id=document.id, section_revision_id=section.id, document_label=document.name,
            section_label=section.name, state=state,
        )

    def sources(self, actor, pid, aid, rid, graph_key, after, limit, query):
        with self.graphs.reading.db() as s:
            choices = self._source_scope(s, actor, pid, aid, rid)
            previous = {}
            if graph_key:
                _, origin, _ = self._base(s, actor, pid, aid, graph_key)
                previous = origin.choices
            items = []
            for doc, entity, section in self._sources(s, actor, pid, choices):
                if after and section.id <= str(after):
                    continue
                if query and query.casefold() not in f"{doc.name} {section.name}".casefold():
                    continue
                before = previous.get(entity.id)
                state = "unchanged" if before == section.id else "changed" if before else "new"
                items.append(self._source_dto(doc, section, state))
            items.sort(key=lambda item: item.section_revision_id)
            return EvolutionSourcePage(items=items[:limit], next_cursor=str(items[limit - 1].section_revision_id)
                                       if len(items) > limit else None)

    def source_text(self, actor, pid, aid, rid, did, sid, offset):
        with self.graphs.reading.db() as s:
            choices = self._source_scope(s, actor, pid, aid, rid)
            for doc, _, section in self._sources(s, actor, pid, choices, {str(did), str(sid)}):
                if doc.id == str(did) and section.id == str(sid):
                    text = section.content
                    end = offset + 12000
                    return EvolutionSourceText(
                        **self._source_dto(doc, section).model_dump(), text=text[offset:end], offset=offset,
                        next_offset=end - 2000 if end < len(text) else None, content_sha256=section.content_sha256,
                    )
            raise missing()

    def _target(self, s, actor, pid, base, origin, rid, version):
        analysis, release, choices = self._release(s, actor, pid, rid)
        starting = self.graphs._menu_page(s, actor, pid, origin.choices, base.menu)
        pages = self.graphs.previews._html_pages(s, actor, pid, choices, package_key=str(base.menu.package_key))
        matching = [page for page in pages if self.graphs._same_menu_slot(starting, page)]
        if len(matching) != 1:
            raise DomainError("VKS_INVALID_SCOPE", "目标资料版本中无法唯一定位原图谱菜单", 422)
        page = matching[0]
        menu = base.menu.model_copy(update={"page_ref": page.page["page_ref"]})
        return GenerationTarget(analysis, release, menu, page, choices, version, True, [])

    def _reanchor(self, s, actor, pid, base, origin, target, alignments, repaired=(), *, manual_preview=False):
        if base.release_id == UUID(target.release.id) and not repaired:
            return base, []
        evidence = []
        transfers = []
        repaired = {item.original.key for item in repaired}
        for ref in base.evidence:
            item = alignments[ref.key]
            if ref.key in repaired:
                evidence.append(ref)
                continue
            if item.current is None:
                raise DomainError("VKS_INVALID_EVIDENCE", "原图谱仍有待核对的依据，请先补证或撤回", 422)
            evidence.append(item.current)
            if item.current != ref:
                transfers.append(EvidenceTransfer(
                    origin_release_id=base.release_id, original=ref, current=item.current,
                    previous_passage=item.review.previous_passage, current_passage=item.review.aligned_passage,
                ))

        # A new prototype revision can re-key every linked page, not only the menu.
        # Resolve both ends through the same permission-filtered page catalog.
        from .graph_evolution_menus import slot

        indexes = {}

        def reanchor_binding(ref):
            # A changed page-level association may still have one exact HTML
            # page. Never substitute a page for an actual control or restore an exclusion.
            links = self.graphs.links
            old = links._scoped_bindings(s, actor, pid, origin.analysis, origin.release, origin.choices,
                                         str(ref.binding_id), None)
            if len(old) != 1 or old[0]["excluded"] or old[0]["validity_status"] != "valid":
                return ref
            anchor = old[0]["target"]
            pages = [page for page in self.graphs.previews._html_pages(
                s, actor, pid, target.choices, package_key=str(ref.package_key),
            ) if page.page["route"] == anchor["route"] and page.page["frame_path"] == anchor["frame_path"]]
            if len(pages) != 1:
                return ref
            page = pages[0]
            matches = [row for row in links._scoped_bindings(
                s, actor, pid, target.analysis, target.release, target.choices, None,
                (page.package["id"], anchor["route"], anchor["frame_path"]),
            ) if row["target"] == anchor and row["package_id"] == page.package["id"]]
            if len(matches) != 1 or matches[0]["excluded"]:
                return ref
            if matches[0]["validity_status"] == "valid":
                return ref.model_copy(update={"binding_id": UUID(matches[0]["id"])})
            if (matches[0]["validity_status"] == "stale" and anchor["selector"] == "body"
                    and not anchor.get("state") and not anchor.get("open_steps")):
                return ref.model_copy(update={"binding_id": None, "page_ref": page.page["page_ref"]})
            return ref

        def reanchor_page(ref):
            if not ref.page_ref:
                return reanchor_binding(ref) if manual_preview else ref
            if (ref.package_key, ref.page_ref) == (base.menu.package_key, base.menu.page_ref):
                return ref.model_copy(update={"page_ref": target.menu.page_ref})
            package = str(ref.package_key)
            if package not in indexes:
                old_pages = {row.page["page_ref"]: row for row in self.graphs.previews._html_pages(
                    s, actor, pid, origin.choices, package_key=package,
                )}
                new_pages = defaultdict(list)
                for page in self.graphs.previews._html_pages(s, actor, pid, target.choices, package_key=package):
                    new_pages[slot(page)].append(page.page["page_ref"])
                indexes[package] = old_pages, new_pages
            old_pages, new_pages = indexes[package]
            old = old_pages.get(ref.page_ref)
            matches = new_pages.get(slot(old), []) if old else []
            if ref.page_ref in matches:
                return ref
            if len(matches) != 1:
                raise DomainError("VKS_INVALID_SCOPE", "关联的原型页面已移除或有多个匹配项，请核对原型后重新生成。", 422)
            return ref.model_copy(update={"page_ref": matches[0]})

        modules = [module.model_copy(update={"prototype_refs": [reanchor_page(ref) for ref in module.prototype_refs]})
                   for module in base.modules]
        return base.model_copy(update={
            "release_id": UUID(target.release.id), "manifest_sha256": target.release.manifest_sha256,
            "menu": target.menu, "modules": modules, "evidence": evidence,
        }), transfers

    def _snapshot(self, s, record):
        if not (content := record.get("evolution_hash")):
            return None
        raw = self.service.objects.read(content, session=s, limit=MAX_EVOLUTION_SNAPSHOT_BYTES)
        try:
            return _decode_snapshot(raw)
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError("VKS_OBJECT_CORRUPT", "图谱增量变更记录无效", 409) from None

    def _tracked(self, s, pid, selection, graph_key, base):
        if not selection or base is None:
            return [], []
        tree, root = selection
        return self._tracked_from_ref(s, pid, tree, tree.find(pid, root, "graphs", graph_key), graph_key, base)

    def _tracked_from_ref(self, s, pid, tree, ref, graph_key, base):
        while ref:
            record = tree.record(ref)
            if (record["project_id"], record["graph_key"]) != (pid, graph_key):
                raise DomainError("VKS_OBJECT_CORRUPT", "图谱变更记录超出工作区范围", 409)
            if snapshot := self._snapshot(s, record):
                rules = snapshot.published_rules or rules_after(base, snapshot.groups, [])
                legacy_sources = {group.fact.digest: evidence_for(group).key for group in snapshot.groups
                                  if group.fact and getattr(group.change, "source", None)}
                targets = [item if item.evidence_key else item.model_copy(update={
                    "evidence_key": legacy_sources.get(item.fact.digest),
                }) for item in snapshot.fact_targets]
                return rules, targets
            ref = record.get("previous_graph_ref")
        return [], []

    @staticmethod
    def _version(base, revision_id):
        return sha(canonical([str(revision_id), base.model_dump(mode="json")]))

    def _known_alternatives(self, s, actor, pid, graph_key, release_id, changes, choices):
        requested = defaultdict(set)
        for change in changes:
            if claim := competing_change(change):
                requested[claim[0]].add(claim[1])
        if not requested:
            return []
        rows = s.scalars(select(GraphEvolutionProposal.draft).where(
            GraphEvolutionProposal.project_id == pid, GraphEvolutionProposal.actor_id == actor.id,
            GraphEvolutionProposal.graph_key == graph_key,
            GraphEvolutionProposal.draft["target_release_id"].as_string() == str(release_id),
        ).order_by(GraphEvolutionProposal.created_at.desc(), GraphEvolutionProposal.id.desc()).limit(20))
        supplied = {group_id(change) for change in changes}
        known = {}
        for draft in rows:
            for group in GraphEvolutionPreview.model_validate(draft).groups:
                if group.id in supplied or not (claim := competing_change(group.change)):
                    continue
                if not any(value != claim[1] for value in requested.get(claim[0], ())):
                    continue
                known[group.id] = group
        refs = {evidence_for(group).key: evidence_for(group) for group in known.values()}
        visible = self.graphs._evidence(s, actor, pid, choices, refs.values())
        return [group.change for group in known.values() if evidence_for(group).key in visible]

    def _change_context(self, s, actor, pid, aid, graph_key, rid, changes, selection):
        first = changes[0]
        menu = first.menu if first.kind == "scenario" else None
        new_menu = menu is not None and all(change.kind == "scenario" and change.menu == menu for change in changes)
        can_seed = new_menu and (not selection or not selection[0].find(pid, selection[1], "graphs", graph_key))
        try:
            base, origin, revision = self._base(s, actor, pid, aid, graph_key)
        except DomainError as error:
            if error.status != 404 or not can_seed:
                raise
            target = empty_graph_target(self, s, actor, pid, aid, graph_key, rid, menu, selection)
            return None, target, None, target
        target = self._target(s, actor, pid, base, origin, rid, self._version(base, revision))
        for change in changes:
            if change.kind == "scenario" and change.menu is not None and (
                change.menu.package_key, change.menu.page_ref
            ) != (target.menu.package_key, target.menu.page_ref):
                raise DomainError("VKS_INVALID_SCOPE", "草案所选菜单已变化，请重新选择菜单", 422)
        return base, origin, revision, target

    def _downstream_label(self, s, actor, pid, selection, change):
        impact = change.impact
        if not selection or not impact.target_scenario_key or impact.target_graph_key == "entry":
            return None
        try:
            loaded = self.graphs._load_selection(s, actor, pid, selection, impact.target_graph_key)
        except DomainError as error:
            if error.status not in (403, 404):
                raise
            return None
        if loaded and any(scene.key == impact.target_scenario_key for scene in loaded[4].scenarios()):
            return loaded[4].graph.menu.label
        return None

    @staticmethod
    def _verified_source(sources, passage):
        pair = sources.get((str(passage.document_revision_id), str(passage.section_revision_id)))
        if pair is None or pair[1].content[passage.start:passage.end] != passage.quote:
            raise DomainError("VKS_INVALID_EVIDENCE", "所选原文与目标资料版本中的准确章节不符", 422)
        return pair

    @staticmethod
    def _refs(groups):
        return list({ref.key: ref for group in groups for ref in group_evidence(group)}.values())

    def _revert_context(self, s, actor, pid, selection, change, release_id=None):
        tree, root = selection
        history = historical_sources(self, s, actor, pid, change, references=True)
        if ref := tree.find(pid, root, "graphs", change.graph_key):
            current = read_record(self, s, actor, pid, tree, ref, change.graph_key)
            self.authoring._validate_links(s, actor, pid, current.origin, current.graph, existing=True, selection=selection)
            version = self._version(current.graph, current.record["revision_id"])
        else:
            current = None
            version = sha(canonical([pid, change.graph_key, None]))
        basis = current or history[0]
        target = self._target(s, actor, pid, basis.graph, basis.origin,
                              release_id or change.target_release_id or basis.graph.release_id, version)
        if current is None:
            # A historical key can be recreated after project restoration, as
            # long as another graph has not since taken over that menu.
            for key, record in tree.records(pid, root, "graphs"):
                menu = graph_revision(self.service, s, pid, record).graph.menu
                if menu.package_key != target.menu.package_key:
                    continue
                _, _, choices = self._release(s, actor, pid, record["release_id"])
                page = self.graphs._menu_page(s, actor, pid, choices, menu)
                if key != change.graph_key and self.graphs._same_menu_slot(page, target.page):
                    raise DomainError("VKS_STATE_CONFLICT", "当前菜单已关联另一张图谱，请核对后重新预览", 409)
        return current, target, history

    def _make_revert_preview(self, s, actor, pid, aid, change, *, target_release_id=None):
        self._analysis(s, actor, pid, aid)
        selection = self.graphs._selected_graphs(s, actor, pid, None, str(aid))
        if not selection:
            raise DomainError("VKS_STATE_CONFLICT", "请先在图谱目录接入版本化图谱", 409)
        current, target, history = self._revert_context(s, actor, pid, selection, change, target_release_id)
        plan = plan_reversion(self, s, actor, pid, selection, current, target, change, history)
        head = s.get(ProjectHead, pid)
        preview = GraphEvolutionPreview(
            id=uuid4(), graph_key=change.graph_key, analysis_set_id=aid, target_release_id=target.release.id,
            base_graph_version=target.existing_version, workspace_generation=head.workspace_generation,
            scope_fingerprint=sha(canonical([target.release.id, target.release.manifest_sha256])),
            groups=[plan.group], can_apply=os.getenv("VKS_GRAPH_EVOLUTION_APPLY", "1") != "0",
        )
        return preview, (current or history[0]).origin, current.graph if current else None

    def _store_preview(self, s, actor, pid, preview, origin, base, *, batch=None):
        draft = preview.model_dump(mode="json")
        if batch is not None:
            draft = {"batch": batch, "preview": draft}
        s.add(GraphEvolutionProposal(
            id=str(preview.id), project_id=pid, actor_id=actor.id, graph_key=preview.graph_key,
            draft=draft, base_release_id=origin.release.id,
            base_evidence=[ref.model_dump(mode="json") for ref in base.evidence] if base else [],
        ))
        return {"id": str(preview.id)}

    def revert_preview(self, actor, pid, revision, form, key):
        change = GraphRevertChange(kind="revert", source_revision_id=revision, **form.model_dump())
        with self.authoring.generator._write_session(pid) as s:
            self.service.require(s, actor, pid, "knowledge:edit")
            analysis = working_analysis(s, pid)
            if not analysis:
                raise missing()

            def create():
                return self._store_preview(s, actor, pid, *self._make_revert_preview(s, actor, pid, analysis.id, change))

            result = self.service.idem(s, actor, pid, "graph.evolution.revert.preview", key, change.model_dump(mode="json"), create)
            return self._load(s, actor, pid, result["id"])[1]

    @staticmethod
    def _preview_repairs(base, groups, alignments, rules):
        repairs = [group for group in groups if group.change.kind == "evidence_repair" and not group.blocked_reason]
        replacements = {group.change.evidence_key: group for group in repairs if group.change.action == "replace"}
        before = affected_fields(base)
        for group in repairs:
            required = [replacements[key] for key in group.change.independent_evidence_keys
                        if key in replacements and alignments[key].current is None]
            group.depends_on = [dependency.id for dependency in required]
            try:
                proposed, _, _ = apply_repairs(base, [*required, group], alignments, rules)
                remaining = affected_fields(proposed)
                group.withdrawn_fields = [row for key, row in before.items() if key not in remaining]
            except DomainError as error:
                if error.status not in (409, 422):
                    raise
                group.blocked_reason = error.message

    def _preview(self, s, actor, pid, form, *, fact=None, facts=None, expected_graph_version=None, max_changes=20):
        self._analysis(s, actor, pid, form.analysis_set_id)
        selected = self.graphs._selected_graphs(s, actor, pid, None, str(form.analysis_set_id))
        base, origin, _, target = self._change_context(
            s, actor, pid, form.analysis_set_id, form.graph_key, form.target_release_id, form.changes, selected,
        )
        if expected_graph_version is not None and target.existing_version != expected_graph_version:
            raise stale()
        changes = [*form.changes, *self._known_alternatives(
            s, actor, pid, form.graph_key, form.target_release_id, form.changes, target.choices,
        )]
        if max_changes is not None and len(changes) > max_changes:
            raise DomainError("VKS_LIMIT_EXCEEDED", f"同一范围的候选与已登记冲突超过 {max_changes} 组，请缩小核对范围", 413)
        ids = {str(value) for change in changes for passage in claim_passages(change)
               for value in (passage.document_revision_id, passage.section_revision_id)}
        sources = {(doc.id, section.id): (doc, section)
                   for doc, _, section in self._sources(s, actor, pid, target.choices, ids)}
        steps = {step.key: step for step in base.steps} if base else {}
        scenes = {scene.key: set(scene.step_keys) for scene in base.scenarios} if base else {}
        effects = EffectIndex(base) if base and any(change.kind == "effect" for change in changes) else None
        has_repairs = any(change.kind == "evidence_repair" for change in changes)
        if has_repairs:
            alignments = inspect_citations(self, s, actor, pid, base, origin, target)
            rules, _ = self._tracked(s, pid, selected, form.graph_key, base)
        groups = []
        for position, change in enumerate(changes):
            if change.kind == "evidence_repair":
                item = alignments.get(change.evidence_key)
                if not item or not item.review:
                    raise missing()
                section = self._verified_source(sources, change.source)[1] if change.source else None
                groups.append(describe_repair(base, change, item, section))
                continue
            if change.kind != "scenario" and change.step_key not in scenes.get(change.scenario_key, ()):
                raise DomainError("VKS_INVALID_INPUT", "所选步骤不在该场景内", 422)
            doc, section = self._verified_source(sources, change.source)
            existing_effects = effects.matching(change) if change.kind == "effect" and effects else ()
            if change.kind in ("scenario", "impact"):
                supporting = {}
                for passage in claim_passages(change):
                    if passage != change.source:
                        _, supporting_section = self._verified_source(sources, passage)
                        supporting[passage_key(passage)] = SupportingPassage(
                            passage=passage, content_sha256=supporting_section.content_sha256,
                        )
                downstream = None
                if change.kind == "impact" and change.impact.target_graph_key != form.graph_key:
                    downstream = self._downstream_label(s, actor, pid, selected, change)
                group = describe_structure(base, form.graph_key, change, section, doc, list(supporting.values()), downstream)
            else:
                group = describe_change(base, change, steps[change.step_key], section, doc, existing_effects=existing_effects)
            if facts:
                group.fact = facts.get(group.id)
            elif fact is not None and change == form.changes[0]:
                group.fact = fact
            # Automatic structured rules were already compared with the current
            # step. Conflict checks above and final combined projection still apply.
            prechecked_rule = (
                max_changes is None and position < len(form.changes) and change.kind == "rule" and change.knowledge_kind
            )
            if not group.blocked_reason and not prechecked_rule:
                try:
                    present = (effects.already_present(group, steps[change.step_key], existing_effects)
                               if change.kind == "effect" and effects else None)
                    if present is None:
                        seed = seed_graph(pid, form.graph_key, target) if base is None else None
                        present = project(base, [group], seed=seed) == base
                    group.already_present = present
                except DomainError as error:
                    if error.status != 413 and not (change.kind in ("scenario", "impact") and error.status in (409, 422)):
                        raise
                    group.blocked_reason = error.message
            groups.append(group)
        if len({group.id for group in groups}) != len(groups):
            raise DomainError("VKS_INVALID_INPUT", "同一候选中包含重复变更", 422)
        link_groups(groups)
        if has_repairs:
            self._preview_repairs(base, groups, alignments, rules)
        head = s.get(ProjectHead, pid)
        preview = GraphEvolutionPreview(
            id=uuid4(), graph_key=form.graph_key, analysis_set_id=form.analysis_set_id,
            target_release_id=form.target_release_id, base_graph_version=target.existing_version,
            scope_fingerprint=sha(canonical([target.release.id, target.release.manifest_sha256])),
            workspace_generation=head.workspace_generation if head else None,
            groups=groups, can_apply=bool(selected) and os.getenv("VKS_GRAPH_EVOLUTION_APPLY", "1") != "0",
        )
        return preview, origin, base

    def _origin_run(self, s, pid, origin):
        if not origin:
            return None
        run = s.get(GraphEvolutionRun, str(origin))
        if not run or run.project_id != pid or not run.scope.get("automatic"):
            raise missing()
        return run

    def create(self, actor, pid, form, key, *, fact: FactRevisionRef | None = None, expected_graph_version=None,
               origin_run_id=None):
        from .graph_evolution_schedule import require_review

        with self.authoring.generator._write_session(pid) as s:
            self._analysis(s, actor, pid, form.analysis_set_id)
            if run := self._origin_run(s, pid, origin_run_id):
                require_review(s, run)

            def create():
                preview, origin, base = self._preview(
                    s, actor, pid, form, fact=fact, expected_graph_version=expected_graph_version,
                )
                if run:
                    preview.origin_run_id = UUID(run.id)
                return self._store_preview(s, actor, pid, preview, origin, base)

            payload = form.model_dump(mode="json")
            if fact is not None:
                payload["fact"] = fact.model_dump(mode="json")
            if run:
                payload["origin_run_id"] = run.id
            result = self.service.idem(s, actor, pid, "graph.evolution.preview", key, payload, create)
            return self._load(s, actor, pid, result["id"])[1]

    def _load(self, s, actor, pid, identity, *, batch_run=None):
        from .graph_evolution_schedule import review_allowed

        self.service.require(s, actor, pid, "knowledge:edit")
        row = s.get(GraphEvolutionProposal, str(identity))
        if not row or row.project_id != pid or row.actor_id != actor.id:
            raise missing()
        batch = row.draft.get("batch")
        if (batch.get("run_id") if batch else None) != batch_run:
            raise missing()
        draft = GraphEvolutionPreview.model_validate(row.draft["preview"] if batch else row.draft)
        self._analysis(s, actor, pid, draft.analysis_set_id)
        original = self._release(s, actor, pid, row.base_release_id)[2]
        choices = self._release(s, actor, pid, draft.target_release_id)[2]
        self._visible(s, actor, pid, original, [GraphEvidenceInput.model_validate(ref) for ref in row.base_evidence])
        self._visible(s, actor, pid, choices, self._refs(draft.groups))
        for group in draft.groups:
            if group.change.kind == "revert":
                historical_sources(self, s, actor, pid, group.change, references=True)
        if any(group.downstream_label for group in draft.groups):
            selection = self.graphs._selected_graphs(s, actor, pid, None, str(draft.analysis_set_id))
            for group in draft.groups:
                if group.downstream_label and self._downstream_label(s, actor, pid, selection, group.change) != group.downstream_label:
                    raise missing()
        draft.applied_group_ids = row.applied
        draft.can_apply &= os.getenv("VKS_GRAPH_EVOLUTION_APPLY", "1") != "0"
        if run := self._origin_run(s, pid, draft.origin_run_id):
            draft.can_apply &= review_allowed(s, run)
        return row, draft

    def get(self, actor, pid, identity):
        with self.graphs.reading.db() as s:
            return self._load(s, actor, pid, identity)[1]

    @staticmethod
    def _rebase_mapping(old, latest, applied, unavailable):
        new = {group.id: group for group in latest.groups}
        mapping = []
        for prior in old.groups:
            group = new.get(prior.id)
            if prior.id in applied:
                state = "previously_applied"
            elif prior.id in unavailable:
                state = unavailable[prior.id]
            elif not group or group.blocked_reason:
                state = "blocked"
            elif group.already_present:
                state = "already_present"
            elif (group.before_fingerprint, set(group.conflict_with), set(group.depends_on)) == (
                prior.before_fingerprint, set(prior.conflict_with), set(prior.depends_on) - set(applied),
            ):
                state = "unchanged"
            else:
                state = "changed"
            mapping.append(GraphRebaseMapping(old_group_id=prior.id, new_group_id=group.id if group else None, state=state))
        return mapping

    def _rebase_edits(self, s, actor, pid, old, applied):
        target_choices = self._release(s, actor, pid, old.target_release_id)[2]
        active_choices = self.graphs._active_choices(s, actor, pid)
        try:
            base, origin, revision = self._base(s, actor, pid, old.analysis_set_id, old.graph_key)
        except DomainError as error:
            if error.status != 404 or not all(group.change.kind == "scenario" for group in old.groups):
                raise
            base = origin = revision = None
        steps = {item.key: item for item in base.steps} if base else {}
        scenes = {item.key: set(item.step_keys) for item in base.scenarios} if base else {}
        evidence_keys = {item.key for item in base.evidence} if base else set()
        changes, unavailable = [], {}
        by_id = {group.id: group for group in old.groups}
        for group in old.groups:
            if group.id in applied:
                continue
            change = group.change
            refs = group_evidence(group)
            if any(len(self.graphs._evidence(s, actor, pid, choice, refs)) != len(refs)
                   for choice in (target_choices, active_choices)):
                unavailable[group.id] = "blocked"
                continue
            if change.kind == "evidence_repair" and change.evidence_key not in evidence_keys:
                unavailable[group.id] = "already_present" if change.action == "withdraw" else "blocked"
                continue
            if getattr(change, "step_key", None) and change.step_key not in scenes.get(change.scenario_key, ()):
                unavailable[group.id] = "blocked"
                continue
            if getattr(change, "requires_rule", False) and group.depends_on and set(group.depends_on) <= set(applied) and all(
                item in by_id and by_id[item].change.kind == "rule"
                and contains_statement(steps[change.step_key].action, rule_text(by_id[item].change)) for item in group.depends_on
            ):
                change = change.model_copy(update={"requires_rule": False})
            changes.append(change)
        if changes:
            form = GraphEvolutionPreviewInput(
                analysis_set_id=old.analysis_set_id, target_release_id=old.target_release_id, graph_key=old.graph_key,
                changes=changes,
            )
            preview, origin, base = self._preview(s, actor, pid, form)
            for group in preview.groups:
                if previous := by_id.get(group.id):
                    group.fact = previous.fact
        else:
            if not base:
                raise DomainError("VKS_STATE_CONFLICT", "当前工作区没有可重新比较的图谱候选", 409)
            target = self._target(s, actor, pid, base, origin, old.target_release_id, self._version(base, revision))
            head = s.get(ProjectHead, pid)
            preview = GraphEvolutionPreview(
                id=uuid4(), graph_key=old.graph_key, analysis_set_id=old.analysis_set_id, target_release_id=old.target_release_id,
                groups=[], workspace_generation=head.workspace_generation if head else None,
                base_graph_version=target.existing_version, can_apply=False,
                scope_fingerprint=sha(canonical([target.release.id, target.release.manifest_sha256])),
            )
        return preview, origin, base, unavailable

    def rebase(self, actor, pid, identity, form, key):
        from .graph_evolution_schedule import require_review

        with self.authoring.generator._write_session(pid) as s:
            row = s.get(GraphEvolutionProposal, identity)
            if not row or (row.project_id, row.actor_id) != (pid, actor.id) or row.draft.get("batch"):
                raise missing()
            old = GraphEvolutionPreview.model_validate(row.draft)
            self._analysis(s, actor, pid, old.analysis_set_id)
            if run := self._origin_run(s, pid, old.origin_run_id):
                require_review(s, run)
            selected = set(form.group_ids)
            reasons = {item.group_id: item for item in form.conflict_resolutions}
            if len(selected) != len(form.group_ids) or len(reasons) != len(form.conflict_resolutions) or (
                not reasons.keys() <= selected <= {item.id for item in old.groups}
            ):
                raise DomainError("VKS_INVALID_INPUT", "重新比较的变更组或冲突理由无效", 422)

            def create():
                unavailable = {}
                if old.groups and old.groups[0].change.kind == "revert":
                    preview, origin, base = self._make_revert_preview(
                        s, actor, pid, old.analysis_set_id, old.groups[0].change, target_release_id=old.target_release_id,
                    )
                else:
                    preview, origin, base, unavailable = self._rebase_edits(s, actor, pid, old, row.applied)
                preview.origin_run_id = old.origin_run_id
                mapping = self._rebase_mapping(old, preview, row.applied, unavailable)
                stable = {item.new_group_id for item in mapping if item.state == "unchanged"}
                included = {group.id for group in preview.groups if group.already_present}
                candidates = {group.id for group in preview.groups if group.id in selected & stable
                              and (not group.conflict_with or group.id in reasons and set(group.conflict_with) <= stable)}
                while True:
                    preserved = {group.id for group in preview.groups if group.id in candidates and (
                        set(group.depends_on) <= (candidates | included) and not candidates.intersection(group.conflict_with)
                    )}
                    if preserved == candidates:
                        break
                    candidates = preserved
                return {
                    **self._store_preview(s, actor, pid, preview, origin, base),
                    "mapping": [item.model_dump(mode="json") for item in mapping],
                    "selected_group_ids": [group.id for group in preview.groups if group.id in preserved],
                    "conflict_resolutions": [reasons[item].model_dump(mode="json") for item in reasons if item in preserved],
                }

            result = self.service.idem(s, actor, pid, "graph.evolution.rebase", key,
                                       {"proposal": identity, **form.model_dump(mode="json")}, create)
            preview = self._load(s, actor, pid, result["id"])[1]
            return GraphRebaseResult(proposal=preview, **{name: value for name, value in result.items() if name != "id"})

    def proposals(self, actor, pid, aid, graph_key, after, limit, *, fact_digest=None):
        with self.graphs.reading.db() as s:
            self._analysis(s, actor, pid, aid)
            query = select(GraphEvolutionProposal.id).where(
                GraphEvolutionProposal.project_id == pid, GraphEvolutionProposal.actor_id == actor.id,
                GraphEvolutionProposal.graph_key == graph_key,
                GraphEvolutionProposal.draft["batch"]["run_id"].as_string().is_(None),
            ).order_by(GraphEvolutionProposal.created_at.desc(), GraphEvolutionProposal.id.desc())
            if fact_digest is not None:
                query = query.where(GraphEvolutionProposal.draft["groups"][0]["fact"]["digest"].as_string() == fact_digest)
            if after:
                cursor = s.get(GraphEvolutionProposal, str(after))
                if not cursor or cursor.actor_id != actor.id or cursor.project_id != pid or cursor.graph_key != graph_key:
                    raise missing()
                query = query.where(tuple_(GraphEvolutionProposal.created_at, GraphEvolutionProposal.id)
                                    < (cursor.created_at, cursor.id))
            items = []
            for identity in s.scalars(query):
                try:
                    items.append(self._load(s, actor, pid, identity)[1])
                except DomainError as error:
                    if error.status not in (403, 404, 409):
                        raise
                    continue
                if len(items) == limit:
                    break
            return items

    def apply(self, actor, pid, identity, form, key):
        with self.authoring.generator._write_session(pid) as s:
            row, preview = self._load(s, actor, pid, identity)
            payload = {"proposal": identity, **form.model_dump(mode="json")}
            def apply_once():
                return self.service.idem(s, actor, pid, "graph.evolution.apply", key, payload,
                                         lambda: self._apply(s, actor, pid, row, preview, form))

            from .integration_requests import REQUEST

            context = REQUEST.get()
            if context and context.explicit_operation and context.verified_sync:
                return self.service.idem(s, actor, pid, "graph.evolution.sync.apply", context.write_key, payload, apply_once)
            return apply_once()

    def _apply(self, s, actor, pid, row, preview, form, *, reconcile=None, preview_only=False,
               expected_projection=None):
        from .graph_evolution_schedule import require_review

        if run := self._origin_run(s, pid, preview.origin_run_id):
            require_review(s, run)
        if not preview_only and os.getenv("VKS_GRAPH_EVOLUTION_APPLY", "1") == "0":
            raise DomainError("VKS_STATE_CONFLICT", "关联图谱变更应用已暂停", 409)
        selection = self.graphs._selected_graphs(s, actor, pid, None, str(preview.analysis_set_id))
        if not preview_only and (not preview.can_apply or not selection):
            raise DomainError("VKS_STATE_CONFLICT", "请先在图谱目录接入版本化图谱", 409)
        head = s.get(ProjectHead, pid)
        if not head or head.workspace_generation != form.workspace_generation or (
            form.base_graph_version, form.workspace_generation, form.scope_fingerprint
        ) != (preview.base_graph_version, preview.workspace_generation, preview.scope_fingerprint):
            raise stale()
        if preview.groups and preview.groups[0].change.kind == "revert":
            return self._apply_revert(s, actor, pid, row, preview, form, selection)
        base, origin, revision, target = self._change_context(
            s, actor, pid, preview.analysis_set_id, preview.graph_key, preview.target_release_id,
            [group.change for group in preview.groups], selection,
        )
        version = target.existing_version
        if (version, sha(canonical([target.release.id, target.release.manifest_sha256]))) != (
            form.base_graph_version, form.scope_fingerprint,
        ):
            raise stale()

        group_ids = set(form.group_ids)
        groups = [group for group in preview.groups if group.id in group_ids]
        if len(group_ids) != len(form.group_ids) or len(groups) != len(group_ids) or (
            row is not None and group_ids.intersection(row.applied)
        ):
            raise DomainError("VKS_INVALID_INPUT", "选择的变更组无效或已经应用", 422)
        known_ids = {group.id for group in preview.groups}
        current_alternatives = self._known_alternatives(
            s, actor, pid, preview.graph_key, preview.target_release_id, [group.change for group in groups], target.choices,
        )
        if any(group_id(change) not in known_ids for change in current_alternatives):
            raise DomainError("VKS_VERSION_CONFLICT", "发现新的冲突依据，请按当前图谱重新比较", 412)
        available_dependencies = group_ids | set(row.applied if row is not None else ()) | {
            group.id for group in preview.groups if group.already_present
        }
        decisions = {decision.group_id: decision for decision in form.conflict_resolutions}
        if len(decisions) != len(form.conflict_resolutions) or decisions.keys() != {
            group.id for group in groups if group.conflict_with
        }:
            raise DomainError("VKS_STATE_CONFLICT", "请为选中的冲突变更填写适用依据及理由", 409)
        alternative_ids = set()
        for group in groups:
            if (group.blocked_reason or group_ids.intersection(group.conflict_with)
                    or set(group.depends_on) - available_dependencies):
                raise DomainError("VKS_STATE_CONFLICT", "选中项包含冲突或缺少依赖组，请返回差异核对", 409)
            if group.id in decisions:
                alternative_ids.update(group.conflict_with)
        alternatives = [group for group in preview.groups if group.id in alternative_ids]
        reviewed = [*groups, *alternatives]
        active = self.graphs._active_choices(s, actor, pid)
        self._visible(s, actor, pid, active, self._refs(reviewed))
        for group in reviewed:
            for passage in claim_passages(group.change):
                chapter = s.get(Revision, str(passage.section_revision_id))
                if chapter.content[passage.start:passage.end] != passage.quote:
                    raise DomainError("VKS_INVALID_EVIDENCE", "所选原文已变化，请重新核对", 422)
        rules, prior_targets = self._tracked(s, pid, selection, preview.graph_key, base)
        transfers = []
        anchored = base
        ordinary = [group for group in groups if group.change.kind != "evidence_repair"]
        repairs = [group for group in groups if group.change.kind == "evidence_repair"]
        if base is not None and (origin.release.id != target.release.id or repairs):
            alignments = inspect_citations(self, s, actor, pid, base, origin, target)
            if repairs:
                anchored, transfers, rules = apply_repairs(base, repairs, alignments, rules)
            anchored, aligned = self._reanchor(
                s, actor, pid, anchored, origin, target, alignments, transfers,
                manual_preview=preview_only or expected_projection is not None,
            )
            transfers.extend(aligned)
        seed = seed_graph(pid, preview.graph_key, target) if base is None else None
        projected = project(anchored, ordinary, seed=seed)
        self.authoring._validate_links(s, actor, pid, target, projected, selection=selection)
        if expected_projection is not None and projected != expected_projection:
            raise stale()
        locations = affected_fields(projected)
        inherited = [row for row in prior_targets if (
            location := locations.get((row.element_kind, row.element_key))
        ) and row.evidence_key in location.remaining_evidence_keys]
        targets = list({(row.fact.digest, row.element_kind, row.element_key, row.field_path): row
                        for row in (*inherited, *fact_targets(projected, ordinary))}.values())
        snapshot = GraphEvolutionSnapshot(
            receipt_id=uuid4(), base_graph_version=version, groups=groups,
            conflict_resolutions=list(decisions.values()), alternative_groups=alternatives, fact_targets=targets,
            evidence_transfers=transfers, published_rules=rules_after(projected, ordinary, rules),
        )
        if preview_only:
            _encode_snapshot(snapshot)
            if projected != base:
                encode_graph_archive(self.authoring._proposal(actor, target, projected))
            return base, projected
        resolved = reconcile(base, projected, ordinary) if reconcile and projected != base else None
        return self._finish_apply(s, actor, pid, row, preview, revision, target, projected, snapshot,
                                  changed=projected != base, resolved_gaps=resolved)

    def _apply_revert(self, s, actor, pid, row, preview, form, selection):
        [group] = preview.groups
        if form.group_ids != [group.id] or group.id in row.applied or form.conflict_resolutions:
            raise DomainError("VKS_INVALID_INPUT", "请选择一次完整的图谱恢复差异", 422)
        current, target, history = self._revert_context(s, actor, pid, selection, group.change, preview.target_release_id)
        if (target.existing_version, sha(canonical([target.release.id, target.release.manifest_sha256]))) != (
            form.base_graph_version, form.scope_fingerprint,
        ):
            raise stale()
        plan = plan_reversion(self, s, actor, pid, selection, current, target, group.change, history)
        if plan.group.blocked_reason:
            raise DomainError("VKS_STATE_CONFLICT", plan.group.blocked_reason, 409)
        if plan.group.before_fingerprint != group.before_fingerprint or group.blocked_reason:
            raise stale()
        revision = UUID(current.record["revision_id"]) if current else None
        rules, targets = self._revert_metadata(s, pid, selection[0], current, plan)
        snapshot = GraphEvolutionSnapshot(
            receipt_id=uuid4(), base_graph_version=target.existing_version, groups=[plan.group],
            fact_targets=targets, evidence_transfers=plan.transfers, published_rules=rules,
        )
        return self._finish_apply(
            s, actor, pid, row, preview, revision, target, plan.graph, snapshot,
            changed=not plan.group.already_present, history_refs=plan.refs,
        )

    def _revert_metadata(self, s, pid, tree, current, plan):
        graph = plan.graph
        proven = {item.key: item.claim for item in graph.evidence}
        steps = {item.key: item for item in graph.steps}
        by_kind = {kind: {item.key: item for item in getattr(graph, collection)}
                   for collection, (kind, _) in COLLECTIONS.items() if kind != "gap"}
        rules, targets = {}, {}
        for source in filter(None, (current, *plan.sources)):
            prior_rules, prior_targets = self._tracked_from_ref(s, pid, tree, source.ref, graph.graph_key, source.graph)
            claims = {item.key: item.claim for item in source.graph.evidence}
            verified = {key for key in claims if claims[key] == proven.get(key)}
            supported = set()
            for item in prior_rules:
                step = steps.get(item.step_key)
                if item.evidence_key in verified and step and item.evidence_key in step.evidence_keys and (
                    contains_statement(step.action, item.statement)
                ):
                    rules.setdefault((item.step_key, item.evidence_key, item.statement), item)
                    supported.add((item.step_key, item.evidence_key))
            for item in prior_targets:
                node = by_kind.get(item.element_kind, {}).get(item.element_key)
                if item.evidence_key not in verified or not node or item.evidence_key not in node.evidence_keys:
                    continue
                name = next(collection for collection, pair in COLLECTIONS.items() if item.element_kind == pair[0])
                previous = source.records(name).get(item.element_key)
                value = node.model_dump(mode="json").get(item.field_path)
                if previous and (item.field_path == "evidence_keys" or value == previous.get(item.field_path) or (
                    item.field_path == "action" and (item.element_key, item.evidence_key) in supported
                )):
                    targets.setdefault((item.fact.digest, item.element_kind, item.element_key, item.field_path), item)
        return list(rules.values()), list(targets.values())

    def _finish_apply(self, s, actor, pid, row, preview, revision, target, projected, snapshot, *, changed,
                      history_refs=None, resolved_gaps=None):
        commit = None
        if changed:
            proposal = self.authoring._proposal(actor, target, projected)
            for linked in snapshot.fact_targets:
                s.add(GraphEvolutionFactTarget(
                    project_id=pid, graph_revision_id=str(proposal.preview_id), graph_key=preview.graph_key,
                    fact_id=linked.fact.id, fact_digest=linked.fact.digest, element_kind=linked.element_kind,
                    element_key=linked.element_key, field_path=linked.field_path,
                ))
            evolution_hash = self.service.objects.put(s, _encode_snapshot(snapshot)).hash
            commit = self.authoring.generator._publish(
                pid, target, [proposal], session=s, actor=actor, evolution_hash=evolution_hash,
                history_refs=history_refs, resolved_gaps=resolved_gaps,
            )
            revision = proposal.preview_id
        row.applied = [*row.applied, *(group.id for group in snapshot.groups)]
        return GraphEvolutionReceipt(
            receipt_id=snapshot.receipt_id, revision_id=revision, commit_id=commit["commit_id"] if commit else None,
            applied_group_ids=[group.id for group in snapshot.groups],
            remaining_group_ids=[group.id for group in preview.groups if group.id not in row.applied],
            changed=changed,
        ).model_dump(mode="json")

    def facts(self, actor, pid, graph_key, aid, release_id, *, expected_revision=None):
        with self.graphs.reading.db() as s:
            self.service.require(s, actor, pid)
            aid = str(aid) if aid else None
            rid = str(release_id) if release_id else None
            selection = self.graphs._selected_graphs(s, actor, pid, rid, aid)
            if not selection:
                if expected_revision:
                    raise missing()
                return None
            tree, root = selection
            ref = tree.find(pid, root, "graphs", graph_key)
            if not ref:
                if expected_revision:
                    raise missing()
                return None
            record = tree.record(ref)
            if expected_revision and record["revision_id"] != str(expected_revision):
                raise missing()
            stored = graph_revision(self.service, s, pid, record)
            content = record.get("evolution_hash")
            if not content:
                return None
            _, _, choices = graph_origin(self.graphs, s, actor, pid, record["release_id"])
            self._visible(s, actor, pid, choices, stored.inputs)
            facts = self._snapshot(s, record)
            self._visible(s, actor, pid, choices, self._refs(facts.alternative_groups))
            origins = defaultdict(list)
            for item in facts.evidence_transfers:
                origins[item.origin_release_id].append(item.original)
            for origin_id, references in origins.items():
                self._visible(s, actor, pid, self._release(s, actor, pid, origin_id)[2], references)
            for group in facts.groups:
                if group.change.kind == "revert":
                    historical_sources(
                        self, s, actor, pid, group.change, references=True, retained_refs=record.get("history_graph_refs", ()),
                    )
                    if previous := record.get("previous_graph_ref"):
                        read_record(self, s, actor, pid, tree, previous, graph_key)
                if group.downstream_label and self._downstream_label(s, actor, pid, selection, group.change) != group.downstream_label:
                    raise missing()
            return facts


def install_graph_evolution(app, service, actor, envelope):
    from .graph_evolution_discovery import install_graph_discoveries
    from .graph_evolution_issues import install_graph_issues
    from .graph_evolution_runs import install_graph_runs

    evolution = GraphEvolution(BusinessGraphService(service))
    prefix = "/api/v5/projects/{pid}/graph-evolution"
    Principal = Annotated[Actor, Depends(actor)]
    RequestKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=90)]

    @app.get(prefix + "/workspace", response_model=PrototypeEnvelope[EvolutionWorkspace])
    def graph_evolution_workspace(pid: UUID, request: Request, a: Principal, analysis_set_id: UUID | None = None):
        return envelope(request, evolution.workspace(a, str(pid), analysis_set_id))

    @app.get(prefix + "/menus", response_model=PrototypeEnvelope[EvolutionMenuPage])
    def graph_evolution_menus(pid: UUID, analysis_set_id: UUID, target_release_id: UUID, request: Request, a: Principal):
        return envelope(request, evolution.menus(a, str(pid), analysis_set_id, target_release_id))

    @app.get(prefix + "/evidence-changes/{graph_key}", response_model=PrototypeEnvelope[EvidenceReviewPage])
    def graph_evolution_evidence_changes(
        pid: UUID, graph_key: GraphKey, analysis_set_id: UUID, target_release_id: UUID, request: Request, a: Principal,
    ):
        return envelope(request, evolution.evidence_changes(a, str(pid), analysis_set_id, target_release_id, graph_key))

    @app.get(prefix + "/sources", response_model=PrototypeEnvelope[EvolutionSourcePage])
    def graph_evolution_sources(
        pid: UUID, analysis_set_id: UUID, request: Request, a: Principal, target_release_id: UUID | None = None,
        graph_key: GraphKey | None = None, after: UUID | None = None, limit: Annotated[int, Query(ge=1, le=100)] = 30,
        query: Annotated[str, Query(max_length=200)] = "",
    ):
        return envelope(request, evolution.sources(a, str(pid), analysis_set_id, target_release_id,
                                                  graph_key, after, limit, query.strip()))

    @app.get(prefix + "/sources/{document_id}/{section_id}", response_model=PrototypeEnvelope[EvolutionSourceText])
    def graph_evolution_source(
        pid: UUID, analysis_set_id: UUID, document_id: UUID, section_id: UUID, request: Request, a: Principal,
        target_release_id: UUID | None = None, offset: Annotated[int, Query(ge=0)] = 0,
    ):
        return envelope(request, evolution.source_text(a, str(pid), analysis_set_id, target_release_id,
                                                      document_id, section_id, offset))

    @app.post(prefix + "/proposals", response_model=PrototypeEnvelope[GraphEvolutionPreview], status_code=201)
    def create_graph_evolution_proposal(
        pid: UUID, form: GraphEvolutionPreviewInput, key: RequestKey, request: Request, a: Principal,
    ):
        return envelope(request, evolution.create(a, str(pid), form, key))

    @app.get(prefix + "/proposals", response_model=PrototypeEnvelope[list[GraphEvolutionPreview]])
    def list_graph_evolution_proposals(
        pid: UUID, analysis_set_id: UUID, graph_key: GraphKey, request: Request, a: Principal,
        after: UUID | None = None, limit: Annotated[int, Query(ge=1, le=30)] = 10,
        fact_digest: GraphDigest | None = None,
    ):
        return envelope(request, evolution.proposals(a, str(pid), analysis_set_id, graph_key, after, limit, fact_digest=fact_digest))

    @app.get(prefix + "/proposals/{proposal_id}", response_model=PrototypeEnvelope[GraphEvolutionPreview])
    def get_graph_evolution_proposal(pid: UUID, proposal_id: UUID, request: Request, a: Principal):
        return envelope(request, evolution.get(a, str(pid), proposal_id))

    @app.post(prefix + "/proposals/{proposal_id}/apply", response_model=PrototypeEnvelope[GraphEvolutionReceipt])
    def apply_graph_evolution_proposal(
        pid: UUID, proposal_id: UUID, form: GraphEvolutionApply, key: RequestKey, request: Request, a: Principal,
    ):
        return envelope(request, evolution.apply(a, str(pid), str(proposal_id), form, key))

    @app.post(prefix + "/proposals/{proposal_id}/rebase", response_model=PrototypeEnvelope[GraphRebaseResult], status_code=201)
    def graph_evolution_rebase(
        pid: UUID, proposal_id: UUID, form: GraphRebaseInput, key: RequestKey, request: Request, a: Principal,
    ):
        return envelope(request, evolution.rebase(a, str(pid), str(proposal_id), form, key))

    @app.get(prefix + "/facts/{graph_key}", response_model=PrototypeEnvelope[GraphEvolutionSnapshot | None])
    def graph_evolution_facts(
        pid: UUID, graph_key: GraphKey, request: Request, a: Principal,
        analysis_set_id: UUID | None = None, release_id: UUID | None = None,
    ):
        if bool(analysis_set_id) == bool(release_id):
            raise DomainError("VKS_INVALID_SCOPE", "请选择一个图谱读取范围", 422)
        return envelope(request, evolution.facts(a, str(pid), graph_key, analysis_set_id, release_id))

    @app.get(prefix + "/revisions/{revision_id}/facts", response_model=PrototypeEnvelope[GraphEvolutionSnapshot | None])
    def graph_evolution_revision_facts(
        pid: UUID, revision_id: UUID, graph_key: GraphKey, request: Request, a: Principal,
        analysis_set_id: UUID | None = None, release_id: UUID | None = None,
    ):
        if bool(analysis_set_id) == bool(release_id):
            raise DomainError("VKS_INVALID_SCOPE", "请选择包含该修订的工作区或保存版", 422)
        snapshot = evolution.facts(a, str(pid), graph_key, analysis_set_id, release_id, expected_revision=revision_id)
        return envelope(request, snapshot)

    @app.post(prefix + "/revisions/{revision_id}/revert-preview",
              response_model=PrototypeEnvelope[GraphEvolutionPreview], status_code=201)
    def graph_evolution_revert_preview(pid: UUID, revision_id: UUID, form: GraphRevertInput, key: RequestKey,
                                       request: Request, a: Principal):
        return envelope(request, evolution.revert_preview(a, str(pid), revision_id, form, key))

    install_graph_issues(app, evolution, actor, envelope, prefix)
    install_graph_runs(app, evolution, actor, envelope, prefix)
    install_graph_discoveries(app, evolution, actor, envelope, prefix)
    from .graph_offline_replay import install_graph_replay

    install_graph_replay(app, evolution, actor, envelope, prefix)
