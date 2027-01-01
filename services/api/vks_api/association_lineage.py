"""Find current evidence for a moved chapter. Never certify equivalent inputs here."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from sqlalchemy import select

from .association_roles import CitationRoles, blocked, resolve_roles
from .models import Artifact, Entity, Relation, Revision


def heading(text):
    text = re.sub(r"<!--.*?-->", "", text)
    text = re.sub(r"^\s*(?:\d+(?:\.\d+)*[.、\s]+|[一二三四五六七八九十]+、)", "", text)
    return re.sub(r"（原第\s*[\d.]+\s*节）$", "", text).strip()


def fragments(text):
    # A retrieval signal only. Never replace the text used for validation or inference.
    text = re.sub(r"<!--.*?-->|\]\([^)]*\)", "", text)
    text = re.sub(r"[\W_]+", "", text)
    return {text[i:i + 8] for i in range(len(text) - 7)}


def passage(name, content):
    """Match parse_sections' stored ATX and Setext headings, preserving any preface."""
    atx = re.match(r"^ {0,3}#{1,6}(?:[ \t]+[^\n]*)?(?:\n|$)", content)
    if atx:
        return content[atx.end():].strip()
    title, sep, rest = content.partition("\n")
    if sep and title.strip() == name.strip():
        underline, _, body = rest.partition("\n")
        if re.fullmatch(r" {0,3}(?:=+|-+)[ \t]*", underline):
            return body.strip()
    return content.strip()


def successors(name, content, rows):
    """Match distinctive passages, including 1:N splits and N:1 merges within one document."""
    text = passage(name, content)
    original = fragments(text)
    if len(original) < 24:
        # Short statements lack enough distinct windows. Require the same
        # unnumbered title and byte-identical nonempty body after the heading.
        exact = [r for r in rows if heading(r["name"]) == heading(name) and passage(r["name"], r["content"]) == text]
        return exact if text and len(exact) == 1 else []
    # The old heading may now be an introduction, with the table rows
    # promoted to headings. Only include the intro when descendants match.
    normalized = heading(name)
    titles = [row for row in rows if heading(row["name"]) == normalized]
    matches = []
    counts = Counter()
    for row in rows:
        terms = fragments(passage(row["name"], row["content"]))
        common = terms & original
        if len(common) < 12:
            continue
        if len(common) >= .8 * len(original) or len(common) >= .65 * len(terms):
            matches.append((row, common))
            counts.update(common)
    # Duplicated passages cannot establish which copy to follow.
    distinct = {key for key, count in counts.items() if count == 1}
    chosen = [(row, common) for row, common in matches if len(common & distinct) >= 12]
    if not chosen or len(chosen) > 20:
        return []
    covered = set().union(*(common for _, common in chosen))
    if len(chosen) > 1:
        # A former table cell can become the title of a child. Count this
        # evidence only after the body independently qualified for the split.
        for row, _ in chosen:
            covered.update(fragments(row["content"]) & original)
    if len(titles) == 1 and titles[0] not in [row for row, _ in chosen]:
        parent = titles[0]
        level = re.match(r"^(#{1,6})[ \t]", parent["content"])
        if level:
            descendants = []
            for row in rows[rows.index(parent) + 1:]:
                child = re.match(r"^(#{1,6})[ \t]", row["content"])
                if not child or len(child[1]) <= len(level[1]):
                    break
                descendants.append(row)
            if all(row in descendants for row, _ in chosen):
                intro = passage(parent["name"], parent["content"])
                if intro:
                    # Preserve a unique split introduction (including a short
                    # table header), but never credit its title as old prose.
                    shared = fragments(intro) & original
                    chosen.insert(0, (parent, shared))
                    covered.update(shared)
    # Count windows that cross a split only if the exact original sequence
    # is recovered by joining the current bodies in their document order.
    if len(chosen) > 1:
        joined = "".join(passage(row["name"], row["content"]) for row, _ in chosen)
        covered.update(fragments(joined) & original)
    same_title = any(heading(row["name"]) == normalized for row, _ in chosen)
    if len(chosen) > 20 or len(covered) < (.90 if same_title else .95) * len(original):
        return []
    return [row for row, _ in chosen]


