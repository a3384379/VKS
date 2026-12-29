"""Move the graph and its proof inputs together with a supplemental document.

Use the same citation inspector and removal rules as graph evolution. A changed
passage may revoke an intact generated leaf, never an independently edited fact.
"""

from collections import defaultdict
from dataclasses import dataclass
from functools import cache
from types import MappingProxyType

from .business_graph_contracts import BusinessGraphInput
from .business_graph_generation import GenerationTarget
from .graph_evolution import GraphEvolution
from .graph_evolution_contracts import GraphEvidenceRepairChange
from .graph_evolution_projection import branch_keys, evidence_for
from .graph_evolution_repairs import apply_repairs, describe_repair, inspect_citations
from .graph_parse_cache import ParseCache
from .models import Entity, Release, Revision
from .service import DomainError, canonical, sha
from .versioning.graphs import graph_revision


@dataclass
class Migration:
    target: GenerationTarget
    graph: BusinessGraphInput
    gaps: set[str]


def _generated(evolution, s, tree, record, wanted, actor, choices):
    from .graph_review_sources import question_blocks

    blocks = question_blocks(evolution.graphs, s, actor, record["project_id"], choices)
    # A user may have withdrawn and later re-created the same looking leaf.
    # Neither a deterministic key nor the oldest matching change proves continuity.
    scope = record["project_id"], record["graph_key"]
    seen, history, found = set(), [], {}
    remaining = set(wanted)
    while remaining:
        if (record["project_id"], record["graph_key"]) != scope:
            raise DomainError("VKS_OBJECT_CORRUPT", "图谱变更记录超出工作区范围", 409)
        if snapshot := evolution._snapshot(s, record):
            for group in snapshot.groups:
                change = group.change
                if change.kind not in ("branch", "rule", "evidence"):
                    continue
                key = evidence_for(group).key
                if key not in remaining:
                    continue
                remaining.remove(key)
                # A matching pre-existing edge only gained another citation.
                if change.kind == "branch" and group.before_fingerprint != sha(canonical([])):
                    continue
                if not _continuous_source(evolution.service, s, (*history, record), key, change, blocks):
                    continue
                found[key] = change
        if not remaining or not (previous := record.get("previous_graph_ref")):
            break
        if previous in seen:
            raise DomainError("VKS_OBJECT_CORRUPT", "图谱变更历史存在循环引用", 409)
        seen.add(previous)
        history.append(record)
        record = tree.record(previous)
    return found


def _continuous_source(service, s, chain, key, change, blocks):
    from .graph_review_sources import same_question_block

    passage = change.source
    original = s.get(Revision, str(passage.document_revision_id))
    previous = s.get(Revision, str(passage.section_revision_id))
    pid = chain[0]["project_id"]
    if (not original or not previous or original.project_id != pid or previous.project_id != pid
            or not previous.content or previous.content[passage.start:passage.end] != passage.quote):
        return False
    scope = None
    for position, row in enumerate(chain):
        graph = graph_revision(service, s, pid, row).graph
        source = owned_leaf(graph, key, change, allow_edited_action=position == 0)
        citation = next((e for e in graph.evidence if e.key == key), None)
        if not source or not citation or citation.claim != passage.quote:
            return False
        doc = s.get(Revision, str(citation.document_revision_id))
        part = s.get(Revision, str(citation.section_revision_id))
        if (not doc or not part or doc.project_id != pid or part.project_id != pid
                or doc.entity_id != original.entity_id or part.entity_id != previous.entity_id
                or part.content_sha256 != citation.content_sha256 or not same_question_block(
                    s, original, doc, previous, part, blocks(original.id), blocks(doc.id),
                )):
            return False
        scene = next((r for r in graph.scenarios if r.key == change.scenario_key), None)
        if not scene or source.key not in scene.step_keys:
            return False
        current = (scene.label, scene.applicability, scene.start_step, source.module_key, source.label, source.action)
        if scope is not None and scope != current:
            return False
        scope = current
    return True


