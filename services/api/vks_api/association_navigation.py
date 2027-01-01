"""Follow indexes only through current authorized, unambiguous document references."""

import re
from collections import Counter

from markdown_it import MarkdownIt
from sqlalchemy import select

from .association_roles import blocked
from .models import DocumentReferenceIndex, Evidence, Relation, Revision


def _links(text):
    """Return link destinations only for a pure Markdown index, never mixed prose."""
    result = []
    depth = 0
    for token in MarkdownIt("commonmark").parse(text):
        if token.type in {"fence", "code_block", "html_block", "heading_open"}:
            return None
        for child in token.children or ():
            if child.type == "link_open":
                result.append(child.attrGet("href"))
                depth += 1
            elif child.type == "link_close":
                depth -= 1
            elif not depth and (child.type in {"image", "html_inline", "code_inline"}
                                or child.type == "text" and re.search(r"\w", child.content)):
                return None
    return result or None


def _children(row, document, authorized):
    # Only a real, complete heading subtree can qualify. A missing member may
    # carry a restriction or identify a sibling boundary.
    ids = document.metadata_json.get("section_revision_ids", ())
    if row["revision_id"] not in ids or not (level := re.match(r"^(#{1,6})\s", row["content"])):
        blocked("navigation_unresolved")
    children = []
    depth = 7
    for rid in ids[ids.index(row["revision_id"]) + 1:]:
        target = authorized.get(rid)
        if not target or target["document_revision_id"] != document.id:
            blocked("source_unavailable")
        marker = re.match(r"^(#{1,6})\s", target["content"])
        if not marker:
            blocked("navigation_unresolved")
        size = len(marker[1])
        if size <= len(level[1]):
            break
        if size <= depth:
            children.append(target)
            depth = size
        else:
            # A body and further descendants can carry independent constraints.
            # Refuse an incomplete flattening of a nested scope.
            blocked("navigation_unresolved")
    if not children:
        blocked("navigation_unresolved")
    return children


def _targets(service, s, actor, analysis, row, links, authorized):
    from .document_references import _index_data

    pid, rid = analysis.project_id, row["revision_id"]
    state, generation, refs, _ = _index_data(
        service, s, analysis, None, condition=DocumentReferenceIndex.source_section_revision_id == rid,
    )
    if (state not in {"ready", "partial"} or not generation or len(refs) != len(links)
            or Counter(links) != Counter(r.get("href", r["raw_href"]) for r in refs)):
        blocked("navigation_unresolved")
    edges = {edge.to_revision_id: edge for edge in s.scalars(select(Relation).where(
        Relation.analysis_set_id == analysis.id, Relation.project_id == pid, Relation.from_revision_id == rid,
        Relation.relation_type == "references",
    ))}
    results = {}
    for ref in refs:
        source, dest = ref["source"], ref["target"]
        if (ref["excluded"] or ref["resolution_status"] != "resolved" or not ref["source_range"]
                or source["section_revision_id"] != rid or source["document_revision_id"] != row["document_revision_id"]):
            blocked("navigation_unresolved")
        endpoint = dest["section_revision_id"] or dest["document_revision_id"]
        edge = edges.get(endpoint)
        if (not edge or edge.excluded or edge.validity_status != "valid"
                or ref["id"] not in edge.metadata_json.get("reference_ids", [])
                or not service._visible_relation(s, actor, pid, edge)
                or not edge.evidence_ids or not all(service._visible_evidence(s, actor, pid, s.get(Evidence, eid))
                                                   for eid in edge.evidence_ids)):
            blocked("navigation_unresolved")
        target = authorized.get(endpoint)
        if not dest["section_revision_id"]:
            document = s.get(Revision, endpoint)
            if not document or not service._visible_revision(s, actor, pid, document):
                blocked("source_unavailable")
            ids = document.metadata_json.get("section_revision_ids", ())
            target = authorized.get(ids[0]) if len(ids) == 1 else None
        if not target or target["document_revision_id"] != dest["document_revision_id"]:
            blocked("navigation_unresolved")
        href = ref.get("href", ref["raw_href"])
        if href in results and results[href] != target:
            blocked("navigation_unresolved")
        results[href] = target
    return [results[href] for href in links]


def resolve_index(service, s, actor, analysis, row, authorized, visited=(), *, budget=None):
    from .association_grounding import SourceSlot
    from .association_lineage import passage

    if budget is None:
        budget = [60]
    budget[0] -= 1
    rid = row["revision_id"]
    if rid in visited or len(visited) >= 8 or budget[0] < 0:
        blocked("navigation_unresolved")
    body = passage(row["name"], row["content"])
    links = _links(body) if "]" in body else None
    if links or not body:
        from .association_protection import _RULE, _SCOPE

        # Following links must not turn a restriction or counterexample
        # into a standalone affirmative instruction.
        if _SCOPE.search(row["name"]) or _RULE.search(row["name"]) or links and _SCOPE.search(body):
            blocked("navigation_unresolved")
    if links:
        targets = _targets(service, s, actor, analysis, row, links, authorized)
    elif not body:
        document = s.get(Revision, row["document_revision_id"])
        if not document or not service._visible_revision(s, actor, analysis.project_id, document):
            blocked("source_unavailable")
        targets = _children(row, document, authorized)
    elif SourceSlot.read(row).blocks:
        return [row]
    else:
        blocked("source_invalid")
    return [chapter for target in targets
            for chapter in resolve_index(service, s, actor, analysis, target, authorized, (*visited, rid), budget=budget)]


def unchanged_sequence(prior, current, item):
    """Recognize a sole, unchanged Mermaid sequence. Never treat code as prose."""
    from .association_continuity import _chapter

    if ("```mermaid" not in item["content"] or current.entity_id != prior.entity_id
            or current.name != prior.name or current.name != item["name"]
            or prior.content != current.content or item["content"] != current.content
            or prior.metadata_json.get("heading_path") != current.metadata_json.get("heading_path")):
        return False
    chapter = _chapter(item)
    if not chapter or not chapter.level:
        return False
    lines = chapter.body.splitlines()
    if lines[:2] != ["```mermaid", "sequenceDiagram"] or lines[-1] != "```":
        return False
    # Small declarative subset. Require named endpoints, balanced alternatives
    # and actual messages. No directives, comments, HTML, links or execution.
    actors = set()
    alternatives = []
    messages = 0
    for line in lines[2:-1]:
        line = line.strip()
        if not line:
            continue
        if re.search(r"[<`%&;{}\[\]\\]", line):
            return False
        if actor := re.fullmatch(r"(?:participant|actor) (\w+)(?: as \S.*)?", line):
            if actor[1] in actors or messages or alternatives:
                return False
            actors.add(actor[1])
        elif arrow := re.fullmatch(r"(\w+)--?>>?(\w+):\s*\S.*", line):
            if arrow[1] not in actors or arrow[2] not in actors:
                return False
            messages += 1
        elif branch := re.fullmatch(r"(alt|opt) +\S.*", line):
            alternatives.append((branch[1], messages))
        elif (re.fullmatch(r"else +\S.*", line) and alternatives
              and alternatives[-1][0] == "alt" and messages > alternatives[-1][1]):
            alternatives[-1] = ("alt", messages)
        elif note := re.fullmatch(r"Note over (\w+)(?:, *(\w+))?: *\S.*", line):
            # Notes are annotations, never an interaction or a branch body.
            if not messages or note[1] not in actors or (note[2] and note[2] not in actors):
                return False
        elif line == "end" and alternatives and messages > alternatives[-1][1]:
            alternatives.pop()
        else:
            return False
    return not alternatives and messages > 0
