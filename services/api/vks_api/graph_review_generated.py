"""Authorize an existing supplement behind its own generated branch, never an old verdict."""

from .graph_evolution_projection import branch_keys
from .graph_material import graph_evidence
from .graph_review_sources import question_blocks, same_question_block
from .models import Revision


def _bound(s, blocks, ref, doc, citation, passage, *, repairing):
    identity = ref.graph_key, ref.release_id, ref.page_ref, ref.gap_key
    selected = blocks(doc.id)
    if identity not in selected or str(ref.section_revision_id) not in selected[identity][0]:
        return False
    if repairing:
        # Validate the pre-repair graph against its original, authorized block.
        # The replacement is checked separately by the migration planner.
        old = s.get(Revision, str(citation.document_revision_id))
        if not old or old.entity_id != doc.entity_id or not graph_evidence(old):
            return False
        doc, selected = old, blocks(old.id)
    if (identity not in selected or str(citation.document_revision_id) != doc.id
            or str(citation.section_revision_id) not in selected[identity][0] or citation.claim != passage.quote):
        return False
    original = s.get(Revision, str(passage.document_revision_id))
    previous = s.get(Revision, str(passage.section_revision_id))
    current = s.get(Revision, str(citation.section_revision_id))
    return bool(original and previous and current and original.entity_id == doc.entity_id
                and graph_evidence(original) and previous.content
                and previous.content[passage.start:passage.end] == passage.quote
                and current.content_sha256 == citation.content_sha256
                and same_question_block(s, original, doc, previous, current, blocks(original.id), selected))


def generated_paths(sup, s, actor, pid, graph, record, choices, ref, before, after, *, replacing=False, repairing=False):
    """Only the extra paths produced from this same fully visible question may differ.

    Replacing the registered document can leave an edited leaf pending. Such a leaf
    cannot authorize review, withdrawal or reuse of a historical decision.
    """
    from .business_graph_generation import review_contexts
    from .business_graph_supplements import _key
    from .business_graphs import graph_gap_key
    from .graph_evolution import GraphEvolution
    from .graph_gap_migration import _generated, owned_leaf
    from .graph_review_supplements import page_registration
    from .versioning.state_tree import StateTree

    if replacing and repairing:
        return False
    if (not before[0] or before[:3] != after[:3] or ref.page_ref != graph.menu.page_ref
            or choices.get(str(ref.document_id)) != str(ref.document_revision_id)):
        return False
    old, new = before[3], after[3]
    if not old or not new or {k: v for k, v in old.items() if k != "paths"} != {
        k: v for k, v in new.items() if k != "paths"
    }:
        return False
    left, right = old.get("paths", []), new.get("paths", [])
    if len(right) <= len(left) or left != right[:len(left)]:
        return False
    gap = next((g for g in graph.gaps if graph_gap_key(graph.graph_key, g) == ref.gap_key), None)
    if not gap:
        return False
    edges = {}
    for path in right[len(left):]:
        ends = path["transition"]
        matches = [e for e in graph.transitions if e.from_step == gap.target_key == ends["from_step"]
                   and e.to_step == ends["to_step"]]
        if len(matches) != 1 or len(matches[0].evidence_keys) != 1:
            return False
        key = matches[0].evidence_keys[0]
        if key in edges:
            return False
        edges[key] = matches[0]
    source = sup._visible_sources(s, actor, pid, [ref]).get(_key(ref))
    if not source or not graph_evidence(source[1]) or not page_registration(sup.graphs, s, actor, pid, graph, choices)(ref):
        return False
    tree = StateTree.for_read(sup.service.objects, s)
    generated = _generated(GraphEvolution(sup.graphs), s, tree, record, set(edges), actor, choices)
    if generated.keys() != edges.keys():
        return False
    rid = str(ref.release_id)
    selection = sup.graphs._selected_graphs(s, actor, pid, rid, None)
    prior = (sup.graphs._load_selection(s, actor, pid, selection, graph.graph_key) if selection
             else sup.graphs._load(s, actor, pid, rid, graph.graph_key))
    if not prior:
        return False
    projection = prior[4]
    original = review_contexts(projection.graph).get(ref.gap_key)
    if not original or not set(original[1]) <= projection.evidence.keys():
        return False
    visible = {scene.key for scene in projection.scenarios() if any(
        g.key == ref.gap_key for g in projection.scenario(scene, lambda _: None, gaps_only=True)
    )}
    scenes = {r.key: r for r in projection.graph.scenarios if r.key in visible}
    blocks = question_blocks(sup.graphs, s, actor, pid, choices)
    evidence = {e.key: e for e in graph.evidence}
    for key, edge in edges.items():
        change = generated.get(key)
        old_scene = scenes.get(change.scenario_key)
        scene = next((r for r in graph.scenarios if r.key == change.scenario_key), None)
        if (not old_scene or not scene or change.step_key not in old_scene.step_keys
                or (scene.label, scene.applicability, scene.start_step)
                != (old_scene.label, old_scene.applicability, old_scene.start_step)
                or change.kind != "branch" or branch_keys(change) != (edge.to_step, edge.key)
                or [r.key for r in graph.scenarios if edge.key in r.transition_keys] != [change.scenario_key]
                or not owned_leaf(graph, key, change, allow_edited_action=replacing)
                or key not in evidence or not _bound(s, blocks, ref, source[1], evidence[key], change.source,
                                                     repairing=repairing)):
            return False
    return True