def anchored_group(name, content, rows):
    """A unique title plus exact source anchors can survive a table rewrite.

    Only retrieve candidates. The current text, never the old answer, must
    support the generated claims. Require the complete set of link targets,
    numeric facts and independent passage overlap, not just similar titles.
    """
    title = heading(name)
    matches = [i for i, row in enumerate(rows) if heading(row["name"]) == title]
    if not title or len(matches) != 1:
        return []
    first = matches[0]
    original = passage(name, content)
    windows = fragments(original)
    if len(windows) < 24:
        return []
    parent = rows[first]
    shared = windows & fragments(passage(parent["name"], parent["content"]))

    def facts(body):
        from markdown_it import MarkdownIt

        links, numbers = Counter(), Counter()
        # A count moved from "2 笔" to the cell under "笔数" retains its unit.
        table_unit = {}
        normalized = []
        for line in body.splitlines():
            if line.strip().startswith("|"):
                cells = line.split("|")
                if not table_unit:
                    table_unit = {i: c.strip()[0] for i, c in enumerate(cells)
                                  if re.fullmatch(r"[一-鿿]数", c.strip())}
                for i, unit in table_unit.items():
                    if i < len(cells) and cells[i].strip().isdigit():
                        cells[i] += unit
                line = "|".join(cells)
            else:
                table_unit = {}
            normalized.append(line)
        for token in MarkdownIt("commonmark").parse(evidence_body("\n".join(normalized))):
            for child in token.children or ():
                if child.type == "link_open":
                    links[child.attrGet("href")] += 1
                elif child.type == "text":
                    text = re.sub(r"\[\d+\]", "", child.content)
                    numbers.update(re.findall(r"\d+(?:\.\d+)?\s*(?:[%％]|[\u4e00-\u9fff])?", text.replace(" ", "")))
        return links, numbers

    anchors, values = facts(original)
    if len(anchors) < 2 or len(shared) < 24:
        return []
    # A former row ID can be promoted to its own subheading. Count
    # alphanumeric keys only when the old first cell exactly matches
    # and the independently checked body has the corresponding links.
    keys = set(re.findall(r"(?m)^\|\s*([A-Za-z]+[0-9]+)\s*\|", original))

    def grouped_body(group):
        return "\n\n".join(
            (r["name"] + "\n\n" if r["name"] in keys else "") + passage(r["name"], r["content"])
            for r in group
        )

    group = [parent]
    level = re.match(r"^(#{1,6})\s", parent["content"])
    for child in rows[first + 1:]:
        combined = grouped_body(group)
        links, numbers = facts(combined)
        if links == anchors and values <= numbers:
            break
        marker = re.match(r"^(#{1,6})\s", child["content"])
        if not level or not marker or len(marker[1]) <= len(level[1]) or len(group) >= 20:
            return []
        body = passage(child["name"], child["content"])
        extra_links, extra_values = facts(body)
        if (not fragments(body) & windows or
                not (extra_links & (anchors - links) or extra_values & (values - numbers))):
            return []
        group.append(child)
    combined = grouped_body(group)
    links, numbers = facts(combined)
    if links != anchors or not values <= numbers:
        return []
    if any(anchors <= facts(r["content"])[0] for r in rows if r not in group and "](" in r["content"]):
        return []
    return group


def relocated(name, content, rows):
    """Across documents require one exact, substantial, nonempty passage."""
    text = passage(name, content)
    if len(fragments(text)) < 24:
        return []
    matches = [r for r in rows if passage(r["name"], r["content"]) == text]
    return matches if len(matches) == 1 and heading(name) == heading(matches[0]["name"]) else []


