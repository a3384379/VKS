"""Project-wide overview of readable graph gaps, grouped by registered menu."""

from collections import defaultdict
from contextlib import nullcontext
from dataclasses import dataclass
from functools import cache, partial

from sqlalchemy import select

from .business_graph_contracts import (
    GraphAssessmentState,
    GraphDirectory,
    GraphGapChange,
    GraphGapComparison,
    GraphGapLocation,
    GraphGapOverview,
    GraphGapOverviewItem,
    GraphGapOverviewModule,
    GraphMenu,
    GraphMenuInput,
    GraphScenarioSummary,
    GraphVerificationEvidence,
    GraphWorkspaceCheck,
)
from .business_graph_generation import load_active_graph_revisions, load_generated_graph
from .business_graphs import (
    can_read_impact_target,
    gap_identity,
    gap_tracking_id,
    graph_source_sha256,
    load_impact_sidecar,
    load_saved_graph,
    missing,
    review_evidence,
    selected_gap_status,
    stale_gap_inputs,
    supplement_refs,
)
from .graph_progress_evidence import live_revisions, project_evidence
from .graph_proofs import contradictory, proof_keys, proof_map, visible_proof
from .interactive_targets import package_root_ids, prefetch_menu_roots, selected_roots
from .materials import StudioWorkspace
from .models import Release, Revision
from .object_store import ObjectCatalog
from .prototype_menu import menu_position_lookup
from .prototype_previews import PreviewTarget
from .read_metrics import stage
from .reading import chunks


@dataclass(frozen=True)
class OverviewMenu:
    key: str
    menu: GraphMenuInput
    page: PreviewTarget
    releases: list[str]
    implicit: bool = False


def verification_citation(source, quote):
    """Derive per-excerpt identity on authorized reads, including older snapshots."""
    from .service import canonical, sha

    # The exact quote is unique within a chapter or its selected passage.
    # Include the enclosing selection for a partial quote to preserve its scope.
    scope = source.claim if quote in source.claim else None
    identity = [str(source.document_revision_id), str(source.section_revision_id), scope, quote]
    return GraphVerificationEvidence(
        **source.model_dump(exclude={"claim"}), claim=quote, citation_id=sha(canonical(identity)),
    )


def evidence_identity(ref):
    return (ref.document_revision_id, ref.section_revision_id, ref.content_sha256)


def targets_for_scene(title, graph_key, scene):
    steps = {step.key: step for step in scene.steps}
    objects = {row.key: row.label for row in scene.data_objects}
    module_steps = {}
    object_steps = {}
    for step in scene.steps:
        module_steps.setdefault(step.module_key, step.key)
    for effect in scene.effects:
        object_steps.setdefault(effect.object_key, effect.step_key)
    return {
        graph_key: ("graph", title, {}),
        scene.key: ("scenario", scene.label, {}),
        **{step.key: ("step", step.label, {"step_key": step.key}) for step in scene.steps},
        **{
            module.key: ("module", module.label, {"step_key": module_steps[module.key]})
            for module in scene.modules
        },
        **{
            edge.key: (
                "transition", f"{steps[edge.from_step].label} → {steps[edge.to_step].label}", {"edge_key": edge.key},
            )
            for edge in scene.transitions
        },
        **{
            key: ("data_object", label, {"step_key": object_steps[key]})
            for key, label in objects.items()
        },
        **{
            effect.key: (
                "effect", f"{steps[effect.step_key].label} · {objects[effect.object_key]}",
                {"step_key": effect.step_key, "effect_key": effect.key},
            )
            for effect in scene.effects
        },
        **{
            impact.key: ("impact", f"{impact.target_label} · {impact.label}", {"impact_key": impact.key})
            for impact in scene.impacts
        },
    }


def project_gaps(projection, resolve_impact=None, *, summary=False):
    graph = projection.graph
    if not graph.gaps:
        return []
    if summary:
        return list({gap.key: gap for scenario in projection.scenarios()
                     for gap in projection.scenario(scenario, lambda ref: None, resolve_impact, gaps_only=True)}.values())
    sources = projection.gap_evidence()
    gaps = {}
    locations = defaultdict(set)
    for scenario in projection.scenarios():
        scene = projection.scenario(scenario, lambda ref: None, resolve_impact)
        targets = targets_for_scene(graph.title, graph.graph_key, scene)
        for gap in scene.gaps:
            identity = gap_identity(gap)
            if scene.key in locations[identity]:
                continue
            kind, label, position = targets[gap.target_key]
            if identity not in gaps:
                gaps[identity] = GraphGapOverviewItem(
                    **gap.model_dump(),
                    target_kind=kind, target_label=label, locations=[],
                    evidence=sources[gap.key],
                )
            gaps[identity].locations.append(GraphGapLocation(
                scenario_key=scene.key, scenario_label=scene.label, **position,
            ))
            locations[identity].add(scene.key)
    from collections import Counter

    counts = Counter((g.target_key, g.question) for g in graph.gaps)
    for gap in gaps.values():
        gap.gap_id = gap_tracking_id(graph.graph_key, gap) if counts[gap.target_key, gap.question] == 1 else gap.key
    return list(gaps.values())


