"""Transaction-local barriers between document scans, graph authors and named snapshots."""

from sqlalchemy import select

from .models import Job
from .service import DomainError, canonical, sha


def pending_update(s, pid, aid):
    """Use the same set of writers for scheduling and the actual snapshot fence."""
    from .graph_evolution_runs import JOB_KIND

    jobs = s.scalars(select(Job).where(
        Job.project_id == pid, Job.kind == JOB_KIND,
        Job.state.not_in(("succeeded", "failed", "cancelled")),
        Job.input_json["analysis_set_id"].as_string() == aid,
        Job.input_json["auto_graph"]["source"].as_string().is_not(None),
    ))
    for job in jobs:
        params = job.input_json["auto_graph"]
        if not params.get("preview") and not params.get("analyze_only"):
            return job


def require_settled(s, pid, aid, actor):
    """Called inside the idempotent save, under the workspace write fence. Never sleep under it."""
    if job := pending_update(s, pid, aid):
        details = {"reason": "graph_update_pending", "snapshot_saved": False}
        if job.created_by == actor.id:
            details.update(job_id=job.id, state=job.state)
        raise DomainError(
            "VKS_STATE_CONFLICT", "图谱更新尚未完成，未保存快照。请等更新结束后回读工作区，再保存当前版本。",
            409, details,
        )


def require_current_sources(evolution, s, actor, pid, aid, commit, digest=None):
    """A status checkpoint or a sibling graph commit can advance the head without changing inputs."""
    from .versioning.export import selected_entities
    from .versioning.state_tree import StateTree

    if not commit or commit.project_id != pid or commit.analysis_set_id != aid:
        raise DomainError("VKS_VERSION_CONFLICT", "图谱分析来源不再属于当前工作区", 412)
    # The scan can match even previously unlinked documents. Verify membership as
    # well as revisions against live selections, including non-versioned writers.
    current = evolution._source_scope(s, actor, pid, aid, None)
    if digest is None:
        tree = StateTree.for_read(evolution.service.objects, s)
        original = selected_entities(evolution.service, tree, pid, commit.root_hash)
        digest = sha(canonical({k: v[0] for k, v in original.items()}))
    if sha(canonical(current)) != digest:
        raise DomainError("VKS_STATE_CONFLICT", "分析期间资料版本已变化，未写入旧图谱。请使用最新资料重新分析。",
                          409, {"reason": "graph_sources_changed"})


def require_same_question(graphs, s, actor, pid, form, ctx, record, origin, choices):
    """Bridge a single unrelated graph edit for a local append, never a whole-graph save."""
    from .assessment_inheritance import review_index, review_pins
    from .business_graph_generation import review_contexts
    from .business_graphs import graph_gap_key
    from .graph_gap_materials import composed
    from .graph_proofs import proof_keys, proof_map
    from .graph_review_identity import review_selection
    from .graph_review_sources import write_equivalence
    from .versioning.graphs import GRAPH_WORKSPACE, graph_revision

    def conflict(reason):
        raise DomainError("VKS_VERSION_CONFLICT", "问题范围、来源或核实记录已变化，请保存最新快照并回读该题。",
                          412, {"reason": "question_changed", "check": reason})

    graph, key = form.graph_key, form.gap_key
    frozen = graphs._selected_graphs(s, actor, pid, str(form.release_id), None)
    active = graphs._selected_graphs(s, actor, pid, None, str(form.analysis_set_id))
    if not frozen or not active:
        conflict("scope")
    tree, root = frozen
    ref = tree.find(pid, root, "graphs", graph)
    if not ref:
        conflict("parent")
    if not record.get("previous_graph_ref"):
        # Manual graph edits can omit the evolution chain. Accept only an
        # immediate, non-restore publication with both endpoints recorded.
        from .models import Release
        from .versioning.models import CommitChange, ProjectCommit, ProjectHead

        head = s.get(ProjectHead, pid)
        live = s.get(ProjectCommit, head.head_commit_id) if head else None
        snapshot = s.get(Release, str(form.release_id))
        change = s.get(CommitChange, (live.id, "graphs", graph)) if live else None
        if (not snapshot or not change or live.kind != "graph.update" or live.restore_source_id
                or live.parent_id != snapshot.commit_id or change.project_id != pid
                or change.before_ref != ref or change.after_ref != active[0].find(pid, active[1], "graphs", graph)):
            conflict("parent")
    elif ref != record["previous_graph_ref"]:
        conflict("parent")
    service = graphs.links.service
    prior = review_selection(service, s, pid, tree.record(ref))
    for field in ("gap_ids", "gap_judgments", "gap_invalidations", "gap_reviews", "review_history",
                  "gap_materials", "auto_resolved_gaps"):
        if prior.get(field, {}).get(key) != record.get(field, {}).get(key):
            conflict("metadata")
    if record.get("gap_ids", {}).get(key) != form.gap_id or proof_map(prior).get(key) != proof_map(record).get(key):
        conflict("identity_or_proof")

    old = composed(graph_revision(service, s, pid, prior).graph, prior)
    new = composed(origin, record)
    if old.menu != new.menu or old.title != new.title or old.default_scenario_key != new.default_scenario_key:
        conflict("menu")

    def scope(g):
        gaps = [item for item in g.gaps if graph_gap_key(graph, item) == key]
        if len(gaps) != 1:
            conflict("gap")
        gap = gaps[0]
        context = review_contexts(g).get(key)
        if not context or not context[0]:
            conflict("target")
        # A scene-level question also depends on steps inside the scene.
        # ReviewContext by itself includes only incident conditional paths.
        scene_rows = []
        for scene in g.scenarios:
            if scene.key == gap.target_key:
                scene_rows.append(scene)
                scene_rows.extend(step for step in g.steps if step.key in scene.step_keys)
                scene_rows.extend(edge for edge in g.transitions if edge.key in scene.transition_keys)
                scene_rows.extend(effect for effect in g.effects if effect.step_key in scene.step_keys)
                scene_rows.extend(impact for impact in g.impacts if impact.scenario_key == scene.key)
        return gap, context, scene_rows

    left, right = scope(old), scope(new)
    if left != right:
        conflict("context")
    required = set(left[1][1]) | set(proof_keys(proof_map(record).get(key)))
    required.update(k for row in left[2] for k in row.evidence_keys)

    def bindings(selection, row):
        tree, root = selection
        pins = review_pins(review_index(tree, pid, root), row)
        marker = tree.record(tree.find(pid, root, "workspace", GRAPH_WORKSPACE))
        links = tree.record(marker["gap_state_ref"]) if marker.get("gap_state_ref") else {}
        if links and links.get("project_id") != pid:
            conflict("scope")
        return (
            pins.get("assessment_pins", {}).get(key),
            {k: v for k, v in pins.get("citation_pins", {}).items() if k in required},
            [link for link in links.get("links", ()) if link["graph_key"] == graph and link["gap_key"] == key],
        )

    if bindings(frozen, prior) != bindings(active, record):
        conflict("bindings")
    before, after = ({e.key: e for e in g.evidence} for g in (old, new))
    if not required or required.intersection(ctx.pending_evidence) or not required <= before.keys() & after.keys():
        conflict("references")
    # Even exact references must still be visible and selected. A context-only
    # fragment or an inaccessible predecessor cannot authorize this bridge.
    equivalent = write_equivalence(graphs, s, actor, pid, choices)
    if not all(equivalent(before[k], after[k]) for k in required):
        conflict("equivalence")