def _continuous_group(service, s, actor, pid, prior, document_id, candidates, existing, selection, history):
    """Complete a lossless split even when short rows have no distinctive fragments."""
    from .association_continuity import continuity, same_title
    from .association_navigation import _links

    title = heading(prior.name)
    matches = [r for r in candidates if heading(r["name"]) == title]
    if not title or len(matches) != 1:
        return []
    parent = matches[0]
    if existing and passage(parent["name"], parent["content"]) == passage(prior.name, prior.content):
        return []
    document = s.get(Revision, document_id)
    if not document or document.project_id != pid or not service._visible_revision(s, actor, pid, document):
        return []
    ids = document.metadata_json.get("section_revision_ids")
    rows = {r["revision_id"]: r for r in candidates if r["document_revision_id"] == document_id}
    # The authorized projection may omit a sibling or descendant, hiding
    # an exception or another possible root. Never bridge such a gap.
    if (not isinstance(ids, list) or len(ids) != len(rows) or not all(isinstance(rid, str) for rid in ids)
            or set(ids) != rows.keys()):
        return []
    root = re.match(r"^ {0,3}(#{1,6})[ \t]", parent["content"])
    if not root:
        return []
    group = [parent]
    for rid in ids[ids.index(parent["revision_id"]) + 1:]:
        child = rows[rid]
        level = re.match(r"^ {0,3}(#{1,6})[ \t]", child["content"])
        if not level:
            return []
        if len(level[1]) <= len(root[1]):
            break
        if len(group) >= 20:
            return []
        group.append(child)
    # Never displace an independent match, or turn a pure navigation
    # link into a license to use a chapter outside the verified subtree.
    if any(r not in group for r in existing) or group == existing:
        return []
    numbered_titles = ()
    if not same_title(prior.name, parent["name"]) and re.match(r"^[0-9]+(?:\.[0-9]+)+[ \t]", prior.name):
        # A decimal prefix is ambiguous. Only the original document's
        # ordered sibling headings can establish an outline number.
        from .association_recovery import _document

        pair = _document(s, pid, document, prior, selection, history)
        if not pair or not any(r.id == prior.id for r in pair[0]):
            return []
        path = prior.metadata_json["heading_path"][:-1]
        if path and sum(r.metadata_json["heading_path"] == path for r in pair[0]) != 1:
            return []
        siblings = [r for r in pair[0] if r.metadata_json["heading_path"][:-1] == path]
        if not all(service._visible_revision(s, actor, pid, r) for r in siblings):
            return []
        numbered_titles = tuple(r.name for r in siblings)
    original = {"name": prior.name, "content": prior.content}
    if not continuity(original, group, numbered_titles=numbered_titles):
        from .association_continuity import boundary_note
        from .association_recovery import _neutral_note

        # Recall a unique, unbroken chapter even when it is too short for
        # shingles. Recovery still requires a separate full scope review.
        note = boundary_note(original, parent, numbered_titles=numbered_titles) if len(group) == 1 else None
        if not note or not _neutral_note(note):
            return []
    if any("]" in r["content"] and _links(passage(r["name"], r["content"])) for r in group):
        return []
    return group


