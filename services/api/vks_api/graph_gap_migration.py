"""Move the graph and its proof inputs together with a supplemental document.

Use the same citation inspector and removal rules as graph evolution. A changed
passage may revoke an intact generated leaf, never an independently edited fact.
"""

from collections import defaultdict
from dataclasses import dataclass
from functools import cache

from .business_graph_contracts import BusinessGraphInput
from .business_graph_generation import GenerationTarget
from .graph_evolution import GraphEvolution
from .graph_evolution_contracts import GraphEvidenceRepairChange
from .graph_evolution_projection import branch_keys, evidence_for
from .graph_evolution_repairs import apply_repairs, describe_repair, inspect_citations
from .models import Entity, Release, Revision
from .service import DomainError
from .versioning.graphs import graph_revision


@dataclass
class Migration:
    target: GenerationTarget
    graph: BusinessGraphInput
    gaps: set[str]
    identical: frozenset[str]


def _generated(evolution, s, tree, record, wanted):
    found = {}
    while wanted - found.keys():
        if snapshot := evolution._snapshot(s, record):
            for group in snapshot.groups:
                if group.change.kind in ("branch", "rule", "evidence"):
                    key = evidence_for(group).key
                    if key in wanted:
                        found.setdefault(key, group.change)
        if not (previous := record.get("previous_graph_ref")):
            break
        record = tree.record(previous)
    return found


def _withdrawal(base, key, change, alignments):
    """Prove ownership before removing an inferred leaf and its dependencies."""
    steps = {row.key: row for row in base.steps}
    source = steps.get(change.step_key)
    if not source or key not in source.evidence_keys:
        return None
    allowed = {source.key}
    if change.kind == "branch":
        node_key, edge_key = branch_keys(change)
        node = steps.get(node_key)
        edge = next((e for e in base.transitions if e.key == edge_key), None)
        if (
            not node
            or not edge
            or node.action != change.source.quote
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
        allowed.update((edge.key, node.key))
    elif change.kind == "rule":
        if not any(item.evidence_key == key and item.text == change.source.quote for item in source.knowledge):
            return None
    if key in base.evidence_keys or any(key in gap.evidence_keys for gap in base.gaps):
        return None
    if any(
        key in row.evidence_keys and row.key not in allowed
        for rows in (base.steps, base.transitions, base.effects, base.scenarios, base.data_objects, base.impacts)
        for row in rows
    ):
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


def _blocks(service, s, actor, pid, choices, doc):
    """Index the authorized section membership once for each document revision."""
    from .business_graph_supplements import _supplement_blocks, parse_gap

    manifest, header, blocks = _supplement_blocks(doc.content.encode())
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
    identical = set()
    for ref in refs:
        rid = str(ref.document_revision_id)
        if target.choices.get(str(ref.document_id)) != rid:
            return None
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
                    # Appending the next heading changes the preceding section's
                    # terminal newline. Compare both authenticated revisions and
                    # the entire question block, not the passage in isolation.
                    if item.current and prior[1] == current[1]:
                        before, after = (
                            s.get(Revision, str(e.section_revision_id)) for e in (item.original, item.current)
                        )
                        if (
                            before.content_sha256 == item.original.content_sha256
                            and after.content_sha256 == item.current.content_sha256
                            and before.content.rstrip("\r\n") == after.content.rstrip("\r\n")
                        ):
                            identical.add(k)
                    owners[k] = ref.gap_key
    if owners.keys() != stale:
        return None
    changed = {key for key in stale if not aligned[key].current}
    repairs = []
    if changed:
        generated = _generated(evolution, s, tree, record, changed)
        for key in sorted(changed):
            if key not in generated or not (repair := _withdrawal(base, key, generated[key], aligned)):
                return None
            repairs.append(repair)
    rules, _ = evolution._tracked(s, pid, selection, graph_key, base)
    cleaned, _, _ = apply_repairs(base, repairs, aligned, rules) if repairs else (base, [], rules)
    graph, _ = evolution._reanchor(s, actor, pid, cleaned, origin, target, aligned)
    evolution.authoring._validate_links(s, actor, pid, target, graph, selection=selection)
    return Migration(target, graph, set(owners.values()), frozenset(identical))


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
    for graph_key, refs in grouped.items():
        pointer = tree.find(pid, root, "graphs", graph_key)
        if not pointer:
            continue
        record = tree.record(pointer)
        base = graph_revision(service.service, s, pid, record).graph
        docs = {str(r.document_id) for r in refs}
        stale = {
            e.key
            for e in base.evidence
            if str(e.document_revision_id) not in selected
            and s.get(Revision, str(e.document_revision_id)).entity_id in docs
        }
        if not stale:
            continue
        affected = {s.get(Revision, str(e.document_revision_id)).entity_id for e in base.evidence if e.key in stale}
        refs = [r for r in refs if str(r.document_id) in affected]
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
            unresolved.update(r.gap_key for r in refs)
    return plans, unresolved
