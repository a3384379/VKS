"""Versioned, question-local evidence. Never modify the frozen graph archive."""

from copy import copy

from .business_graph_contracts import GraphEvidenceInput
from .business_graphs import BusinessGraphProjection, graph_gap_key
from .models import Revision
from .service import DomainError, canonical, sha


def version(base, record):
    # Fence concurrent evidence edits as well as changes to the structural draft.
    entries = record.get("gap_materials")
    return sha(canonical([base, entries])) if entries else base


def references(record):
    return [GraphEvidenceInput.model_validate(row) for entry in record.get("gap_materials", {}).values()
            for row in entry["evidence"]]


def material_keys(record, key):
    return {ref["key"] for ref in record.get("gap_materials", {}).get(key, {}).get("evidence", ())}


def project(graphs, s, actor, pid, record, projection):
    """Compose only for reads and assessment, never for authoring or graph publication."""
    entries = record.get("gap_materials")
    if not entries:
        return projection
    if not record.get("gap_ids"):
        from .graph_review_identity import review_selection

        record = review_selection(graphs.links.service, s, pid, record)
    graph = composed(projection.graph, record)
    refs = references(record)
    # Check the immutable endpoints together, even if a newer revision now
    # exists. Resolving the current endpoint is a separate review-time gate.
    from .document_references import _revisions_without_body

    ids = {str(value) for ref in refs for value in (ref.document_revision_id, ref.section_revision_id)}
    rows = _revisions_without_body(s, ids)
    visible = graphs.links._visible_rows(
        s, actor, pid, ((row.entity_id, row.id) for row in rows.values() if row.project_id == pid),
        types={"document", "section"}, metadata_only=True,
    )
    evidence = graphs._project_evidence(s, visible, refs)
    return BusinessGraphProjection(graph, projection.evidence | evidence)


def composed(base, record):
    """A logical view for proof comparisons. Authoring always uses the unmodified archive."""
    entries = record.get("gap_materials")
    if not entries:
        return base
    graph = copy(base)
    refs = references(record)
    # An existing step and several questions may cite exactly the same
    # immutable row. A key must never acquire two physical meanings.
    by_key = {r.key: r for r in graph.evidence}
    if (any(by_key.setdefault(r.key, r) != r for r in refs)
            or record["project_id"] != str(graph.project_id) or graph.graph_key != record["graph_key"]):
        raise DomainError("VKS_OBJECT_CORRUPT", "题级证据范围或引用键冲突", 409)
    graph.gaps = [copy(g) for g in graph.gaps]
    graph.evidence = list(by_key.values())
    found = set()
    for gap in graph.gaps:
        key = graph_gap_key(graph.graph_key, gap)
        if entry := entries.get(key):
            if key in found or not record["gap_ids"].get(key):
                raise DomainError("VKS_OBJECT_CORRUPT", "题级证据归属不一致", 409)
            found.add(key)
            gap.evidence_keys = list(dict.fromkeys([*gap.evidence_keys, *(r["key"] for r in entry["evidence"])]))
            if entry.get("progress_note"):
                gap.progress_note = entry["progress_note"]
    if found != entries.keys():
        raise DomainError("VKS_OBJECT_CORRUPT", "题级证据对应的问题不存在", 409)
    return graph


def carry(before, after, prior, proposed):
    """Keep evidence on the same permanent question. Re-evaluate changed actions independently."""
    if not prior.get("gap_materials"):
        return
    occupied = {r.key: r.model_dump(mode="json") for r in after.evidence}
    for k, entry in prior["gap_materials"].items():
        if (not prior.get("gap_ids", {}).get(k) or proposed["gap_ids"].get(k) != prior["gap_ids"][k]
                or before.menu.package_key != after.menu.package_key or before.menu.page_ref != after.menu.page_ref):
            continue
        if any(r["key"] in occupied and occupied[r["key"]] != r for r in entry["evidence"]):
            raise DomainError("VKS_INVALID_EVIDENCE", "图谱证据键与题级补证冲突", 422)
        proposed.setdefault("gap_materials", {})[k] = entry


def preview_pair(before, after, prior):
    """Apply publication's question and evidence bindings without editing either draft."""
    if not prior.get("gap_materials"):
        return before, after
    from .business_graph_generation import track_gaps

    proposed = {"project_id": prior["project_id"], "graph_key": prior["graph_key"],
                "gap_ids": track_gaps(before, after, prior)}
    carry(before, after, prior, proposed)
    return composed(before, prior), composed(after, proposed)


