"""Find current evidence for a moved chapter. Never certify equivalent inputs here."""

import re
from collections import Counter, defaultdict

from sqlalchemy import select

from .models import Artifact, Entity, Revision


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


def current_context(service, s, actor, pid, direct, selection, authorized):
    """Prefer the original document. Never infer equivalence from a move."""
    from .reading import permits_project_model, revision_policy

    by_document = defaultdict(list)
    for row in authorized.values():
        by_document[row["document_revision_id"]].append(row)
    documents = {}
    result = []
    for position, rid in enumerate(direct, 1):
        prior = s.get(Revision, rid)
        if not prior or prior.project_id != pid or not service._visible_revision(s, actor, pid, prior):
            continue
        key = prior.metadata_json.get("document_key")
        if not key:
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
                candidates = by_document.get(documents[key], [])
                mapped = successors(prior.name, prior.content, candidates)
                if not mapped:
                    mapped = anchored_group(prior.name, prior.content, candidates)
                if not mapped and not found:
                    mapped = relocated(prior.name, prior.content, authorized.values())
                if mapped and (not found or row in mapped or len(fragments(row["content"])) < 24):
                    found = mapped
        for candidate in found:
            result.append({
                "position": position, "revision_id": candidate["revision_id"],
                "document_name": candidate["document_name"], "name": candidate["name"],
                "changed": candidate is not row or current.name != prior.name or current.content != prior.content,
            })
    return result


def retained_codes(before, after, required, chapters, *, index=None):
    """Check locally. Withheld prose and codes must never enter a model prompt."""
    from .association_grounding import attach, protected_passages, source_index, table_parts
    from .association_text import _row_codes, contains_formula, formula_anchors, formula_key, visible_evidence

    # Compare complete passages after rendering. A number in a heading,
    # another source, or a list of references cannot compensate for a
    # missing rule. Table rows can share their original header.
    if index is None:
        index = source_index(r for r in chapters if r["revision_id"] in required)
    protected = protected_passages(before, required, index)
    if protected:
        body = evidence_body(after)
        numbered = bool(re.search(r"\[\d+\]", body))
        for number, rid in enumerate(required, 1):
            for pos in protected.get(rid, ()):
                block = index[rid].blocks[pos - 1]
                target = attach(block, number) if numbered else visible_evidence(block)
                if target in body:
                    continue
                # A merged table has a shared header. Require its exact
                # attributed row, not an identical value in another source.
                table = table_parts(target)
                if not (table and len(table[1]) == 1 and table[0] in body and table[1][0] in body):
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
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and token.level == 0:
            level = int(token.tag[1:])
            if hidden and level <= hidden:
                hidden = None
            if not hidden and heading(tokens[index + 1].content.strip("* _：:")).strip("* _：:") in {
                "依据", "参考资料", "引用清单", "参考来源", "引用来源", "参考文献", "来源清单",
            }:
                hidden = level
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