def workspace_checks(graphs, s, actor, pid, rid, keys, *, live=None):
    """Report visible working edits based on this snapshot, separate from its frozen data."""
    if not rid or not keys or not graphs.links.service._can(s, actor, pid, "knowledge:edit"):
        return {}
    workspace = s.get(StudioWorkspace, pid)
    if not workspace:
        return {}
    aid = workspace.analysis_set_id
    active = graphs._selected_graphs(s, actor, pid, None, aid)
    if not active:
        return {}
    tree, root = active
    refs = tree.find_many(pid, root, "graphs", keys)
    records = tree.record_values(ref for ref in refs.values() if ref)
    changed = {key for key, ref in refs.items() if ref and records[ref]["release_id"] == rid}
    if not changed:
        return {}
    # A batch already computed the authorized full workspace in this same
    # transaction. Keep the edit and source-version checks above in both paths.
    if live is None or live.release_id or str(live.analysis_set_id) != aid:
        live = gap_overview(graphs, actor, pid, None, aid, session=s, graph_keys=changed)
    result = {}
    for module in live.modules:
        if not module.has_graph or module.graph_key not in changed:
            continue
        closed = sum(g.status == "已核实" for g in module.gaps)
        result[module.graph_key] = GraphWorkspaceCheck(
            analysis_set_id=aid, graph_key=module.graph_key,
            open_gap_count=len(module.gaps) - closed, closed_gap_count=closed,
        )
    return result


def compare_statuses(saved, current):
    """Match only unique identities within each authorized module."""
    def index(overview):
        entries = {}
        for module in overview.modules:
            for gap in module.gaps:
                key = (module.graph_key, gap.gap_id or gap.key)
                entries[key] = None if key in entries else (module.module_label, gap)
        return entries

    old, latest = index(saved), index(current)
    matched, changed = 0, []
    for key, entry in latest.items():
        prior = old.get(key)
        if not entry or not prior:
            continue
        matched += 1
        label, gap = entry
        before = prior[1]
        if before.status != gap.status:
            changed.append(GraphGapChange(graph_key=key[0], label=label, before=before, gap=gap))
    return GraphGapComparison(
        analysis_set_id=current.analysis_set_id, release_id=saved.release_id,
        matched=matched, unmatched=len(old) + len(latest) - 2 * matched, changed=changed,
    )