def owned_leaf(base, key, change, *, allow_edited_action=False):
    """Identify the exact generated leaf. An edited action precludes withdrawal and review."""
    steps = {row.key: row for row in base.steps}
    source = steps.get(change.step_key)
    if not source or key not in source.evidence_keys:
        return None
    allowed = {("steps", source.key)}
    if change.kind == "branch":
        node_key, edge_key = branch_keys(change)
        node = steps.get(node_key)
        edge = next((e for e in base.transitions if e.key == edge_key), None)
        scene = next((r for r in base.scenarios if r.key == change.scenario_key), None)
        if (
            not node
            or not edge
            or not scene
            or node_key not in scene.step_keys
            or node_key in scene.main_path
            or edge_key not in scene.transition_keys
            or (node_key in scene.terminal_steps) != change.terminates
            or (not allow_edited_action and node.action != change.source.quote)
            or node.knowledge
            or node.module_key != source.module_key
            or node.label != change.label
            or node.evidence_keys != [key]
            or edge.kind != "conditional"
            or edge.from_step != source.key
            or edge.to_step != node.key
            or edge.condition != change.condition
            or edge.outcome != change.label
            or edge.evidence_keys != [key]
            or any(node.key in (e.from_step, e.to_step) for e in base.transitions if e != edge)
            or any(node.key in row.step_keys and row.key != change.scenario_key for row in base.scenarios)
            or any(row.step_key == node.key for row in base.effects)
            or any(row.source_step_key == node.key for row in base.impacts)
            or any(g.target_key in (node.key, edge.key) for g in base.gaps)
        ):
            return None
        allowed.update((("transitions", edge.key), ("steps", node.key)))
    attached = [(r.kind, r.condition, r.text) for r in source.knowledge if r.evidence_key == key]
    if change.kind == "rule":
        if not change.knowledge_kind or attached != [(change.knowledge_kind, change.condition, change.source.quote)]:
            return None
    elif attached:
        return None
    if key in base.evidence_keys or any(key in gap.evidence_keys for gap in base.gaps):
        return None
    if any(
        key in row.evidence_keys and (field, row.key) not in allowed
        for field in ("steps", "transitions", "effects", "scenarios", "data_objects", "impacts")
        for row in getattr(base, field)
    ):
        return None
    return source


def _withdrawal(base, key, change, alignments):
    """Prove ownership before removing an inferred leaf and its dependencies."""
    source = owned_leaf(base, key, change)
    if not source:
        return None
    independent = [k for k in source.evidence_keys if k != key and alignments[k].current]
    if not independent:
        return None
    repair = GraphEvidenceRepairChange(
        kind="evidence_repair",
        action="withdraw",
        evidence_key=key,
        independent_evidence_keys=independent,
        reason="补充资料已修订，撤回失去原文支持的自动推断",
    )
    return describe_repair(base, repair, alignments[key], None)


_block_syntax = ParseCache(128, 1024 * 1024)


def _parsed_blocks(raw):
    from .business_graph_supplements import _supplement_blocks

    if len(raw) > 64 * 1024:
        return _supplement_blocks(raw)
    parsed = _block_syntax.get(raw)
    if parsed is None:
        manifest, header, blocks = _supplement_blocks(raw)
        parsed = _block_syntax.remember(raw, (manifest, header, MappingProxyType(blocks)), len(raw))
    return parsed


def _blocks(service, s, actor, pid, choices, doc):
    """Index the authorized section membership once for each document revision."""
    from .business_graph_supplements import parse_gap

    # Only Markdown syntax can be shared. Rebuild the authorized subtree
    # using this document's revision IDs, section order and current visibility.
    manifest, header, blocks = _parsed_blocks(doc.content.encode())
    ordered, visible = service._sections(s, actor, pid, choices, s.get(Entity, doc.entity_id), doc)
    anchors = defaultdict(list)
    for row in ordered:
        if gap := parse_gap(row.content):
            anchors[gap[0]].append(row)
    result = {}
    for key, rows in anchors.items():
        if len(rows) != 1 or key not in blocks:
            continue
        sections = {row.id for row in service._gap_sections(ordered, rows[0])}
        if sections and sections <= visible:
            result[(manifest[0], manifest[1], manifest[3], key)] = sections, (header, blocks[key])
    return result


