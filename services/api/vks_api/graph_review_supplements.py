"""Collect authorized question subtrees for a fresh assessment, never a prior verdict."""

import re
from collections import defaultdict
from functools import cache
from uuid import UUID

from .business_graph_contracts import GraphEvidenceInput
from .business_graph_supplements import GraphSupplements, _key, parse_gap
from .business_graphs import graph_gap_key
from .graph_evolution_menus import slot
from .graph_material import graph_evidence
from .graph_review_sources import question_blocks, same_question_block
from .models import Entity, Revision
from .service import DomainError
from .versioning.graphs import graph_origin

_PENDING = re.compile(
    r"待(?:核对|确认|验证|补充?|核实|采集|取证|办)|未(?:核实|证实|确认|验证)|仍缺|尚缺|缺失资料|现场核对清单"
)


def pending_section(section):
    # Use the parsed ancestry, including parents outside the chapter text.
    # The question heading itself describes the requested facts.
    return any(_PENDING.search(title) for title in section.metadata_json.get("heading_path", ())
               if title != section.name or not parse_gap(section.content))


def context_chapters(s, pairs, associated):
    """Only an authorized question subtree may support a graph-material citation."""
    result = []
    for n, (document, chapter) in enumerate(pairs, 1):
        doc, section = s.get(Revision, document), s.get(Revision, chapter) if chapter else None
        if (not doc or not section or pending_section(section)
                or graph_evidence(doc) and (document, chapter) not in associated):
            result.append(f"C{n}")
    return result


def _unique_slot(pages, ref):
    """A regenerated handle can move only within one unambiguous registered menu."""
    matches = [page for page in pages if page.page["page_ref"] == ref]
    if len(matches) != 1:
        return None
    identity = slot(matches[0])
    return identity if sum(slot(p) == identity for p in pages) == 1 else None


def _same_target(before, after):
    # Additional annotations on a step go to the *new* review with their evidence.
    # This does not establish equality for reusing a judgment, status or receipt.
    if not before or not after or before[:2] != after[:2] or not before[0]:
        return False
    old, new = before[3], after[3]
    if not old or not new:
        return False
    def compatible(left, right):
        if not isinstance(left, dict) or not isinstance(right, dict):
            return left == right
        prior, active = left.get("knowledge", []), right.get("knowledge", [])
        return (prior == active[:len(prior)]
                and {k: v for k, v in left.items() if k != "knowledge"}
                == {k: v for k, v in right.items() if k != "knowledge"})

    if not compatible({k: v for k, v in old.items() if k != "paths"},
                      {k: v for k, v in new.items() if k != "paths"}):
        return False
    left, right = old.get("paths", []), new.get("paths", [])
    return len(left) == len(right) and all(
        x.keys() == y.keys() and all(compatible(x[k], y[k]) if k in ("source", "destination")
                                     else x[k] == y[k] for k in x)
        for x, y in zip(left, right, strict=True)
    )


def _relocated(sup, s, actor, pid, graph, record, choices, direct, refs, scopes):
    """Require a single authorized witness for the page, header and all child sections."""
    graphs = sup.graphs
    current = sup._workspace_scopes(s, pid, graph, record)
    blocks = question_blocks(graphs, s, actor, pid, choices)
    package = str(graph.menu.package_key)

    @cache
    def pages(release_id):
        selected = choices
        digest = None
        if release_id:
            _, release, selected = graph_origin(graphs, s, actor, pid, release_id)
            digest = release.manifest_sha256
        return digest, tuple(graphs.previews._html_pages(s, actor, pid, selected, package_key=package))

    @cache
    def page(release, ref):
        return _unique_slot(pages(release)[1], ref)

    def matches(ref, doc, anchor):
        rid = str(ref.release_id)
        identity = graph.graph_key, ref.release_id, ref.page_ref, ref.gap_key
        active = blocks(doc.id).get(identity)
        if not active or anchor.id not in active[0]:
            return False
        source = sup._visible_sources(s, actor, pid, [ref]).get(_key(ref))
        if not source:
            return False
        _, prior, previous = source
        if not (graph_evidence(prior) and same_question_block(
                s, prior, doc, previous, anchor, blocks(prior.id), blocks(doc.id))):
            return False
        old = scopes(graph.graph_key, rid).get(ref.gap_key)
        if (not _same_target(old, current.get(ref.gap_key)) or old[2] != ref.page_ref
                or pages(rid)[0] != ref.manifest_sha256):
            return False
        location = page(rid, ref.page_ref)
        # The working prototype can itself be newer than the graph's named origin.
        # Resolve all three registrations, even when the handles happen to agree.
        if not location or location != page(str(graph.release_id), graph.menu.page_ref):
            return False
        live = [p for p in pages(None)[1] if slot(p) == location]
        return len(live) == 1 and page(None, live[0].page["page_ref"]) == location

    for key, doc, anchor in direct:
        candidates = [ref for ref in refs if ref.graph_key == graph.graph_key and ref.gap_key == key
                      and str(ref.document_id) == doc.entity_id]
        try:
            valid = [ref for ref in candidates if matches(ref, doc, anchor)]
        except DomainError as error:
            if error.status not in (403, 404, 412, 422) and error.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
                raise
            valid = []
        yield key, doc, anchor, len(valid) == 1