def current_context(service, s, actor, pid, direct, selection, authorized, *, analysis=None, diagrams=None):
    """Prefer the original document. Never infer equivalence from a move."""
    from .reading import permits_project_model, revision_policy

    by_document = defaultdict(list)
    for row in authorized.values():
        by_document[row["document_revision_id"]].append(row)
    documents = {}
    history = {}
    result = []
    for position, rid in enumerate(direct, 1):
        prior = s.get(Revision, rid)
        if not prior or prior.project_id != pid or not service._visible_revision(s, actor, pid, prior):
            if analysis:
                blocked("source_unavailable")
            continue
        key = prior.metadata_json.get("document_key")
        if not key:
            continue
        if selection.get(prior.entity_id) and selection[prior.entity_id] not in authorized:
            if analysis:
                blocked("source_unavailable")
            continue
        row = authorized.get(selection.get(prior.entity_id))
        current = s.get(Revision, row["revision_id"]) if row else None
        if current and (current.project_id != pid or current.entity_id != prior.entity_id
                        or current.metadata_json.get("document_key") != key):
            continue
        found = [row] if current and current.name == prior.name else []
        if not found or current.content != prior.content:
            # Never derive search signals from a hidden, confidential or source-restricted old text.
            art = s.get(Artifact, prior.artifact_id)
            policy = revision_policy(s, prior)
            if permits_project_model(s, pid, art, allow_source=False) and not (
                policy.get("requires_source_read") or policy.get("requires_trace_read")
            ):
                if key not in documents:
                    eid = s.scalar(select(Entity.id).where(
                        Entity.project_id == pid, Entity.type == "document", Entity.stable_key == key,
                    ))
                    documents[key] = selection.get(eid) if eid else None
                if not documents[key]:
                    if analysis:
                        blocked("source_unselected")
                    continue
                candidates = by_document.get(documents[key], [])
                if not candidates:
                    if analysis:
                        blocked("source_unavailable")
                    continue
                mapped = successors(prior.name, prior.content, candidates)
                if not mapped:
                    mapped = anchored_group(prior.name, prior.content, candidates)
                if analysis and analysis.state == "draft" and analysis.project_id == pid:
                    mapped = _continuous_group(
                        service, s, actor, pid, prior, documents[key], candidates, [*found, *mapped], selection, history,
                    ) or mapped
                if not mapped and not found:
                    mapped = relocated(prior.name, prior.content, authorized.values())
                if mapped and (not found or row in mapped or len(fragments(row["content"])) < 24):
                    found = mapped
        if analysis and not found:
            blocked("source_changed")
        if analysis:
            from .association_navigation import resolve_index, unchanged_sequence

            resolved = {}
            for item in found:
                # An opaque, unchanged diagram may retain its original ordinal
                # only on the copy-only path. Never expand it from a link.
                if (diagrams is not None and item is row and len(found) == 1
                        and unchanged_sequence(prior, current, item)):
                    diagrams.append(current.id)
                    resolved[current.id] = item
                    continue
                for target in resolve_index(service, s, actor, analysis, item, authorized):
                    resolved[target["revision_id"]] = target
            found = list(resolved.values())
        for candidate in found:
            result.append({
                "position": position, "revision_id": candidate["revision_id"],
                "document_name": candidate["document_name"], "name": candidate["name"],
                "changed": candidate is not row or current.name != prior.name or current.content != prior.content,
            })
    return result


def stable_body(service, s, actor, pid, point, context):
    """Certify a single original chapter locally. Never trust a preview flag.

    Only the heading level and a trailing empty HTML anchor may differ.
    Do not strip arbitrary markup, comments, code or navigation surrounding
    the rule. The proof supplements authorization, never substitutes for it.
    """
    from .reading import permits_project_model, revision_policy

    if not point or point.project_id != pid or not context or len(context) != 1:
        return None
    direct = point.metadata_json.get("citation_revision_ids") or []
    if len(direct) != 1 or context[0]["position"] != 1:
        return None
    old = s.get(Revision, direct[0])
    new = s.get(Revision, context[0]["revision_id"])
    if not old or not new or not old.name or old.name != new.name:
        return None
    # Lineage has already required a unique successor. After a heading
    # move, accept a different entity only with the very same explicit
    # section identity in both original headings.
    if old.entity_id != new.entity_id:
        if not re.fullmatch(r"[^\x60<>\r\n]+<!--\s*heading-id:\s*[^\s<>\x60]+\s*-->", old.name):
            return None
        if not all(re.match(r"^#{1,6} " + re.escape(row.name) + r"\n", row.content) for row in (old, new)):
            return None
    if (not old.metadata_json.get("document_key")
            or old.metadata_json["document_key"] != new.metadata_json.get("document_key")):
        return None
    for row in (old, new):
        if row.project_id != pid or not service._visible_revision(s, actor, pid, row):
            return None
        policy = revision_policy(s, row)
        art = s.get(Artifact, row.artifact_id)
        if (not art or art.project_id != pid or policy.get("requires_source_read")
                or policy.get("requires_trace_read") or not permits_project_model(s, pid, art, allow_source=False)):
            return None

    def body(row):
        content = re.sub(r"^#{1,6} " + re.escape(row.name) + r"\n", "", row.content, count=1)
        return re.sub(r'\n\n<a id="[a-zA-Z0-9_-]+"></a>\s*\Z', "", content).rstrip()

    before = body(old)
    return new.id if before and before == body(new) else None


