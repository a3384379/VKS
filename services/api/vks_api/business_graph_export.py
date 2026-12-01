"""Project saved Studio graphs onto the exact contents of one offline library."""

import re
from functools import cache

from sqlalchemy import select

from .business_graph_contracts import GraphEvidence
from .business_graph_generation import load_active_graph_revisions, load_generated_graph
from .business_graphs import BusinessGraphService, can_read_impact_target, load_impact_sidecar, load_saved_graph
from .models import Revision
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
    service, s, actor, pid, release, choices, documents, prototypes, bindings, *, include_linked_graphs=False,
):
    if not prototypes or not documents:
        return []
    graphs = BusinessGraphService(service)
    registry = graphs._registry(pid)
    legacy = load_saved_graph(graphs.directory, pid, release)
    active = load_active_graph_revisions(graphs.directory, release.id)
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
    document_sections = {
        (doc["id"], section["id"]) for doc in documents for section in doc["sections"]
    }
    registry_by_key = {row.graph_key: row for row in registry}
    graph_keys = dict.fromkeys((*registry_by_key, *sorted(exact_keys))) if include_linked_graphs else sorted(exact_keys)

    prior_releases = []
    indexes = {}
    if include_linked_graphs and registry:
        from .materials import MaterialTrash

        release_ids = graphs._workspace_releases(s, pid)
        withdrawn = set(s.scalars(select(MaterialTrash.target_id).where(
            MaterialTrash.project_id == pid, MaterialTrash.kind.in_(("version", "purged_version")),
        )))
        prior_releases = [rid for rid in release_ids[release_ids.index(release.id) + 1:] if rid not in withdrawn]
        indexes = {rid: load_active_graph_revisions(graphs.directory, rid) for rid in prior_releases}

    @cache
    def source_scope(rid):
        if rid == release.id:
            return release, choices
        analysis, saved = graphs.reading.baseline(s, actor, pid, release_id=rid)
        try:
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
    def evidence_record(rid, did, sid, digest):
        if (did, sid) not in document_sections:
            return None
        doc, section = s.get(Revision, did), s.get(Revision, sid)
        _, selected = source_scope(rid)
        if (
            doc and section and section.content_sha256 == digest
            and selected.get(doc.entity_id) == did and selected.get(section.entity_id) == sid
            and not any(row.metadata_json.get("status") == "removed" for row in (doc, section))
        ):
            return doc.name, section.name
        return None

    def evidence(rid, refs):
        visible = {}
        for ref in refs:
            if found := evidence_record(rid, str(ref.document_revision_id), str(ref.section_revision_id), ref.content_sha256):
                visible[ref.key] = GraphEvidence(
                    key=ref.key, label=found[1], document_label=found[0], claim=ref.claim,
                    document_revision_id=ref.document_revision_id, section_revision_id=ref.section_revision_id,
                )
        return visible

    selected_graphs = {}

    def load_candidate(rid, key, registration):
        saved, selected = source_scope(rid)
        if not selected:
            return None

        def resolve_menu(menu):
            ref = str(menu.package_key), menu.page_ref
            # Page references pin the exact artifact and prototype revision.
            page = pages(release.id)[0].get(ref)
            if not page or ref not in pages(rid)[0]:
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

        loaded = graphs._project_graph(
            load_generated_graph(graphs.directory, pid, saved, key),
            lambda: load_saved_graph(graphs.directory, pid, saved, key),
            lambda refs: evidence(rid, refs),
            resolve_menu,
            lambda: load_impact_sidecar(graphs.directory, pid, saved, key),
        )
        return (saved, *loaded) if loaded else None

    for key in graph_keys:
        registration = registry_by_key.get(key)
        candidates = [release.id]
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
            return bool(target and target[0].id == saved.id and can_read_impact_target(impact, target[2]))

        return [projection.scenario(scene, resolve_prototype, resolve_impact) for scene in projection.scenarios()]

    rendered, gap_targets = [], []
    for saved, source_page, projection in selected_graphs.values():
        graph = projection.graph
        scenarios = scene_results(saved, projection)
        gaps = {gap.key: gap for scene in scenarios for gap in scene.gaps}
        rendered.append((saved, source_page, graph, scenarios, gaps))
        if gaps:
            gap_targets.append(GraphSupplementTarget(saved, graph.graph_key, graph.menu.page_ref, list(gaps.values())))

    if gap_targets:
        GraphSupplements(graphs).apply_statuses(s, actor, pid, gap_targets, allowed_sections=document_sections)

    payload = []
    menu_position = menu_position_lookup(service, s)
    for saved, source_page, graph, scenarios, gaps in rendered:
        rendered_scenes = []
        for scene in scenarios:
            rendered = scene.model_dump(mode="json")
            rendered["gaps"] = [
                gaps[gap.key].model_dump(mode="json") for gap in scene.gaps if gaps[gap.key].status != "已核实"
            ]
            for module in rendered["modules"]:
                refs = []
                for ref in module["prototype_refs"]:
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
            "default_scenario_key": graph.default_scenario_key if graph.default_scenario_key in scene_keys
            else scenarios[0].key,
            "menu": _offline_page(graph.menu.label, source_page),
            "scenarios": rendered_scenes,
            **menu_position(source_page),
        })
    return payload