@stage("gap_overview")
def gap_overview(graphs, actor, pid, release_id, aid, *, include_supplement_status=True, construction=False,
                 summary=False, directory=False, session=None, graph_keys=None, issue_limit=None, scene_sink=None, scene_keys=None,
                 invalidation_sink=None, citation_sink=None, assessment_sink=None, coverage_sink=None,
                 include_checklist=True, include_assessments=True, expand_evidence=True, review_materials=None):
    if directory and (not summary or construction):
        from .service import DomainError

        raise DomainError("VKS_INVALID_INPUT", "目录模式只支持图谱摘要")
    with nullcontext(session) if session is not None else graphs.reading.db() as s:
        analysis, release = graphs.reading.baseline(s, actor, pid, analysis_set_id=aid, release_id=release_id, graph=True)
        if aid:
            workspace = s.get(StudioWorkspace, pid)
            if release or not workspace or workspace.analysis_set_id != aid or analysis.state == "frozen":
                raise missing()
        from .versioning.graphs import graph_read_root, graph_revision, graph_workspace
        from .versioning.state_tree import StateTree

        tree = StateTree.for_read(graphs.links.service.objects, s)
        root = graph_read_root(s, pid, release_id, aid)
        index = s.info.get("vks_graph_read_facts")
        batch = bool(index and index.project == pid and s.info.get("vks_read_only")
                     and (summary or scene_sink is not None or graph_keys is None))
        if batch and root and graph_keys is None:
            index.prefetch_tree(graphs.links.service, s, actor.id, root)
            tree.prefetch_collections(pid, [root], {"workspace", "graphs"})
        managed = graph_workspace(tree, pid, root)
        pinned = {}
        if managed:
            if graph_keys is None:
                pinned = dict(tree.records(pid, root, "graphs"))
            else:
                refs = {key: ref for key, ref in tree.find_many(pid, root, "graphs", graph_keys).items() if ref}
                values = tree.record_values(refs.values())
                pinned = {key: values[ref] for key, ref in refs.items()}
        if pinned and not directory and (release_id or (include_assessments and not summary)):
            from .assessment_inheritance import review_index, review_pins

            review_links = review_index(tree, pid, root)
            pinned = {k: record | review_pins(review_links, record) for k, record in pinned.items()}
        payloads = {record["payload_hash"] for record in pinned.values()}
        outlines = {}
        # A frozen module or comparison needs menu roots and exact cited
        # revisions. Construction still checks the entire selection.
        scoped_release = bool(index and managed and not construction and getattr(release, "graph_read", False))
        if scoped_release:
            service = graphs.links.service
            choices = release.selections_for(tree, package_root_ids(service, s, pid))
            prefetch_menu_roots(service, s, pid, [choices])
            scoped_release = bool(selected_roots(service, s, pid, choices, prototype_only=True))
        if not scoped_release:
            choices, _ = graphs.reading.selections(s, analysis, release)
        origin_rows = {}
        pairs = set()
        if batch and pinned:
            s.info["vks_read_batch"] = True
            roots = index.prepare_history(s, {record["release_id"] for record in pinned.values()})
            if include_checklist and aid and not summary and not construction:
                from sqlalchemy import tuple_

                from .versioning.models import GraphSelection

                pairs = {(record["release_id"], key) for key, record in pinned.items()}
                index.prepare_graphs(graphs.links.service, s, pairs)
                origin_rows = {
                    (row.release_id, row.graph_key): row
                    for group in chunks(pairs, 400)
                    for row in s.scalars(select(GraphSelection).where(
                        GraphSelection.project_id == pid,
                        tuple_(GraphSelection.release_id, GraphSelection.graph_key).in_(group),
                    ))
                }
            selections = [choices, *(index.selections.get(key, {}) for key in roots)]
            prefetch_menu_roots(graphs.links.service, s, pid, selections)
        current_ids = set(choices.values()) if aid else None
        full_source_access = index and all(graphs.links.service._can(s, actor, pid, scope)
                                           for scope in ("source:read", "trace:read"))
        if batch and full_source_access and s.info.get("vks_read_only"):
            # Retain every direct artifact but avoid expanding all provenance
            # for each set of citations. Policy checks load their own inputs.
            s.info["vks_skip_provenance_prefetch"] = True
        if index and summary:
            from .graph_progress_outline import batch as outline_batch

            outlines = outline_batch(s, payloads)
        catalog = s.info.get("vks_graph_catalog", {})
        archived_graphs = {key: catalog[key] for key in payloads if key in catalog}
        for group in chunks(payloads - archived_graphs.keys()):
            archived_graphs.update((row.hash, row) for row in s.scalars(
                select(ObjectCatalog).where(ObjectCatalog.hash.in_(group))
            ))

        if batch and scene_sink is not None:
            s.info.setdefault("vks_graph_catalog", {}).update(archived_graphs)

        @cache
        def current_choices():
            return choices if aid else graphs._active_choices(s, actor, pid)

        @cache
        def saved_baseline(rid):
            if rid == release_id:
                return analysis, release
            return graphs.reading.baseline(s, actor, pid, release_id=rid, graph=True)

        @cache
        def saved_choices(rid):
            if rid == release_id:
                return choices
            return graphs.reading.selections(s, *saved_baseline(rid))[0]

        def snapshot_choices(rid, saved, entity_ids):
            if (rid != release_id or scoped_release) and getattr(saved, "graph_read", False):
                return saved.selections_for(tree, entity_ids)
            facts = s.info.get("vks_graph_read_facts")
            if facts and saved and saved.storage_format == "legacy_manifest":
                return facts.manifest_selections(s, saved, entity_ids, lambda: saved_choices(rid))
            return saved_choices(rid)

        @cache
        def page_choices(rid):
            _, saved = saved_baseline(rid)
            if rid != release_id and (getattr(saved, "graph_read", False) or s.info.get("vks_graph_read_facts")):
                service = graphs.links.service
                scoped = snapshot_choices(rid, saved, package_root_ids(service, s, pid))
                if selected_roots(service, s, pid, scoped, prototype_only=True):
                    return scoped
                # Legacy packages discover their pages from selected artifacts.
            return saved_choices(rid)

        # Distinct source releases often resolve to identical package roots.
        # Share only nonempty results within this authorized projection. An
        # empty lookup may still require a release-specific legacy fallback.
        page_maps = {}
        # Several different source selections can authorize the same package.
        # Share its page objects only during this non-mutating overview.
        page_targets = {} if batch else None

        @cache
        def pages(rid, package_key):
            selected = page_choices(rid) if rid else current_choices()
            scope = (package_key, frozenset(selected.items())) if batch and len(selected) <= 256 else None
            if scope in page_maps:
                return page_maps[scope]
            rows = list(graphs.previews._html_pages(
                s, actor, pid, selected, package_key=package_key, shared_targets=page_targets,
            ))
            if not rows and rid and rid != release_id and s.info.get("vks_graph_read_facts"):
                _, saved = saved_baseline(rid)
                if saved and not getattr(saved, "graph_read", False):
                    # Older packages may only be discoverable through their
                    # selected artifacts without a registered package root.
                    scope = None
                    rows = list(graphs.previews._html_pages(
                        s, actor, pid, saved_choices(rid), package_key=package_key, shared_targets=page_targets,
                    ))
            by_ref = {row.page["page_ref"]: row for row in rows}
            if scope is not None and rows:
                page_maps[scope] = by_ref
            return by_ref

        @cache
        def files(rid, key):
            if managed:
                record = pinned.get(key)
                # A progress outline omits actions and branch predicates. If a
                # live proof needs validation, project the complete archive,
                # including its original fallback under the same permissions.
                review = record and aid and not directory and (proof_map(record) or any(
                    row["answerability"] == "answerable" for row in record.get("gap_judgments", {}).values()
                ))
                return (
                    graph_revision(graphs.links.service, s, pid, record,
                                   catalog_row=archived_graphs.get(record["payload_hash"]),
                                   outline=None if review else outlines.get(record["payload_hash"]),
                                   collect_outline=summary and not review)
                    if record and record["release_id"] == rid else None, None,
                )
            _, saved = saved_baseline(rid)
            return (
                load_generated_graph(graphs.directory, pid, saved, key, session=s, objects=graphs.links.service.objects),
                load_saved_graph(graphs.directory, pid, saved, key),
            )

        @cache
        def impact_file(rid, key):
            if managed:
                return None
            _, saved = saved_baseline(rid)
            return load_impact_sidecar(graphs.directory, pid, saved, key)

        def known_graph(row):
            generated, manual = files(release_id, row.graph_key)
            return generated.graph if generated else manual

        # Resolve the selected portal once before loading all of the archives.
        # HTML parsing can otherwise overlap the peak scene and evidence set.
        menu_position = menu_position_lookup(graphs.previews.service, s)
        plans = []
        releases = graphs._workspace_releases(s, pid) if aid and not managed else [release_id]
        indexes = {rid: load_active_graph_revisions(graphs.directory, rid, session=s) for rid in releases} if aid and not managed else {}
        for key, record in pinned.items():
            rid = record["release_id"]
            automatic, _ = files(rid, key)
            menu = GraphMenuInput.model_validate({
                **automatic.graph.menu.model_dump(mode="json"), **record.get("menu", {}),
            })
            selected_pages = pages(release_id, str(menu.package_key))
            page = selected_pages.get(menu.page_ref)
            if page is None:
                source = pages(rid, str(menu.package_key)).get(automatic.graph.menu.page_ref)
                matches = [row for row in selected_pages.values() if source and graphs._same_menu_slot(row, source)]
                if len(matches) == 1:
                    page = matches[0]
                    menu = menu.model_copy(update={"page_ref": page.page["page_ref"]})
            if page:
                if not plans and scene_sink is not None:
                    menu_position(page)
                plans.append(OverviewMenu(key, menu, page, [rid]))
        registry = graphs._registry(pid) if not managed or aid else ()
        for row in registry:
            if row.graph_key in pinned or graph_keys is not None and row.graph_key not in graph_keys:
                continue
            package_key = str(row.menu.package_key)
            selected_pages = pages(release_id, package_key)
            if not selected_pages:
                continue
            menu = graphs._menu_in_scope(
                row, release, selected_pages.values(), selected_pages,
                partial(known_graph, row),
                lambda key=package_key, ref=row.menu.page_ref: pages(None, key).get(ref),
            )
            if menu:
                candidates = [] if managed else graphs._linked_release_ids(releases, row, indexes=indexes) if aid else releases
                plans.append(OverviewMenu(row.graph_key, menu, selected_pages[menu.page_ref], candidates))
        if release and not managed:
            legacy = load_saved_graph(graphs.directory, pid, release)
            if (legacy and (graph_keys is None or legacy.graph_key in graph_keys)
                    and all(row.key != legacy.graph_key for row in plans)):
                page = pages(release_id, str(legacy.menu.package_key)).get(legacy.menu.page_ref)
                if page:
                    plans.append(OverviewMenu(legacy.graph_key, legacy.menu, page, releases, implicit=True))

        references = defaultdict(dict)
        resolved = []
        reviewed = []
        for plan in plans:
            for rid in plan.releases:
                automatic, manual = files(rid, plan.key)
                candidates = [graph for graph in (automatic.graph if automatic else None, manual) if graph]
                for graph in candidates:
                    references[rid].update((evidence_identity(ref), ref) for ref in graph.evidence)
                if automatic:
                    references[rid].update((evidence_identity(ref), ref) for ref in automatic.inputs)
                sidecar = impact_file(rid, plan.key)
                if sidecar and any(sidecar.source_graph_sha256 == graph_source_sha256(graph) for graph in candidates):
                    references[rid].update((evidence_identity(ref), ref) for ref in sidecar.evidence)

        # Supplement evidence belongs to the selected snapshot, even if its
        # graph originated in another release. Verify its members as one batch.
        if scoped_release:
            for plan in plans:
                refs = supplement_refs(pinned[plan.key])
                if refs:
                    references[release_id].update((evidence_identity(ref), ref) for ref in refs)

        def verify_evidence(rid, refs):
            refs = tuple(refs)
            _, saved = saved_baseline(rid)
            if (rid != release_id or scoped_release) and getattr(saved, "graph_read", False):
                revisions = graphs.reading.revision_rows(
                    s, (str(key) for ref in refs for key in (ref.document_revision_id, ref.section_revision_id)),
                    metadata_only=True,
                )
                selected = saved.selections_for(tree, (row.entity_id for row in revisions if row.project_id == pid))
            else:
                selected = saved_choices(rid)
            return graphs._evidence(s, actor, pid, selected, refs)

        @cache
        def source_revisions():
            return graphs.reading.revision_rows(
                s, (str(key) for doc, section, _ in unique_references for key in (doc, section)),
                metadata_only=True,
            )

        unique_references = {}
        for refs in references.values():
            unique_references.update(refs)

        @cache
        def source_ids():
            return {str(key) for doc, section, _ in unique_references for key in (doc, section)}

        if batch and full_source_access and pinned and (aid or scoped_release) and not directory:
            from .graph_gap_materials import references as material_refs
            from .graph_progress_evidence import prepare_reviews
            from .graph_review_validation import review_input_keys

            inputs = []
            for plan in plans:
                if plan.key in pinned:
                    record = pinned[plan.key]
                    if aid:
                        proposal, _ = files(record["release_id"], plan.key)
                        required = review_input_keys(proposal.graph, record)
                        inputs.extend(ref for ref in proposal.graph.evidence if ref.key in required)
                    inputs.extend(supplement_refs(record))
                    if record.get("gap_materials") and (not scene_keys or plan.key in scene_keys):
                        inputs.extend(material_refs(record))
            if aid:
                prepare_reviews(graphs, s, pid, choices, inputs, index, source_ids())
            elif inputs:
                prepare_reviews(graphs, s, pid, release.origin_selections, inputs, index, set())

        @cache
        def current_sources():
            return live_revisions(s, pid, source_ids())

        @cache
        def evidence_facts():
            # Batch immutable document membership and actor visibility. Each
            # source snapshot must still select both exact revisions.
            if full_source_access:
                return project_evidence(graphs, s, actor, pid, unique_references, current_sources(), index)
            normalized = {
                identity: ref.model_copy(update={"key": f"overview-{index}"})
                for index, (identity, ref) in enumerate(unique_references.items(), start=1)
            }
            revisions = source_revisions()
            candidates = graphs.links._visible_rows(
                s, actor, pid, ((row.entity_id, row.id) for row in revisions),
                types={"document", "section"}, metadata_only=True,
            )
            verified = graphs._project_evidence(s, candidates, normalized.values())
            entities = {row.id: entity.id for entity, row in candidates}
            return {
                identity: (entities[str(ref.document_revision_id)], entities[str(ref.section_revision_id)], verified[ref.key])
                for identity, ref in normalized.items() if ref.key in verified
            }

        @cache
        def verified_evidence(rid):
            if not references[rid]:
                return {}
            facts = evidence_facts()
            matching = {identity: facts[identity] for identity in references[rid] if identity in facts}
            if not matching:
                return {}
            _, saved = saved_baseline(rid)
            selected = snapshot_choices(
                rid, saved, (eid for doc, section, _ in matching.values() for eid in (doc, section)),
            )
            return {
                identity: evidence for identity, (doc, section, evidence) in matching.items()
                if selected.get(doc) == str(evidence.document_revision_id)
                and selected.get(section) == str(evidence.section_revision_id)
            }

        def projected_evidence(rid, refs):
            verified = verified_evidence(rid)
            # A target may be readable in the saved version without appearing in
            # the current registry. Vet only its unbatched evidence on demand.
            known, missing_refs = {}, []
            for ref in refs:
                identity = evidence_identity(ref)
                if found := verified.get(identity):
                    known[ref.key] = found.model_copy(update={"key": ref.key, "claim": ref.claim})
                elif identity not in references[rid]:
                    missing_refs.append(ref)
            if missing_refs:
                known.update(verify_evidence(rid, missing_refs))
            return known

        @cache
        def changed_sources():
            return live_revisions(s, pid, {
                candidate for row in current_sources().values()
                if (candidate := choices.get(row.entity_id)) and candidate != row.id
            })

        @cache
        def source_status(source_id):
            if full_source_access and (original := current_sources().get(source_id)):
                candidate_id = choices.get(original.entity_id)
                if candidate_id == source_id:
                    return "current"
                if candidate_id is None:
                    return "unknown"
                if candidate := changed_sources().get(candidate_id):
                    return "unknown" if candidate.status == "removed" else "changed"
            original = s.get(Revision, source_id)
            candidate_id = choices.get(original.entity_id) if original else None
            if candidate_id == source_id:
                return "current"
            candidate = s.get(Revision, candidate_id) if candidate_id else None
            if (candidate and candidate.metadata_json.get("status") != "removed"
                    and graphs.links.service._visible_revision(s, actor, pid, candidate, aid)):
                return "changed"
            return "unknown"

        def dependency_status(plan, projection):
            if not construction or projection is None:
                return None
            refs = projection.graph.evidence
            if not refs or len(projection.evidence) != len(refs):
                return "unknown"
            statuses = {
                source_status(str(identifier)) for ref in refs
                for identifier in (ref.document_revision_id, ref.section_revision_id)
            }
            if "unknown" in statuses:
                return "unknown"
            changed = "changed" in statuses or plan.menu.page_ref != projection.graph.menu.page_ref
            return "changed" if changed else "current"

        if construction and not full_source_access:
            changed_ids = {
                candidate for row in source_revisions()
                if (candidate := choices.get(row.entity_id)) and candidate != row.id
            }
            graphs.reading.revision_rows(s, changed_ids, metadata_only=True)

        def resolve_page(rid, plan, menu):
            page = pages(rid, str(menu.package_key)).get(menu.page_ref)
            if not page:
                return None
            if aid or managed:
                return page if graphs._same_menu_slot(plan.page, page) else None
            return page if (menu.package_key, menu.page_ref) == (plan.menu.package_key, plan.menu.page_ref) else None

        @cache
        def impact_target(rid, key):
            automatic, manual = files(rid, key)
            loaded = graphs._project_graph(
                automatic, lambda: manual, lambda refs: projected_evidence(rid, refs),
                lambda menu: pages(rid, str(menu.package_key)).get(menu.page_ref),
            )
            return loaded[1] if loaded else None

        @cache
        def load_target(key):
            # A scoped maintenance rule may refer to another graph's scenario.
            # Verify that target on demand without adding it to the returned menus.
            if managed and graph_keys is not None and key not in pinned:
                ref = tree.find(pid, root, "graphs", key)
                if ref:
                    pinned[key] = tree.record(ref)
            return pinned.get(key)

        def visible_impact(rid, impact):
            if managed and (target := load_target(impact.target_graph_key)):
                rid = target["release_id"]
            return can_read_impact_target(impact, impact_target(rid, impact.target_graph_key))

        from .business_graph_supplements import GraphSupplements, GraphSupplementTarget

        modules = []
        module_gaps = {}
        supplements = GraphSupplements(graphs)
        lookup = supplements.review_lookup(
            s, actor, pid, review_records=pinned if batch and full_source_access and aid and not scene_keys else None,
        )
        coverage_failures = []
        display_evidence = {}
        targets = []
        named = s.get(Release, release_id) if managed and release_id else None
        checklist = named
        if include_checklist and aid and managed and not summary:
            from .materials import MaterialTrash

            checklist = s.scalar(select(Release).where(
                Release.project_id == pid, Release.root_hash == root, Release.release_no.like("v5-%"),
                ~Release.id.in_(select(MaterialTrash.target_id).where(
                    MaterialTrash.project_id == pid, MaterialTrash.kind.in_(("version", "purged_version")),
                )),
            ).order_by(Release.created_at.desc(), Release.id).limit(1))
        named_label = (named.change_note or named.release_no) if named else None
        visible_count = 0
        for plan in plans:
            linked = None
            saved = None
            for rid in plan.releases:
                generated, curated = files(rid, plan.key)
                linked = graphs._project_graph(
                    generated, lambda graph=curated: graph,
                    partial(projected_evidence, rid), partial(resolve_page, rid, plan),
                    partial(impact_file, rid, plan.key),
                )
                if linked:
                    _, saved = saved_baseline(rid)
                    break
            if not linked and plan.implicit:
                continue
            projection = linked[1] if linked else None
            # Scoped inspection still needs every authorized destination, but
            # only the source modules contribute gaps and assessment targets.
            in_scope = not scene_keys or plan.key in scene_keys
            if managed and projection and not directory and in_scope:
                from .graph_gap_materials import project

                projection = project(graphs, s, actor, pid, pinned[plan.key], projection)
            gaps = (project_gaps(projection, partial(visible_impact, saved.id), summary=summary)
                    if projection and not directory and in_scope else [])
            if scene_sink is not None and projection and in_scope:
                scene_sink[plan.key] = [
                    projection.scenario(scene, lambda ref: None, partial(visible_impact, saved.id))
                    for scene in projection.scenarios()
                ]
            module_gaps[plan.key] = gaps
            if gaps and not summary and expand_evidence:
                display_evidence[plan.key] = projection.gap_evidence(by_chapter=False)
            if managed and projection and gaps:
                record = pinned[plan.key]
                from .graph_review_sources import needs_recheck, resolve_review_refs

                changed = set()
                # Supplement equivalence may require every sibling of the
                # cited block, including chapters not present in the pins.
                review_choices = release.origin_selections if scoped_release else choices
                evidence = review_evidence(
                    graphs, s, actor, pid, review_choices, record, projection.evidence, changed=changed,
                )
                if current_ids is not None:
                    from .graph_review_sources import proof_evidence

                    original_refs = evidence
                    evidence = proof_evidence(graphs, s, actor, pid, choices, record, evidence, selected_ids=current_ids)
                    if citation_sink is not None:
                        # A restricted reader must not erase unrelated, unobserved
                        # historical pins on this exact graph revision. Frozen reads
                        # re-authorize both ends against their immutable selection.
                        unseen = {k: pin for k, pin in record.get("citation_pins", {}).items()
                                  if k not in original_refs}
                        citation_sink[plan.key] = unseen | {
                            k: {"document_revision_id": str(e.document_revision_id),
                                "section_revision_id": str(e.section_revision_id),
                                "content_sha256": s.get(Revision, str(e.section_revision_id)).content_sha256}
                            for k, e in evidence.items() if e != original_refs.get(k)
                        }
                elif release_id and record.get("citation_pins"):
                    from .business_graph_contracts import GraphEvidenceInput

                    refs = [GraphEvidenceInput(key=k, claim=evidence[k].claim, **pin)
                            for k, pin in record["citation_pins"].items() if k in evidence]
                    if refs:
                        # An inaccessible replacement must never fall back to the old passage.
                        evidence = {k: v for k, v in evidence.items() if k not in record["citation_pins"]}
                        # An automatic snapshot may still carry the previous selection's
                        # pins. Validate both ends against this snapshot, not the live head.
                        evidence.update(resolve_review_refs(
                            graphs, s, actor, pid, review_choices, refs, changed=changed,
                        ))
                pending = supplements.pending_reviews(
                    s, actor, pid, projection.graph, record, choices, lookup=lookup,
                ) if aid and include_supplement_status else set()
                from .graph_review_validation import live_checks

                failures = live_checks(
                    graphs, s, actor, pid, projection.graph, record, choices, evidence, gaps,
                    diagnostics=coverage_sink, lookup=lookup, materials=review_materials, collect=summary,
                    selected_ids=current_ids,
                ) if aid else {}
                proofs = proof_map(record)
                for gap in gaps:
                    if not summary:
                        gap.gap_id = record.get("gap_ids", {}).get(gap.key, gap.gap_id)
                    gap.status = selected_gap_status(pinned[plan.key], gap, evidence, frozen=bool(release_id))
                    judgment = pinned[plan.key].get("gap_judgments", {}).get(gap.key)
                    readable = judgment and visible_proof(judgment["inputs"], evidence)
                    recheck = needs_recheck(judgment, evidence, changed)
                    if not summary and (readable or recheck):
                        gap.assessment_state = GraphAssessmentState(
                            origin="service_model", answerability=judgment["answerability"], validity="current",
                        )
                    if not summary:
                        from .graph_review_history import project_history

                        project_history(gap, record, evidence, judgment)
                    frozen_reason = record.get("gap_invalidations", {}).get(gap.key) if release_id else None
                    if gap.key in pending or frozen_reason == "supplement":
                        if invalidation_sink is not None:
                            invalidation_sink[gap.key] = "supplement"
                        reviewed.append((gap, "待验证", "关联补充资料已更新，请重新核实。"))
                        if not summary:
                            gap.review_reason = "proof_changed"
                            if readable or recheck:
                                gap.assessment_state.validity = "stale"
                                gap.assessment_state.stale_reasons = ["evidence_changed"]
                        continue
                    if recheck or frozen_reason == "stale" or (current_ids is not None and stale_gap_inputs(record, gap, evidence, current_ids)) or (
                        release_id and judgment and judgment["answerability"] in ("answerable", "insufficient")
                        and record.get("gap_statuses", {}).get(gap.key) == "待验证"
                    ):
                        if invalidation_sink is not None:
                            invalidation_sink[gap.key] = "stale"
                        reviewed.append((gap, "待验证", "核实依据已变化，请核对引用后重新核实。"))
                        if not summary:
                            gap.review_reason = "proof_changed"
                            if readable or recheck:
                                gap.assessment_state.validity = "stale"
                                gap.assessment_state.stale_reasons = ["evidence_changed"]
                        continue
                    if gap.key in failures:
                        coverage_failures.append((gap, failures[gap.key]))
                        continue
                    if judgment:
                        reviewed.append((gap, gap.status, judgment["reason"] if readable else None))
                        if not summary and readable:
                            gap.verification_evidence = [
                                verification_citation(evidence[k], quote)
                                for k, quote in zip(judgment["members"], judgment["quotes"], strict=True)
                            ]
                    elif not release_id and pinned[plan.key].get("gap_reviews", {}).get(gap.key) == "proof_changed":
                        reviewed.append((gap, "待验证", None))
                    has_proof = visible_proof(proofs.get(gap.key), projection.evidence)
                    if has_proof and gap.status == "已核实":
                        resolved.append(gap)
                    if not summary:
                        from .graph_review_history import decision_reason

                        gap.review_reason = decision_reason(judgment) if readable else (
                            None if judgment else record.get("gap_reviews", {}).get(gap.key)
                        )
                        # A frozen pending status can reflect a coverage failure.
                        # Preserve the historical proof, but do not present it as
                        # verified merely because live_checks is skipped for releases.
                        if has_proof and not judgment and (not release_id or gap.status == "已核实"):
                            members = [evidence[k] for k in proof_keys(proofs[gap.key])]
                            gap.verification_evidence = [verification_citation(e, e.claim) for e in members]
                            if not release_id and gap.status == "待验证":
                                gap.review_reason = ("conflicting_proofs" if contradictory(e.claim for e in members)
                                                     else "missing_answer")
            if not (managed and release_id) and include_supplement_status and gaps:
                targets.append(GraphSupplementTarget(
                    saved, plan.key, projection.graph.menu.page_ref, gaps,
                    projection.gap_evidence() if summary else {gap.key: gap.evidence for gap in gaps},
                    projection=projection, workspace_graph=(projection.graph, record, choices) if managed else None,
                ))
            baseline = checklist
            if include_checklist and managed and aid and saved and gaps and not summary and not baseline:
                # Source versions can predate the editable graph. Only reuse an exact readable scope.
                from .versioning.models import GraphSelection

                stored = (origin_rows.get((saved.id, plan.key))
                          if (saved.id, plan.key) in pairs
                          else s.get(GraphSelection, (pid, saved.id, plan.key)))
                origin_selection = graphs._selected_graphs(s, actor, pid, saved.id, None)
                if stored and stored.payload_hash == record["payload_hash"] and not origin_selection:
                    # Reuse the validated archive, but project with the source version's permissions.
                    selected = saved_choices(saved.id)
                    loaded = graphs._project_graph(
                        generated, partial(load_saved_graph, graphs.directory, pid, saved, plan.key),
                        partial(graphs._evidence, s, actor, pid, selected),
                        partial(graphs._menu_page, s, actor, pid, selected),
                    )
                    source = loaded[1] if loaded else None
                else:
                    loaded = (graphs._load_selection(s, actor, pid, origin_selection, plan.key, narrow=True)
                              if origin_selection else graphs._load(s, actor, pid, saved.id, plan.key, pinned=False))
                    source = loaded[4] if loaded else None
                if source and source.graph.menu == projection.graph.menu:
                    origin_record = {}
                    if origin_selection:
                        origin_tree, origin_root = origin_selection
                        origin_record = origin_tree.record(origin_tree.find(pid, origin_root, "graphs", plan.key))
                    original = GraphSupplements._scopes(source.graph, origin_record)
                    current = GraphSupplements._scopes(projection.graph, record)
                    if all(g.key in original and original[g.key] == current.get(g.key) for g in gaps):
                        baseline = saved
            modules.append(GraphGapOverviewModule(
                graph_key=plan.key, module_label=plan.menu.label,
                menu=GraphMenu.model_validate(plan.menu.model_dump(exclude={"kind"})),
                has_graph=projection is not None,
                release_id=(release_id if managed else saved.id) if saved else None,
                release_no=(named_label if managed else saved.release_no) if saved else None,
                checklist_release_id=baseline.id if baseline and saved else None,
                checklist_release_no=baseline.release_no if baseline and saved else None,
                source_release_id=saved.id if managed and saved else None,
                source_release_no=saved.release_no if managed and saved else None,
                scenarios=[
                    GraphScenarioSummary(key=scene.key, label=scene.label)
                    for scene in projection.scenarios()
                ] if projection else [],
                gaps=[] if summary else gaps,
                dependency_status=dependency_status(plan, projection) if saved else None,
                **menu_position(plan.page),
            ))
            # Internal maintenance reads only need a prefix, not overall counts.
            # Count after projection so hidden or duplicate gaps cannot fill a page.
            if issue_limit is not None and saved:
                visible_count += len(gaps)
                if visible_count >= issue_limit:
                    break
        if not directory and targets:
            from .knowledge_assessments import project_assessment_states

            supplements.apply_statuses(s, actor, pid, targets, lookup=lookup)
            if not summary and include_assessments:
                project_assessment_states(graphs.previews.service, s, actor, pid, targets, assessment_sink)
        if batch and managed and graph_keys is None:
            # Include the immutable history paths read by assessment checks.
            # The next snapshot still loads and verifies the actual bytes.
            index.remember_tree(graphs.links.service, actor.id, root, tree, directory=True)
        if directory:
            return GraphDirectory(
                versioned=True if managed else None, analysis_set_id=aid, release_id=release_id,
                can_analyze=bool(aid and graphs.links.service._can(s, actor, pid, "knowledge:edit")) or None,
                release_no=named_label if named else (release.release_no if release else None),
                module_count=len(modules), available_count=sum(row.has_graph for row in modules), modules=modules,
            )
        for gap, status, detail in reviewed:
            gap.status = status
            if not summary:
                gap.review_detail = detail
        for gap in resolved:
            gap.status = "已核实"
            if not summary:
                gap.auto_updated = True
        if not summary and include_assessments:
            from .knowledge_assessments import project_legacy_states

            # Apply once, after supplement, review and proof precedence has
            # been settled, including for frozen snapshots without live lookup.
            if managed and release_id:
                from .assessment_inheritance import pinned_receipt

                for graph, gaps in module_gaps.items():
                    pins = pinned[graph].get("assessment_pins", {})
                    for gap in gaps:
                        if (gap.assessment_state is not None or gap.key not in pins
                                or gap.key in pinned[graph].get("gap_judgments", {})):
                            continue
                        receipt = pinned_receipt(
                            graphs.previews.service, s, actor, pid, graph, gap.key, pins[gap.key], frozen=True,
                        )
                        if receipt:
                            gap.assessment_state = GraphAssessmentState(stale_reasons=pins[gap.key].get("stale_reasons", []), **{
                                field: receipt[field] for field in ("assessment_id", "origin", "answerability", "validity")
                            })
            project_legacy_states(gap for gaps in module_gaps.values() for gap in gaps)
        # Overlays and independent receipts may carry a historical "verified"
        # status. They cannot grant current authority to a rejected proof.
        for gap, reason in coverage_failures:
            gap.status = "未补资料" if reason == "source_unproven" else "待验证"
            if summary:
                continue
            gap.recovery_checks = [reason]
            if gap.assessment_state and gap.assessment_state.validity == "current":
                gap.assessment_state.validity = "stale"
            if reason == "source_unproven":
                gap.review_detail = "当前可见范围内无法完整核对原依据。"
            else:
                gap.review_reason = "conflicting_proofs" if reason == "conflict" else "missing_answer"
                gap.review_detail = "历史核实依据已保留。" + {
                    "scope_requirement": "缺少适用范围内的逐项业务依据。请核对原引文及上下文。",
                    "requirement": "原引文未完整回答问题中的业务条件或操作。",
                    "recovery": "请核对同一业务对象的服务端处理与异常回查依据。",
                    "graph_inputs_changed": "业务路径或原依据版本发生变化，需核对当前来源。",
                    "review_inputs_expanded": "原判断未覆盖当前关联的全部章节。",
                    "quote_binding": "原引文与依据无法一一对应。",
                    "conflict": "依据与当前业务条件存在冲突。",
                    "insufficient_support": "原引文来自仅供参考的章节，不能单独证明本题。",
                }.get(reason, "当前未通过完整性或业务覆盖检查。")
        open_count = closed = 0
        for module in modules:
            gaps = module_gaps[module.graph_key]
            active = sum(gap.status != "已核实" for gap in gaps)
            if summary or construction and scene_sink is not None:
                module.open_gap_count = active
            if not summary and expand_evidence:
                # Keep chapter-based assessment fingerprints unchanged. Expand only the response.
                for gap in module.gaps:
                    gap.evidence = display_evidence[module.graph_key][gap.key]
            open_count += active
            closed += len(gaps) - active
        can_analyze = bool(aid and graphs.links.service._can(s, actor, pid, "knowledge:edit"))
        can_replay = can_analyze and all(graphs.links.service._can(s, actor, pid, scope)
                                         for scope in ("source:read", "trace:read"))
        return GraphGapOverview(
            versioned=True if managed else None,
            can_analyze=can_analyze or None, can_replay=can_replay or None,
            analysis_set_id=aid, release_id=release_id,
            release_no=named_label if named else (release.release_no if release else None),
            module_count=len(modules), available_count=sum(row.has_graph for row in modules),
            gap_count=open_count, closed_gap_count=closed, modules=modules,
        )