def _plan(service, s, actor, pid, selection, record, refs, stale):
    evolution = GraphEvolution(service.graphs)
    tree, _ = selection
    graph_key = record["graph_key"]
    base, origin, revision = evolution._versioned_base(s, actor, pid, selection, graph_key)
    # A single target snapshot must contain every replacement.
    release = max({r.source_release_id for r in refs}, key=lambda rid: s.get(Release, str(rid)).created_at)
    target = evolution._target(s, actor, pid, base, origin, str(release), evolution._version(base, revision))
    aligned = inspect_citations(evolution, s, actor, pid, base, origin, target)
    if any(a.hidden or (not a.current and k not in stale) for k, a in aligned.items()):
        return None

    @cache
    def blocks(rid, current):
        return _blocks(service, s, actor, pid, target.choices if current else origin.choices, s.get(Revision, rid))

    by_document = defaultdict(list)
    for key in stale:
        by_document[str(aligned[key].original.document_revision_id)].append(key)
    owners = {}
    indirect = {str(r.document_id) for r in refs if r.graph_key != graph_key}
    if indirect:
        from .graph_review_sources import write_equivalence

        equivalent = write_equivalence(service.graphs, s, actor, pid, target.choices)
        # A different graph can supply a destination release, never ownership
        # of a question, permission to withdraw a leaf, or a replacement claim.
        for key in stale:
            item = aligned[key]
            source = s.get(Revision, str(item.original.document_revision_id))
            if source.entity_id in indirect:
                if not item.current or not equivalent(item.original, item.current):
                    return None
                owners[key] = None
    for ref in refs:
        rid = str(ref.document_revision_id)
        if target.choices.get(str(ref.document_id)) != rid:
            return None
        if ref.graph_key != graph_key:
            continue
        doc = s.get(Revision, rid)
        identity = ref.graph_key, ref.release_id, ref.page_ref, ref.gap_key
        current = blocks(rid, True).get(identity)
        if not current or str(ref.section_revision_id) not in current[0]:
            return None
        for old_id, keys in by_document.items():
            old = s.get(Revision, old_id)
            if old.entity_id != doc.entity_id:
                continue
            prior = blocks(old_id, False).get(identity)
            if not prior:
                continue
            for k in keys:
                item = aligned[k]
                if str(item.original.section_revision_id) in prior[0]:
                    if item.current and str(item.current.section_revision_id) not in current[0]:
                        return None
                    if k in owners and owners[k] != ref.gap_key:
                        return None
                    owners[k] = ref.gap_key
    if owners.keys() != stale:
        return None
    changed = {key for key in stale if not aligned[key].current}
    repairs = []
    if changed:
        generated = _generated(evolution, s, tree, record, changed, actor, target.choices)
        for key in sorted(changed):
            if key not in generated or not (repair := _withdrawal(base, key, generated[key], aligned)):
                return None
            repairs.append(repair)
    rules, _ = evolution._tracked(s, pid, selection, graph_key, base)
    cleaned, _, _ = apply_repairs(base, repairs, aligned, rules) if repairs else (base, [], rules)
    graph, _ = evolution._reanchor(s, actor, pid, cleaned, origin, target, aligned)
    evolution.authoring._validate_links(s, actor, pid, target, graph, selection=selection)
    return Migration(target, graph, set(owners.values()) - {None})


def migration_plans(service, s, actor, pid, selection, live, references):
    if not selection:
        return [], set()
    tree, root = selection
    selected = set(live.values())
    grouped = defaultdict(list)
    for ref in references:
        if live.get(str(ref.document_id)) == str(ref.document_revision_id):
            grouped[ref.graph_key].append(ref)
    plans, unresolved = [], set()
    by_doc = defaultdict(list)
    for group in grouped.values():
        for ref in group:
            by_doc[str(ref.document_id)].append(ref)
    if not by_doc:
        return plans, unresolved

    @cache
    def document(rid):
        row = s.get(Revision, rid)
        return row.entity_id if row and row.project_id == pid else None

    for graph_key, pointer in tree.items(pid, root, "graphs"):
        record = tree.record(pointer)
        base = graph_revision(service.service, s, pid, record).graph
        affected = {e.key: document(str(e.document_revision_id)) for e in base.evidence
                    if str(e.document_revision_id) not in selected and document(str(e.document_revision_id)) in by_doc}
        if not affected:
            continue
        stale = set(affected)
        refs = []
        for doc in sorted(set(affected.values())):
            local = [r for r in by_doc[doc] if r.graph_key == graph_key]
            refs.extend(local or by_doc[doc])
        try:
            plan = _plan(service, s, actor, pid, selection, record, refs, stale)
        except DomainError as error:
            if error.status not in (403, 404) and error.code not in (
                "VKS_INVALID_SCOPE",
                "VKS_INVALID_EVIDENCE",
                "VKS_STATE_CONFLICT",
            ):
                raise
            plan = None
        if plan:
            plans.append(plan)
        else:
            unresolved.update(r.gap_key for r in refs if r.graph_key == graph_key)
    return plans, unresolved