@dataclass(frozen=True)
class Lineage:
    roles: CitationRoles
    context: list[dict]
    stable_source: str | None = None
    terms: tuple[tuple[str, str], ...] = ()
    diagrams: tuple[str, ...] = ()

    @property
    def required(self):
        return tuple(dict.fromkeys(item["revision_id"] for item in self.context))

    @property
    def changed(self):
        return any(item["changed"] for item in self.context)


def resolve_lineage(service, s, actor, analysis, current, selection, authorized, *, allow_source=False, pinned=False):
    """One ordered plan for preparation and write-time validation. Preserve N:M positions."""
    pid = analysis.project_id
    binding = s.get(Relation, current["id"])
    if (not binding or binding.analysis_set_id != analysis.id or binding.row_version != current["binding_version"]
            or binding.to_revision_id != current["point_revision_id"]):
        blocked("source_invalid")
    point = s.get(Revision, binding.to_revision_id)
    action = s.get(Revision, binding.from_revision_id)
    roles = resolve_roles(
        service, s, actor, pid, binding, point, action, selection, projected=current["sections"],
        authorized=authorized, allow_source=allow_source,
    )
    anchor = action.metadata_json["interactive_anchor"]
    if current["target"] != anchor["target"] or current["package_id"] != anchor["package_id"]:
        blocked("source_invalid")
    diagrams = [] if pinned or binding.validity_status == "stale" else None
    context = current_context(service, s, actor, pid, roles.direct, selection, authorized,
                              analysis=analysis, diagrams=diagrams)
    if list(dict.fromkeys(r["position"] for r in context)) != list(range(1, len(roles.direct) + 1)):
        blocked("unresolved_baseline")
    from .association_terms import terminology

    stable = stable_body(service, s, actor, pid, point, context)
    return Lineage(roles, context, stable, terminology(s, pid, point, stable, authorized),
                   tuple(diagrams or ()))


def retained_codes(before, after, required, chapters, *, index=None, revision_context=None, ordered=None):
    """Check locally. Withheld prose and codes must never enter a model prompt."""
    from .association_grounding import SourceSlot, protected_passages, source_index, verify_article
    from .association_text import (
        _row_codes,
        contains_formula,
        formula_anchors,
        formula_key,
        prose_numbers,
        visible_evidence,
    )
    from .service import DomainError

    # The chosen order can also include supplementary chapters. They must
    # validate, but may never provide a replacement for the required prefix.
    legacy = ordered is None and not revision_context
    ordered = tuple(required if ordered is None else ordered)
    if ordered[:len(required)] != tuple(required) or len(ordered) != len(set(ordered)):
        return False
    if index is None:
        index = source_index(r for r in chapters if r["revision_id"] in ordered)
    if not any(rid in index for rid in required):
        # Legacy code-only probes may have no active table in this set.
        return legacy and not any(prose_numbers(before)) and not any(prose_numbers(after))
    if set(ordered) - index.keys():
        return False
    try:
        protected = protected_passages(before, required, index, revision_context=revision_context)
        if protected:
            if any(prose_numbers(after)):
                verify_article(after, ordered, index, retained=protected)
            else:
                # Legacy unnumbered comparisons are local to one complete
                # source. They cannot stand in for a missing body citation.
                if not legacy or len(ordered) != 1 or any(prose_numbers(before)):
                    return False
                source = index[ordered[0]]
                candidate = SourceSlot.read({"revision_id": source.revision_id, "name": source.name, "content": after},
                                            stable=source.stable, terms=source.terms)
                if candidate != source:
                    return False
    except DomainError:
        return False

    codes = {k for k in formula_anchors(before) if k.isascii() and k.isdigit()}
    if not codes:
        return True
    # Keep the whole row together. A surviving identifier cannot prove that
    # the operands, operator, unit or exception still match its source.
    def rows(text):
        result = defaultdict(Counter)
        for line in split_code_column(visible_evidence(text)).splitlines():
            for code in _row_codes(line) & codes:
                result[code][tuple(formula_key(c) for c in line.strip().strip("|").split("|") if formula_key(c))] += 1
        return result

    active = [r["content"] for r in chapters if r["revision_id"] in required]
    current, generated = rows("\n".join(active)), rows(after)
    for code, facts in current.items():
        if generated.get(code) != facts:
            return False
    result = formula_key(after)
    missing = [code for code in codes if not contains_formula(result, code)]
    for row in chapters:
        if row["revision_id"] in required and missing:
            source = formula_key(row["content"])
            if any(contains_formula(source, code) for code in missing):
                return False
    return True


