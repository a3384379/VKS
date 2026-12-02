"""Project-wide overview of readable graph gaps, grouped by registered menu."""

from collections import defaultdict
from dataclasses import dataclass
from functools import cache, partial

from .business_graph_contracts import (
    GraphGapLocation,
    GraphGapOverview,
    GraphGapOverviewItem,
    GraphGapOverviewModule,
    GraphMenu,
    GraphMenuInput,
    GraphScenarioSummary,
)
from .business_graph_generation import load_active_graph_revisions, load_generated_graph
from .business_graphs import (
    can_read_impact_target,
    gap_identity,
    graph_source_sha256,
    load_impact_sidecar,
    load_saved_graph,
    missing,
)
from .materials import StudioWorkspace
from .prototype_menu import menu_position_lookup
from .prototype_previews import PreviewTarget


@dataclass(frozen=True)
class OverviewMenu:
    key: str
    menu: GraphMenuInput
    page: PreviewTarget
    releases: list[str]
    implicit: bool = False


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


def project_gaps(projection, resolve_impact=None):
    graph = projection.graph
    sources = defaultdict(dict)
    for gap in graph.gaps:
        if projection.supported(gap):
            for key in gap.evidence_keys:
                source = projection.evidence[key]
                sources[gap_identity(gap)].setdefault(
                    (source.document_revision_id, source.section_revision_id), source,
                )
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
                    evidence=list(sources[identity].values()),
                )
            gaps[identity].locations.append(GraphGapLocation(
                scenario_key=scene.key, scenario_label=scene.label, **position,
            ))
            locations[identity].add(scene.key)
    return list(gaps.values())


def gap_overview(graphs, actor, pid, release_id, aid, *, include_supplement_status=True):
    with graphs.reading.db() as s:
        analysis, release = graphs.reading.baseline(s, actor, pid, analysis_set_id=aid, release_id=release_id)
        if aid:
            workspace = s.get(StudioWorkspace, pid)
            if release or not workspace or workspace.analysis_set_id != aid or analysis.state == "frozen":
                raise missing()
        choices, _ = graphs.reading.selections(s, analysis, release)

        @cache
        def current_choices():
            return choices if aid else graphs._active_choices(s, actor, pid)

        @cache
        def saved_scope(rid):
            if rid == release_id:
                return release, choices
            selected, saved = graphs.reading.baseline(s, actor, pid, release_id=rid)
            saved_choices, _ = graphs.reading.selections(s, selected, saved)
            return saved, saved_choices

        @cache
        def pages(rid, package_key):
            selected = saved_scope(rid)[1] if rid else current_choices()
            return {
                row.page["page_ref"]: row for row in graphs.previews._html_pages(
                    s, actor, pid, selected, package_key=package_key,
                )
            }

        @cache
        def files(rid, key):
            saved, _ = saved_scope(rid)
            return (
                load_generated_graph(graphs.directory, pid, saved, key),
                load_saved_graph(graphs.directory, pid, saved, key),
            )

        @cache
        def impact_file(rid, key):
            saved, _ = saved_scope(rid)
            return load_impact_sidecar(graphs.directory, pid, saved, key)

        def known_graph(row):
            generated, manual = files(release_id, row.graph_key)
            return generated.graph if generated else manual

        plans = []
        releases = graphs._workspace_releases(s, pid) if aid else [release_id]
        indexes = {rid: load_active_graph_revisions(graphs.directory, rid) for rid in releases} if aid else {}
        for row in graphs._registry(pid):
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
                candidates = graphs._linked_release_ids(releases, row, indexes=indexes) if aid else releases
                plans.append(OverviewMenu(row.graph_key, menu, selected_pages[menu.page_ref], candidates))
        if release:
            legacy = load_saved_graph(graphs.directory, pid, release)
            if legacy and all(row.key != legacy.graph_key for row in plans):
                page = pages(release_id, str(legacy.menu.package_key)).get(legacy.menu.page_ref)
                if page:
                    plans.append(OverviewMenu(legacy.graph_key, legacy.menu, page, releases, implicit=True))

        references = defaultdict(dict)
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

        @cache
        def verified_evidence(rid):
            normalized = {
                identity: ref.model_copy(update={"key": f"overview-{index}"})
                for index, (identity, ref) in enumerate(references[rid].items(), start=1)
            }
            if not normalized:
                return {}
            verified = graphs._evidence(s, actor, pid, saved_scope(rid)[1], normalized.values())
            return {identity: verified[ref.key] for identity, ref in normalized.items() if ref.key in verified}

        def projected_evidence(rid, refs):
            verified = verified_evidence(rid)
            known = {
                ref.key: found.model_copy(update={"key": ref.key, "claim": ref.claim})
                for ref in refs if (found := verified.get(evidence_identity(ref))) is not None
            }
            # A target may be readable in the saved version without appearing in
            # the current registry. Vet only its unbatched evidence on demand.
            missing_refs = [ref for ref in refs if evidence_identity(ref) not in references[rid]]
            if missing_refs:
                known.update(graphs._evidence(s, actor, pid, saved_scope(rid)[1], missing_refs))
            return known

        def resolve_page(rid, plan, menu):
            page = pages(rid, str(menu.package_key)).get(menu.page_ref)
            if not page:
                return None
            if aid:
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

        def visible_impact(rid, impact):
            return can_read_impact_target(impact, impact_target(rid, impact.target_graph_key))

        from .business_graph_supplements import GraphSupplements, GraphSupplementTarget

        modules = []
        menu_position = menu_position_lookup(graphs.previews.service, s)
        targets = []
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
                    saved = saved_scope(rid)[0]
                    break
            if not linked and plan.implicit:
                continue
            projection = linked[1] if linked else None
            gaps = project_gaps(projection, partial(visible_impact, saved.id)) if projection else []
            if include_supplement_status and gaps:
                targets.append(GraphSupplementTarget(saved, plan.key, projection.graph.menu.page_ref, gaps))
            modules.append(GraphGapOverviewModule(
                graph_key=plan.key, module_label=plan.menu.label,
                menu=GraphMenu.model_validate(plan.menu.model_dump(exclude={"kind"})),
                has_graph=projection is not None, release_id=saved.id if saved else None,
                release_no=saved.release_no if saved else None,
                scenarios=[
                    GraphScenarioSummary(key=scene.key, label=scene.label)
                    for scene in projection.scenarios()
                ] if projection else [],
                gaps=gaps,
                **menu_position(plan.page),
            ))
        if targets:
            GraphSupplements(graphs).apply_statuses(s, actor, pid, targets)
        closed = sum(gap.status == "已核实" for row in modules for gap in row.gaps)
        return GraphGapOverview(
            analysis_set_id=aid, release_id=release_id, release_no=release.release_no if release else None,
            module_count=len(modules), available_count=sum(row.has_graph for row in modules),
            gap_count=sum(len(row.gaps) for row in modules) - closed, closed_gap_count=closed, modules=modules,
        )
