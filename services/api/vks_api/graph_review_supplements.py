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
from .interactive_targets import package_root_ids, prefetch_menu_roots, selected_roots
from .models import Entity, Revision
from .service import DomainError

# A maintained chapter can contain a copy of the material that is under
# review. Its marker can only restrict use, never grant source equivalence.
_NOTE = re.compile(r"<!-- vks:note:[a-f0-9]{64} -->")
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
        if (not doc or not section or pending_section(section) or _NOTE.search(section.content or "")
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


def _compatible(left, right, *, allow_extension=False):
    if not isinstance(left, dict) or not isinstance(right, dict):
        return left == right
    prior, active = left.get("knowledge", []), right.get("knowledge", [])
    if active[:len(prior)] != prior:
        return False
    old = {k: v for k, v in left.items() if k != "knowledge"}
    new = {k: v for k, v in right.items() if k != "knowledge"}
    if allow_extension and old.get("action") != new.get("action"):
        # Only a complete, retained instruction on an existing path can be
        # extended. The text is never evidence for the newly added outcomes.
        first = old.pop("action", "")
        current = new.pop("action", "")
        if (not isinstance(first, str) or not isinstance(current, str)
                or not first.endswith(("。", "！", "？", ".", "!", "?"))
                or not current.startswith(first) or not current[len(first):].strip()):
            return False
    return old == new


def _compatible_path(left, right, *, allow_extension=False):
    return left.keys() == right.keys() and all(
        _compatible(left[k], right[k], allow_extension=allow_extension)
        if k in ("source", "destination") else left[k] == right[k]
        for k in left
    )


def _same_target(before, after):
    # Additional annotations on a step go to the *new* review with their evidence.
    # This does not establish equality for reusing a judgment, status or receipt.
    if not before or not after or before[:2] != after[:2] or not before[0]:
        return False
    old, new = before[3], after[3]
    if not old or not new:
        return False
    if not _compatible({k: v for k, v in old.items() if k != "paths"},
                       {k: v for k, v in new.items() if k != "paths"}):
        return False
    left, right = old.get("paths", []), new.get("paths", [])
    return len(left) == len(right) and all(
        _compatible_path(x, y) for x, y in zip(left, right, strict=True)
    )


def _extended_scenario(before, after):
    """Recognize only additions to an existing scenario for context, never proof."""
    if not before or not after or before[:2] != after[:2] or not before[0]:
        return False
    old, new = before[3], after[3]
    if not old or not new or not old.get("main_path") or not old.get("terminal_steps"):
        return False

    def fixed(obj):
        return {k: v for k, v in obj.items() if k not in ("terminal_steps", "paths")}

    if fixed(old) != fixed(new):
        return False
    old_ends, ends = old["terminal_steps"], new.get("terminal_steps", [])
    left, right = old.get("paths", []), new.get("paths", [])
    if (ends[:len(old_ends)] != old_ends or len(ends) <= len(old_ends)
            or len(ends) != len(set(ends)) or len(right) <= len(left)):
        return False
    if not all(_compatible_path(x, y, allow_extension=True)
               for x, y in zip(left, right[:len(left)], strict=True)):
        return False
    previous = set(old_ends) | set(old["main_path"])
    for path in left:
        transition = path.get("transition", {})
        if not transition.get("from_step") or not transition.get("to_step"):
            return False
        previous.update((transition["from_step"], transition["to_step"]))
    additional = ends[len(old_ends):]
    if previous.intersection(additional):
        return False
    destinations = []
    scenario = {k: old[k] for k in ("label", "applicability") if k in old}
    for path in right[len(left):]:
        transition = path.get("transition", {})
        if (not scenario or scenario not in path.get("scenarios", ())
                or transition.get("kind") != "conditional" or not transition.get("condition")
                or transition.get("from_step") not in previous or not path.get("destination")):
            return False
        destinations.append(transition.get("to_step"))
    return len(destinations) == len(additional) and set(destinations) == set(additional)


def page_registration(graphs, s, actor, pid, graph, choices):
    """Check the registered menu in both archives and in the current authorized selection."""
    package = str(graph.menu.package_key)

    def registered_pages(selected):
        # Reuse only authorized pages of an identical selection in this read
        # transaction. Slot ambiguity is still checked for each reference.
        key = graphs.links._read_key(s, actor, pid, selected)
        memo = s.info.setdefault("vks_review_pages", {}) if key is not None else {}
        if (key, package) not in memo:
            # Distinct selections often point at the same registered package.
            # Always resolve visibility anew before reusing its read-only targets.
            targets = (s.info.setdefault("vks_review_page_targets", {}).setdefault((actor, pid), {})
                       if key is not None else None)
            memo[key, package] = tuple(graphs.previews._html_pages(
                s, actor, pid, selected, package_key=package, shared_targets=targets,
            ))
        return memo[key, package]

    @cache
    def pages(release_id):
        selected = choices
        digest = None
        if release_id:
            analysis, release = graphs.reading.baseline(s, actor, pid, release_id=release_id, graph=True)
            digest = release.manifest_sha256
            # A registered prototype is identified by its package root. Avoid
            # materializing every document in each historical source version.
            if getattr(release, "graph_read", False) and (
                s.info.get("vks_read_only") or "vks_review_selection_facts" in s.info
            ):
                service = graphs.links.service
                roots = release.selections_for(release.state_tree, package_root_ids(service, s, pid))
                prefetch_menu_roots(service, s, pid, [roots])
                if selected_roots(service, s, pid, roots, prototype_only=True):
                    return digest, registered_pages(roots)
            selected, _ = graphs.reading.selections(s, analysis, release)
        return digest, registered_pages(selected)

    @cache
    def page(release, ref):
        return _unique_slot(pages(release)[1], ref)

    def registered(ref):
        rid = str(ref.release_id)
        if pages(rid)[0] != ref.manifest_sha256:
            return False
        location = page(rid, ref.page_ref)
        # Verify all three registrations before comparing business scope,
        # including the case in which the page handle itself did not change.
        live = [p for p in pages(None)[1] if slot(p) == location]
        return bool(location and location == page(str(graph.release_id), graph.menu.page_ref)
                    and len(live) == 1 and page(None, live[0].page["page_ref"]) == location)

    return registered


def _relocated(sup, s, actor, pid, graph, record, choices, direct, refs, scopes, *,
               source_context=None, source_problems=None):
    """Require a single authorized witness for the page, header and all child sections."""
    graphs = sup.graphs
    current = sup._workspace_scopes(s, pid, graph, record)
    blocks = question_blocks(graphs, s, actor, pid, choices)
    registered = page_registration(graphs, s, actor, pid, graph, choices)

    def match(ref, doc, anchor):
        rid = str(ref.release_id)
        identity = graph.graph_key, ref.release_id, ref.page_ref, ref.gap_key
        active = blocks(doc.id).get(identity)
        if not active or anchor.id not in active[0]:
            return None, None
        source = sup._visible_sources(s, actor, pid, [ref]).get(_key(ref))
        if not source:
            return None, None
        _, prior, previous = source
        if not graph_evidence(prior):
            return None, None
        original = blocks(prior.id).get(identity)
        if not original or previous.id not in original[0]:
            return None, None
        if not same_question_block(s, prior, doc, previous, anchor, blocks(prior.id), blocks(doc.id)):
            return None, "补充资料原题块与当前章节未能完整对应，请核对原题及其子章节。"
        old = scopes(graph.graph_key, rid).get(ref.gap_key)
        now = current.get(ref.gap_key)
        if not old or not now or not old[0] or old[:2] != now[:2] or old[2] != ref.page_ref:
            return None, None
        if not registered(ref):
            return None, "原页面、图谱来源版与当前页面无法唯一对应，请核对原型包、路由和框架路径。"
        if _same_target(old, now):
            return (), None
        if source_context is not None and _extended_scenario(old, now):
            # Include the entire block, even a directly bound header with
            # no excerpt. Every alias of every member is context only.
            return {(doc.id, sid) for sid in active[0]}, None
        if not old[3] or not now[3]:
            return None, None
        if old[3].get("terminal_steps") != now[3].get("terminal_steps"):
            return None, "补充资料关联的业务终点已变化，请按当前流程重新核对适用范围。"
        if old[3].get("paths") != now[3].get("paths"):
            return None, "补充资料关联的条件路径或分支动作已变化，请按当前路径核对适用范围。"
        return None, "补充资料关联的目标动作或适用范围已变化，请核对原题和当前操作。"

    for key, doc, anchor in direct:
        candidates = [ref for ref in refs if ref.graph_key == graph.graph_key and ref.gap_key == key
                      and str(ref.document_id) == doc.entity_id]
        try:
            matches = [match(ref, doc, anchor) for ref in candidates]
        except DomainError as error:
            if error.status not in (403, 404, 412, 422) and error.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
                raise
            matches = []
        valid = [pairs for pairs, _ in matches if pairs is not None]
        if len(valid) == 1 and valid[0]:
            source_context.setdefault(key, set()).update(valid[0])
        elif not valid and len(matches) == 1 and matches[0][1] and source_problems is not None:
            source_problems[key] = matches[0][1]
        yield key, doc, anchor, len(valid) == 1


def linked_materials(graphs, s, actor, pid, graph, targets, choices, config, record, current, *,
                     source_context=None, source_problems=None, lookup=None):
    """A direct link to a question heading cannot silently replace its children.

    A local audit may pass config=None. Callers building a model input supply
    its send policy. A caller must collect and enforce source_context to see
    historical materials for an expanded business scope.
    """
    sup = GraphSupplements(graphs)
    sources_index = (lookup or sup.review_lookup(s, actor, pid))()
    stored, _, scopes = sources_index
    refs = sup.review_links(s, actor, pid, graph, targets, choices, record, lookup=sources_index, for_review=True)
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
                sup, s, actor, pid, graph, record, choices, direct.values(), stored, scopes,
                source_context=source_context, source_problems=source_problems):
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
            # A read-only local audit uses no model configuration. All reads still
            # require visibility of the authorized revision and complete subtree.
            if config is not None and not all(
                sup._may_send(s, pid, row, config["allow_source"]) for row in (doc, section)
            ):
                blocked.add(key)
                break
            citation = GraphEvidenceInput(
                key="supp_" + UUID(section.id).hex, document_revision_id=doc.id, section_revision_id=section.id,
                content_sha256=section.content_sha256, claim="关联补充资料",
            )
            result[key].append((citation, excerpt))
    # Never return a partial subtree when any of the bindings failed.
    for key in blocked | unresolved:
        result.pop(key, None)
        if source_context is not None:
            source_context.pop(key, None)
    return result, blocked, unresolved