def split_code_column(text):
    """Separate a combined category + code column without changing any data cells."""
    def split(match):
        lines = match[0].splitlines(keepends=True)
        if len(lines) < 3 or not re.fullmatch(r"\|\s*(?:类别|类型|分类)(?:及|和|与|/)?(?:公式)?编码\s*\|.*", lines[0].rstrip()):
            return match[0]
        delimiter = re.match(r"\|(\s*:?-{3,}:?\s*)\|", lines[1])
        cells = [re.match(r"\|\s*(\w{1,32})\s+(`\d{5,8}`)\s*\|", line) for line in lines[2:]]
        if not delimiter or not all(cells):
            return match[0]
        return (
            "| 类别 | 编码 |" + lines[0].split("|", 2)[2]
            + "|" + delimiter[1] + lines[1]
            + "".join(f"| {cell[1]} | {cell[2]} |" + line[cell.end():] for cell, line in zip(cells, lines[2:]))
        )

    return re.sub(r"(?m)(?:^\|[^\n]+(?:\n|$))+", split, text)


def evidence_body(text):
    """Remove reference sections and orphan numbers without changing Markdown context."""
    from markdown_it import MarkdownIt

    lines = text.splitlines(keepends=True)
    hidden = None
    env = {}
    tokens = MarkdownIt("commonmark").parse(text, env)
    references = {
        "依据", "参考资料", "引用清单", "参考来源", "引用来源", "参考文献", "来源清单", "来源", "引用依据",
    }
    for index, token in enumerate(tokens):
        if token.type == "heading_open":
            level = int(token.tag[1:])
            if not token.level and hidden and level <= hidden:
                hidden = None
            if not hidden and heading(tokens[index + 1].content.strip("* _：:")).strip("* _：:") in references:
                hidden = level
        elif (not hidden and token.type == "inline" and tokens[index - 1].type == "paragraph_open"
              and token.content.strip("* _：:") in references):
            # A standalone reference label also opens a bibliography, even
            # when its author used bold rather than an ATX heading.
            hidden = 6
        if not token.map:
            continue
        start, end = token.map
        if hidden or token.type == "heading_open":
            lines[start:end] = ["\n"] * (end - start)
        elif token.type == "inline":
            for n in range(start, end):
                # Number-only rows and labels do not substantiate a claim.
                rest = re.sub(r"\[\d+\]", "", lines[n])
                if re.search(r"\[\d+\]", lines[n]) and re.sub(r"[\W_]+", "", rest) in {"", "依据", "引用", "来源", "参考", "仅列编号"}:
                    lines[n] = "\n"
    # Removing a reference definition must not turn a Markdown link in
    # the retained prose into an apparent numbered business citation.
    if env.get("references"):
        original = text.splitlines(keepends=True)
        for definition in env["references"].values():
            start, end = definition["map"]
            lines[start:end] = original[start:end]
    return "".join(lines)