def linked_materials(graphs, s, actor, pid, graph, targets, choices, config, record, current):
    """A direct link to a question heading cannot silently replace its children."""
    sup = GraphSupplements(graphs)
    stored = sup._store(pid, s).links
    scopes = sup._scope_reader(s, actor, pid)
    refs = sup.review_links(s, actor, pid, graph, targets, choices, record,
                            lookup=(stored, sup._baseline_targets(s, actor, pid), scopes))
    blocked, unresolved = set(), set()
    sources = sup._visible_sources(s, actor, pid, refs)
    accepted = {}
    for ref in refs:
        source = sources.get(_key(ref))
        if not source:
            blocked.add(ref.gap_key)
            continue
        _, doc, anchor = source
        if (choices.get(doc.entity_id) != doc.id or doc.id != str(ref.document_revision_id)
                or anchor.id != str(ref.section_revision_id)):
            blocked.add(ref.gap_key)
            continue
        accepted[ref.gap_key, doc.id, anchor.id] = doc, anchor

    direct = {}
    blocks = question_blocks(graphs, s, actor, pid, choices)

    @cache
    def heading(document, chapter, key):
        section = s.get(Revision, chapter)
        if parsed := parse_gap(section.content):
            return section if parsed[0] == key else None
        # A selected child is also an entry into the question. It cannot
        # circumvent checks on the parent, siblings or registered page.
        owners = [ids for (name, _, _, gap_key), (ids, _) in blocks(document).items()
                  if name == graph.graph_key and gap_key == key and chapter in ids]
        if len(owners) != 1:
            return None
        return next((row for sid in owners[0] if (row := s.get(Revision, sid))
                     and (parsed := parse_gap(row.content)) and parsed[0] == key), None)

    for gap in graph.gaps:
        key = graph_gap_key(graph.graph_key, gap)
        if key not in targets:
            continue
        for name in gap.evidence_keys:
            if not (link := current.get(name)):
                continue
            pair = key, str(link.document_revision_id), str(link.section_revision_id)
            if pair in accepted or pair in direct:
                continue
            doc = s.get(Revision, pair[1])
            if not graph_evidence(doc):
                continue
            anchor = heading(doc.id, pair[2], key)
            if anchor and (key, doc.id, anchor.id) not in accepted:
                direct[key, doc.id, anchor.id] = key, doc, anchor

    if direct:
        for key, doc, anchor, proven in _relocated(
                sup, s, actor, pid, graph, record, choices, direct.values(), stored, scopes):
            if not proven:
                unresolved.add(key)
                continue
            accepted[key, doc.id, anchor.id] = doc, anchor

    result = defaultdict(list)
    for (key, _, _), (doc, anchor) in accepted.items():
        ordered, visible = sup._sections(s, actor, pid, choices, s.get(Entity, doc.entity_id), doc)
        headings = [row.id for row in ordered if row.id in visible
                    and (parsed := parse_gap(row.content)) and parsed[0] == key]
        if headings != [anchor.id]:
            blocked.add(key)
            continue
        for section in sup._gap_sections(ordered, anchor):
            if section.id not in visible:
                blocked.add(key)
                break
            if not (excerpt := sup._model_excerpt(section)):
                continue
            if not all(sup._may_send(s, pid, row, config["allow_source"]) for row in (doc, section)):
                blocked.add(key)
                break
            citation = GraphEvidenceInput(
                key="supp_" + UUID(section.id).hex, document_revision_id=doc.id, section_revision_id=section.id,
                content_sha256=section.content_sha256, claim="关联补充资料",
            )
            result[key].append((citation, excerpt))
    return result, blocked, unresolved