def preflight(graphs, s, actor, pid, form, target, ctx, origin, record, choices):
    """Validate the live source first. A snapshot mismatch is diagnostic only."""
    from .graph_gap_context import ReviewContext
    from .graph_review_sources import write_equivalence

    if (record["gap_ids"].get(form.gap_key) != form.gap_id or
            sum(graph_gap_key(form.graph_key, g) == form.gap_key for g in origin.gaps) != 1):
        raise DomainError("VKS_VERSION_CONFLICT", "核实范围已变化，请回读问题", 412)
    gap = next(g for g in origin.gaps if graph_gap_key(form.graph_key, g) == form.gap_key)
    _, required = ReviewContext(origin).scope(gap)
    required = set(required) | material_keys(record, form.gap_key)
    if len({r.key for r in form.evidence}) != len(form.evidence):
        raise DomainError("VKS_INVALID_EVIDENCE", "同一次补证的证据键不能重复", 422)
    if len(graphs._evidence(s, actor, pid, choices, form.evidence)) != len(form.evidence):
        raise DomainError("VKS_NOT_FOUND", "请重新读取工作区可用的文档和章节", 404)
    additions = []
    locators = []
    refs = {r.key: r for r in [*origin.evidence, *references(record)]}
    names = [*gap.evidence_keys, *material_keys(record, form.gap_key)]
    existing = [refs[name] for name in names]
    equivalent = write_equivalence(graphs, s, actor, pid, choices)
    reserved = {ref["key"] for decision in record.get("gap_judgments", {}).values()
                for ref in decision.get("supplements", ())}
    for row in form.evidence:
        doc, section = (s.get(Revision, str(rid)) for rid in (row.document_revision_id, row.section_revision_id))
        if not row.claim.strip() or row.claim not in section.content:
            raise DomainError("VKS_INVALID_EVIDENCE", "请逐字引用当前可读章节", 422)
        locators.append((doc.entity_id, section.entity_id, row.content_sha256, row.claim))
        if row.key in refs or row.key in reserved:
            if row.key in names and (refs[row.key] == row or equivalent(refs[row.key], row)):
                continue
            if refs.get(row.key) != row or row.key in reserved:
                raise DomainError("VKS_INVALID_EVIDENCE", "证据键已占用，请使用新键", 422)
        if any(equivalent(ref, row) for ref in existing):
            continue
        existing.append(row)
        additions.append(row.model_dump(mode="json"))
    checks = {}
    if form.preflight_only:
        from .graph_proofs import proof_keys, proof_map
        from .graph_review_sources import aligned_sources

        matched = graphs._evidence(s, actor, pid, target.choices, form.evidence)
        required.update(proof_keys(proof_map(record).get(form.gap_key)))
        loaded = graphs._load_selection(s, actor, pid, graphs._selected_graphs(
            s, actor, pid, None, str(form.analysis_set_id),
        ), form.graph_key, narrow=True)
        if not loaded:
            raise DomainError("VKS_NOT_FOUND", "请重新读取工作区问题", 404)
        source = project(graphs, s, actor, pid, record, loaded[4])
        if not required <= source.evidence.keys():
            raise DomainError("VKS_FORBIDDEN", "当前问题的依据不可完整读取", 403)
        current = graphs._evidence(s, actor, pid, choices, [refs[k] for k in required])
        fragments = {}
        moved = aligned_sources(graphs, s, actor, pid, choices,
                                {k: source.evidence[k] for k in required - current.keys()}, fragments=fragments)
        checks = {
            "snapshot_misses": [r.key for r in form.evidence if r.key not in matched],
            "pending_question_keys": sorted(required.intersection(ctx.pending_evidence)),
            "pending_other_count": len(set(ctx.pending_evidence).difference(required)),
            "workspace_context_only_keys": sorted(fragments),
            "workspace_unresolved_keys": sorted(required - current.keys() - moved.keys()),
            "new_keys": [r["key"] for r in additions],
        }
    return additions, locators, checks


def step_candidates(graphs, s, actor, pid, form, gap):
    """Offer only visible, current, verbatim step evidence. Never promote it into a proof."""
    selection = graphs._selected_graphs(s, actor, pid, None, str(form.analysis_set_id))
    if not selection:
        return []
    loaded = graphs._load_selection(s, actor, pid, selection, form.graph_key, narrow=True)
    if not loaded:
        return []
    projection = loaded[4]
    steps = {loc.step_key for loc in gap.locations if loc.step_key}
    if gap.target_kind == "scenario":
        scenes = {loc.scenario_key for loc in gap.locations if loc.scenario_key == gap.target_key}
        for scene in projection.graph.scenarios:
            if scene.key in scenes and projection.supported(scene):
                steps.update(step.key for step in projection.scenario(scene, None, canvas=True).steps)
    keys = {k for step in projection.graph.steps if step.key in steps and projection.supported(step)
            for k in step.evidence_keys}
    keys.difference_update(row.key for row in gap.evidence)
    refs = [r for r in projection.graph.evidence if r.key in keys and r.key in projection.evidence]
    if not refs:
        return []
    analysis, _ = graphs.reading.baseline(s, actor, pid, analysis_set_id=str(form.analysis_set_id), graph=True)
    choices, _ = graphs.reading.selections(s, analysis, None)
    visible = graphs._evidence(s, actor, pid, choices, refs)
    candidates = [r for r in reversed(refs) if r.key in visible and r.claim.strip()]
    if len(candidates) > 1 and s.info.get("vks_read_only"):
        chapters = graphs.reading.revision_rows(s, (str(r.section_revision_id) for r in candidates))
        graphs.reading.preload_document_bodies(s, chapters)
    return [r.key for r in candidates if (s.get(Revision, str(r.section_revision_id)).content or "").count(r.claim) == 1]
