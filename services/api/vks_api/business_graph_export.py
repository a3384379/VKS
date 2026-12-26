"""Project saved Studio graphs onto the exact contents of one offline library."""

import re
from collections import defaultdict
from functools import cache
from hashlib import sha256

from sqlalchemy import select

from .business_graph_contracts import GraphEvidence
from .business_graph_generation import load_active_graph_revisions, load_generated_graph
from .business_graphs import BusinessGraphService, can_read_impact_target, load_impact_sidecar, load_saved_graph
from .exports import allow_artifact
from .interactive_targets import package_root_ids
from .materials import MaterialTrash
from .models import Artifact, Entity, Revision
from .prototype_menu import menu_position_lookup
from .service import DomainError


def _offline_page(label, page):
    return {
        "label": label,
        "package_id": page.package["id"],
        "route": page.page["route"],
        "frame_path": page.page["frame_path"],
    }


def project_business_graphs(
    service, s, actor, pid, release, choices, documents, prototypes, bindings,
    *, include_linked_graphs=False, frozen_graphs=None, linked_graphs=None, dependencies=None,
    include_documents=True, include_prototype=True, versioned_graphs=False,
    allow_historical=False, historical_section=None, origins=None, caps, supplement_sections=None,
):
    if not prototypes or (frozen_graphs == {} and not linked_graphs):
        return []
    from .versioning.models import ProjectHead

    # Only a current workspace export follows reversible scene edits. A named
    # release can share its commit and all graph keys with the current head.
    head = s.get(ProjectHead, pid) if not getattr(frozen_graphs, "named_snapshot", True) else None
    workspace = head is not None and head.head_commit_id == release.id
    graphs = BusinessGraphService(service)
    registry = graphs._registry(pid) if frozen_graphs is None else []
    if frozen_graphs is not None:
        exact_keys = {key for (_origin, key) in frozen_graphs}
        exact_keys.update(key for _origin, key in linked_graphs or ())
    else:
        legacy = load_saved_graph(graphs.directory, pid, release)
        active = load_active_graph_revisions(graphs.directory, release.id, session=s)
        exact_keys = set(active.revisions) if active else set()
        for storage in ("generated", "releases"):
            exact_keys.update(
                path.stem for path in (graphs.directory / storage / release.id).glob("*.json")
                if re.fullmatch(r"[a-z][a-z0-9_-]{0,95}", path.stem)
            )
        if legacy:
            exact_keys.add(legacy.graph_key)

    if not exact_keys and not (include_linked_graphs and registry):
        return []

    packages = {item["id"] for item in prototypes}
    by_binding = {item["id"]: item for item in bindings}
    sections_by_document = {doc["id"]: {section["id"] for section in doc["sections"]} for doc in documents}
    sections_by_document.update(supplement_sections or {})
    document_sections = {(did, sid) for did, sections in sections_by_document.items() for sid in sections}
    registry_by_key = {row.graph_key: row for row in registry}
    graph_keys = dict.fromkeys((*registry_by_key, *sorted(exact_keys))) if include_linked_graphs else sorted(exact_keys)

    prior_releases = []
    indexes = {}
    if include_linked_graphs and registry:
        release_ids = graphs._workspace_releases(s, pid)
        withdrawn = set(s.scalars(select(MaterialTrash.target_id).where(
            MaterialTrash.project_id == pid, MaterialTrash.kind.in_(("version", "purged_version")),
        )))
        prior_releases = [rid for rid in release_ids[release_ids.index(release.id) + 1:] if rid not in withdrawn]
        indexes = {rid: load_active_graph_revisions(graphs.directory, rid, session=s) for rid in prior_releases}

    pinned_evidence = defaultdict(set)
    for (rid, _), archive in {**(linked_graphs or {}), **(frozen_graphs or {})}.items():
        if rid == release.id:
            continue
        refs = [*archive.graph.evidence, *getattr(archive, "inputs", ())]
        if fallback := getattr(archive, "fallback_graph", None):
            refs.extend(fallback.evidence)
        pinned_evidence[rid].update(
            str(revision_id) for ref in refs for revision_id in (ref.document_revision_id, ref.section_revision_id)
        )

    @cache
    def package_entities():
        return set(package_root_ids(service, s, pid))

    @cache
    def source_scope(rid):
        if rid == release.id:
            return release, choices
        analysis, saved = graphs.reading.baseline(s, actor, pid, release_id=rid, graph=True)
        try:
            if rid in pinned_evidence and getattr(saved, "graph_read", False):
                roots = package_entities()
                rows = graphs.reading.revision_rows(s, pinned_evidence[rid], metadata_only=True)
                wanted = roots | {row.entity_id for row in rows if row.project_id == pid}
                selected = saved.selections_for(saved.state_tree, wanted)
                if roots.intersection(selected):
                    return saved, selected
                # Legacy prototypes may be attached through non-package entities.
            selected, _ = graphs.reading.selections(s, analysis, saved)
        except DomainError as error:
            if error.code != "VKS_INTEGRITY_ERROR":
                raise
            return saved, {}
        return saved, selected

    @cache
    def pages(rid):
        _, selected = source_scope(rid)
        by_ref, by_slot = {}, {}
        for row in graphs.previews._html_pages(s, actor, pid, selected):
            if rid == release.id and row.package["id"] not in packages:
                continue
            for key in {row.package.get("package_key") or row.package["id"], row.package["id"]}:
                by_ref[key, row.page["page_ref"]] = row
                slot = (key, row.page["route"], tuple(row.page["frame_path"]))
                # Never guess which target to open when the slot is not unique.
                by_slot[slot] = None if slot in by_slot else row
        return by_ref, by_slot

    @cache
    def source_revision_ids(rid):
        return set(source_scope(rid)[1].values())

    @cache
    def equivalent_export_document(rid, did):
        if rid == release.id:
            return None
        source = s.get(Revision, did)
        if not source or not source.artifact_id or source.metadata_json.get("status") == "removed":
            return None
        target_id = choices.get(source.entity_id)
        sections = sections_by_document.get(target_id)
        if target_id == did or not sections:
            return None
        target = s.get(Revision, target_id)
        _, selected = source_scope(rid)
        if (
            not target or target.entity_id != source.entity_id or target.artifact_id != source.artifact_id
            or target.content != source.content or target.metadata_json.get("status") == "removed"
            or selected.get(source.entity_id) != did or not service._visible_revision(s, actor, pid, source)
        ):
            return None
        entity = s.get(Entity, source.entity_id)
        if entity is None or entity.type != "document":
            return None
        # The saved graph keeps its original evidence. Only a checked, unchanged
        # document and the same exact chapter can point into this export.
        try:
            shared_sections = graphs.links.documents.section_members(s, entity, source, sections)
        except DomainError as error:
            if error.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
                raise
            return None
        return target, shared_sections & source_revision_ids(rid), source.name

    def equivalent_sections(rid, did):
        match = equivalent_export_document(rid, did)
        return match[1] if match else ()

    @cache
    def evidence_record(rid, did, sid, digest):
        if (did, sid) in document_sections:
            doc, section = s.get(Revision, did), s.get(Revision, sid)
            _, selected = source_scope(rid)
            if (
                doc and section and section.content_sha256 == digest
                and selected.get(doc.entity_id) == did and selected.get(section.entity_id) == sid
                and not any(row.metadata_json.get("status") == "removed" for row in (doc, section))
            ):
                return did, doc.name, section.name, doc.name
            return None

        equivalent = equivalent_export_document(rid, did)
        if equivalent is None or sid not in equivalent[1]:
            return None
        doc, _, original_name = equivalent
        section = s.get(Revision, sid)
        _, selected = source_scope(rid)
        if (
            section and section.content_sha256 == digest
            and selected.get(section.entity_id) == sid and choices.get(section.entity_id) == sid
            and section.metadata_json.get("status") != "removed" and service._visible_revision(s, actor, pid, section)
        ):
            return doc.id, doc.name, section.name, original_name
        return None

    def evidence(rid, refs, *, remap=True, used=None):
        visible = {}
        historical_refs = []
        for ref in refs:
            if found := evidence_record(rid, str(ref.document_revision_id), str(ref.section_revision_id), ref.content_sha256):
                document_id, document_label, label, original_name = found
                if used is not None:
                    used.update((str(ref.document_revision_id), str(ref.section_revision_id)))
                if not remap:
                    document_id, document_label = ref.document_revision_id, original_name
                visible[ref.key] = GraphEvidence(
                    key=ref.key, label=label, document_label=document_label, claim=ref.claim,
                    document_revision_id=document_id, section_revision_id=ref.section_revision_id,
                )
            elif rid != release.id and allow_historical:
                historical_refs.append(ref)
        if historical_refs:
            _, selected = source_scope(rid)
            wanted = {
                str(revision_id) for ref in historical_refs
                for revision_id in (ref.document_revision_id, ref.section_revision_id)
            }
            rows = graphs.links._rows(s, actor, pid, selected, types={"document", "section"}, revision_ids=wanted)
            allowed = [
                (entity, row) for entity, row in rows
                if allow_artifact(s.get(Artifact, row.artifact_id) if row.artifact_id else None, caps, s)
            ]
            historical = graphs._project_evidence(s, allowed, historical_refs)
            if used is not None:
                used.update(
                    str(revision_id) for ref in historical.values()
                    for revision_id in (ref.document_revision_id, ref.section_revision_id)
                )
            visible.update(historical)
        return visible

    selected_graphs = {}
    frozen_candidates = {}
    for rid, key in dict.fromkeys([*(frozen_graphs or ()), *(linked_graphs or ())]):
        frozen_candidates.setdefault(key, []).append(rid)

    def load_candidate(rid, key, registration):
        if rid != release.id and withdrawn_origin(rid):
            return None
        saved, selected = source_scope(rid)
        if not selected:
            return None

        def resolve_menu(menu):
            ref = str(menu.package_key), menu.page_ref
            # Page references pin the exact artifact and prototype revision.
            source_page = pages(rid)[0].get(ref)
            if not source_page:
                return None
            page = pages(release.id)[0].get(ref)
            if not page and (versioned_graphs or linked_graphs and (rid, key) in linked_graphs):
                slot = ref[0], source_page.page["route"], tuple(source_page.page["frame_path"])
                page = pages(release.id)[1].get(slot)
            if not page:
                return None
            if registration and rid != release.id:
                registered_key = str(registration.menu.package_key)
                registered_ref = registration.menu.page_ref
                if ref[0] != registered_key or (
                    (registered_key, registered_ref) in pages(release.id)[0] and menu.page_ref != registered_ref
                ):
                    return None
                if menu.page_ref not in (registered_ref, registration.source_page_ref):
                    return None
            return page

        used = set()
        loaded = graphs._project_graph(
            (frozen_graphs.get((rid, key)) or (linked_graphs or {}).get((rid, key))) if frozen_graphs is not None else
            load_generated_graph(graphs.directory, pid, saved, key, session=s, objects=service.objects),
            lambda: load_saved_graph(graphs.directory, pid, saved, key) if frozen_graphs is None else None,
            lambda refs: evidence(rid, refs, used=used),
            resolve_menu,
            lambda: load_impact_sidecar(graphs.directory, pid, saved, key) if frozen_graphs is None else None,
        )
        if loaded and dependencies is not None:
            dependencies.update(used)
            if rid != release.id and origins is not None:
                origins.add(rid)
        return (saved, *loaded) if loaded else None

    @cache
    def withdrawn_origin(rid):
        return any(s.get(MaterialTrash, (pid, kind, rid)) for kind in ("version", "purged_version"))

    for key in graph_keys:
        registration = registry_by_key.get(key)
        candidates = [release.id] if frozen_graphs is None else frozen_candidates[key]
        if registration and prior_releases:
            candidates.extend(graphs._linked_release_ids(prior_releases, registration, indexes=indexes))
        for rid in candidates:
            if loaded := load_candidate(rid, key, registration):
                selected_graphs[key] = loaded
                break

    from .business_graph_supplements import GraphSupplements, GraphSupplementTarget

    def scene_results(saved, projection):
        def resolve_prototype(ref):
            if ref.page_ref:
                key = str(ref.package_key), ref.page_ref
                return ref if key in pages(release.id)[0] and key in pages(saved.id)[0] else None
            binding = by_binding.get(str(ref.binding_id))
            if binding:
                target = binding["target"]
                exported = pages(release.id)[1].get(
                    (str(ref.package_key), target["route"], tuple(target.get("frame_path", ())))
                )
                if (
                    exported and exported.package["id"] == binding["package_id"]
                    and (str(ref.package_key), exported.page["page_ref"]) in pages(saved.id)[0]
                ):
                    return ref
            return None

        def resolve_impact(impact):
            target = selected_graphs.get(impact.target_graph_key)
            return bool(target and (versioned_graphs or target[0].id == saved.id) and can_read_impact_target(impact, target[2]))

        from .graph_governance import governed
        result = []
        for scene in projection.scenarios():
            view, selected = governed(service, pid, projection, scene) if workspace else (projection, scene)
            result.append(view.scenario(selected, resolve_prototype, resolve_impact))
        return result

    rendered, gap_targets = [], []
    for saved, source_page, projection in selected_graphs.values():
        graph = projection.graph
        scenarios = scene_results(saved, projection)
        gaps = {gap.key: gap for scene in scenarios for gap in scene.gaps}
        record = getattr(frozen_graphs, "selections", {}).get((saved.id, graph.graph_key))
        if record:
            from .business_graphs import selected_gap_status, stale_gap_inputs, supplement_refs
            from .graph_review_sources import needs_recheck, resolve_review_refs

            changed = set()
            readable = projection.evidence | resolve_review_refs(
                graphs, s, actor, pid, choices, supplement_refs(record),
                changed=changed, allowed_pairs=document_sections,
            )
            from .graph_review_validation import live_checks

            failures = live_checks(
                graphs, s, actor, pid, graph, record, choices, readable, gaps.values(), allowed_pairs=document_sections,
            ) if not frozen_graphs.named_snapshot else {}
            selected_ids = set(choices.values()) if not frozen_graphs.named_snapshot else None
            pending = GraphSupplements(graphs).pending_reviews(
                s, actor, pid, graph, record, choices,
            ) if selected_ids is not None else set()
            for gap in gaps.values():
                if (gap.key in pending or needs_recheck(record.get("gap_judgments", {}).get(gap.key), readable, changed)
                        or (selected_ids is not None and stale_gap_inputs(record, gap, readable, selected_ids))):
                    gap.status = "待验证"
                    continue
                gap.status = selected_gap_status(
                    record, gap, readable, frozen=frozen_graphs.named_snapshot,
                )
                if gap.key in failures:
                    gap.status = "未补资料" if failures[gap.key] == "source_unproven" else "待验证"
        rendered.append((saved, source_page, graph, scenarios, gaps))
        if gaps:
            # Coverage was assessed against the saved graph's original evidence,
            # even when equivalent document metadata was reissued for this export.
            original_evidence = evidence(saved.id, graph.evidence, remap=False)
            gap_targets.append(GraphSupplementTarget(
                saved, graph.graph_key, graph.menu.page_ref, list(gaps.values()), projection.gap_evidence(original_evidence),
                projection=projection,
            ))

    if gap_targets and frozen_graphs is None:
        GraphSupplements(graphs).apply_statuses(
            s, actor, pid, gap_targets, allowed_sections=document_sections, equivalent_sections=equivalent_sections,
        )

    payload = []
    menu_position = menu_position_lookup(service, s)
    for saved, source_page, graph, scenarios, gaps in rendered:
        rendered_scenes = []
        original_by_key = {ref.key: ref for ref in graph.evidence}
        for scene in scenarios:
            if include_documents:
                from .graph_editions import project
                scene = scene.model_copy(update={"steps": project(
                    service, pid, graph, scene, scene.steps, {e.key: e for e in scene.evidence},
                )})
            rendered = scene.model_dump(mode="json")
            rendered["gaps"] = [
                gaps[gap.key].model_dump(mode="json") for gap in scene.gaps if gaps[gap.key].status != "已核实"
            ]
            if not include_documents:
                rendered["evidence"] = []
                for field in ("steps", "transitions", "effects", "impacts"):
                    for item in rendered[field]:
                        item["evidence_keys"] = []
            else:
                for source in rendered["evidence"]:
                    original = original_by_key[source["key"]]
                    original_pair = str(original.document_revision_id), str(original.section_revision_id)
                    pair = source["document_revision_id"], source["section_revision_id"]
                    section = s.get(Revision, original_pair[1])
                    if section.content_sha256 == original.content_sha256:
                        source["origin"] = {
                            "source_release_id": str(saved.id),
                            "document_revision_id": original_pair[0],
                            "section_revision_id": original_pair[1],
                            "revision_fingerprint": original.content_sha256,
                            "body_sha256": sha256(section.content.encode("utf-8")).hexdigest(),
                            "relation_to_readable": "same_revision" if original_pair == pair else "verified_equivalent",
                        }
                    if historical_section is not None and pair[0] in (supplement_sections or {}) and pair in document_sections:
                        # Use the selected document for equivalent revisions, not
                        # the original graph release's references or attachments.
                        historical_section(release, choices, *pair)
                    elif historical_section is not None and pair not in document_sections:
                        historical_section(saved, source_scope(saved.id)[1], *pair)
            for module in rendered["modules"]:
                refs = []
                for ref in module["prototype_refs"] if include_prototype else ():
                    if ref["page_ref"]:
                        page = pages(release.id)[0][ref["package_key"], ref["page_ref"]]
                        refs.append(_offline_page(ref["label"], page))
                    else:
                        binding = by_binding[ref["binding_id"]]
                        target = binding["target"]
                        refs.append({
                            "label": ref["label"], "package_id": binding["package_id"],
                            **({"target_label": target["label"]} if "label" in target else {}),
                            **{key: target[key] for key in ("route", "frame_path", "selector", "state", "open_steps")
                               if key in target},
                        })
                module["prototype_refs"] = refs
            rendered_scenes.append(rendered)
        scene_keys = {scene.key for scene in scenarios}
        payload.append({
            "graph_key": graph.graph_key,
            "title": graph.title,
            "release_no": saved.release_no,
            "source_release_id": str(saved.id),
            "default_scenario_key": graph.default_scenario_key if graph.default_scenario_key in scene_keys
            else scenarios[0].key,
            "menu": _offline_page(graph.menu.label, source_page) if include_prototype else {"label": graph.menu.label},
            "scenarios": rendered_scenes,
            **menu_position(source_page),
        })
    return payload
