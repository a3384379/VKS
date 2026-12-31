"""Bind renewal text to whole authorized passages, without trusting model numbering."""

import re
from dataclasses import dataclass

from .association_lineage import evidence_body
from .association_protection import match_rules
from .association_scope import source_blocks, table_parts
from .association_text import prose_numbers, visible_evidence
from .service import DomainError


def conflict():
    raise DomainError(
        "VKS_INVALID_EVIDENCE", "正文与引用原文不一致，已保留原关联",
        422, details={"reason_code": "source_conflict"},
    )


@dataclass(frozen=True)
class SourceSlot:
    revision_id: str
    name: str
    blocks: tuple[str, ...]
    # One-based source positions. 0 means a standalone Markdown block.
    parents: tuple[int, ...]

    groups: tuple[tuple[int, int], ...] = ()
    stable: bool = False
    terms: tuple[tuple[str, str], ...] = ()

    @classmethod
    def read(cls, row, *, stable=False, terms=()):
        return cls(row["revision_id"], row["name"], *source_blocks(row), stable=stable, terms=terms)

    def with_context(self, ids):
        chosen = set(ids)
        for start, end in self.groups:
            if any(i in chosen for i in range(start, end + 1)):
                chosen.update(range(start, end + 1))
        # Resolve nested conditions from the inside out. When only the
        # introduction was requested, do not present it as a standalone rule.
        for i in range(len(self.parents), 0, -1):
            if i in chosen and (parent := self.parents[i - 1]):
                chosen.add(parent)
        return sorted(chosen)

    def legacy_selection(self, claim):
        """Map legacy text to one *whole* passage, never validate a sentence in isolation."""
        hits = []
        for i, block in enumerate(self.blocks, 1):
            if claim == visible_evidence(block):
                hits.append(i)
                continue
            # Older clients omitted a neutral metadata label. Restore it
            # from the source before validation, never strip a qualifier
            # from the confirmed article or from a multi-sentence passage.
            label, sep, value = block.partition("：")
            if (sep and re.fullmatch(r"(?:业务|操作|使用|合成|系统)?(?:规则|说明|提示)", label)
                    and re.fullmatch(r"[^。！？；\n]+[。！？]?", value.strip()) and claim == value.strip()):
                hits.append(i)
        if len(hits) != 1:
            conflict()
        return hits


def protected_passages(baseline, required, index, *, revision_context=None, diagnostic=False):
    """Fail closed when an old normative statement cannot be independently proved."""
    if not baseline or not required:
        return {}
    prior = SourceSlot.read({"revision_id": "", "name": "", "content": baseline})
    gap = {} if diagnostic else None
    protected = match_rules(prior, required, index, revision_context, diagnostic=gap)
    if protected is None:
        details = {"reason": "unverified_rule", "reason_code": "unverified_rule"}
        if gap:
            details["rule_gap"] = gap
        raise DomainError(
            "VKS_EVIDENCE_STALE", "原稿中的条件、例外或计算规则尚未逐项核实，已保留原稿", 422,
            details=details,
        )
    return protected


def source_index(rows, *, stable_source=None, terms=()):
    return {r["revision_id"]: SourceSlot.read(r, stable=r["revision_id"] == stable_source,
                                              terms=terms if r["revision_id"] == stable_source else ())
            for r in rows}


def indexed_chapter(row, index):
    slot = index[row["revision_id"]]
    lines = []
    last = None
    for i, text in enumerate(slot.blocks, 1):
        table = table_parts(text)
        if table and len(table[1]) == 1:
            header, rows = table
            if header != last:
                lines.append(header)
            lines.append(f"@{i} {rows[0]}")
            last = header
        else:
            lines.append(f"@{i} {text}")
            last = None
    return {**row, "paragraph_count": len(slot.blocks), "content": "\n\n".join(lines)}


def selection_ids(part, number, count):
    """Distinguish a missing passage from a conflicting source number."""
    match = re.fullmatch(r"@([\d@,， \t-]+)\s*\[([1-9]\d?)\]", part.strip())
    if not match:
        return None
    if match[2] != str(number):
        conflict()
    ids = []
    for item in re.split(r"[,，]", match[1]):
        bounds = re.fullmatch(r"@?([1-9]\d{0,4})(?:\s*-\s*@?([1-9]\d{0,4}))?", item.strip())
        if not bounds:
            conflict()
        first, last = int(bounds[1]), int(bounds[2] or bounds[1])
        if last < first or (ids and first <= ids[-1]):
            conflict()
        if last > count:
            return []
        ids.extend(range(first, last + 1))
    return ids


def missing_slots(parts, order, required, index):
    absent = []
    for n, rid in enumerate(required, 1):
        part = parts[f"s{n}"].strip()
        if n == len(required) and len(order) > n:
            part = part.partition("\n")[0]
        numbers = set(prose_numbers(part))
        if numbers and numbers != {str(n)}:
            conflict()
        if not numbers or selection_ids(part, n, len(index[rid].blocks)) == []:
            absent.append(n)
    return absent


def render_selection(part, number, slot, retained=()):
    """The model may select passages but cannot rewrite a calculation or condition."""
    ids = selection_ids(part, number, len(slot.blocks))
    if ids is None:
        legacy = re.fullmatch(r"(.+)\[" + str(number) + r"\]", part.strip(), re.DOTALL)
        if not legacy:
            conflict()
        ids = slot.legacy_selection(legacy[1].strip())
    if not ids:
        conflict()
    selected = []
    last = None
    for i in slot.with_context(set(ids).union(retained)):
        block = attach(slot.blocks[i - 1], number)
        table = table_parts(block)
        if table and last == table[0]:
            selected[-1] += "\n" + "\n".join(table[1])
        else:
            selected.append(block)
        last = table[0] if table else None
    return "\n\n".join(selected)


def attach(block, number):
    block = visible_evidence(block)
    if list(prose_numbers(block)):
        conflict()
    # Place the marker in the last cell, never after a Markdown table row.
    if block.endswith("|"):
        return block[:-1].rstrip() + f" [{number}] |"
    return block + f" [{number}]"


def verify_article(text, ordered, index, *, retained=None):
    """Used for both rendered output and edits, never relying on the preview flag."""
    seen = set()
    # A matching row or suffix elsewhere in the article is not proof.
    # Consume only whole blocks reached via the actual parent transitions.
    pending = {(n, pos) for n, rid in enumerate(ordered, 1) if retained and rid in retained
               for pos in index[rid].with_context(retained[rid])}
    last_position = {}
    # Longest whole-block match first, including multi-paragraph lists.
    allowed = {}
    for i, rid in enumerate(ordered, 1):
        for pos, block in enumerate(index[rid].blocks, 1):
            if not list(prose_numbers(block)):
                body = attach(block, i)
                allowed.setdefault(body.split("\n", 1)[0], []).append((body, i, pos))
    # Check selected rows with the exact header. Joining several rows from
    # one section must not allow inserting arbitrary data between them.
    expanded = []
    # Leading indentation is meaningful: a second, indented citation may
    # be code even if another paragraph cites the same source in prose.
    for piece in text.rstrip().lstrip("\n").split("\n\n"):
        table = table_parts(piece)
        if table and not any(body == piece or body.startswith(piece + "\n\n")
                             for body, _, _ in allowed.get(piece.partition("\n")[0], ())):
            expanded.extend(table[0] + "\n" + row for row in table[1])
        else:
            expanded.append(piece)
    remaining = "\n\n".join(expanded)
    polarities = {}
    headers = {section_heading(index[rid]) for rid in ordered}
    section = None
    # Track source positions, not just strings. The same phrase can occur
    # twice under different conditions. Each introduction must be followed
    # immediately by its own dependent block within the very same source.
    prefixes = {(n, parent) for n, rid in enumerate(ordered, 1) for parent in index[rid].parents if parent}
    linked = {(n, pos) for n, rid in enumerate(ordered, 1)
              for start, end in index[rid].groups for pos in range(start, end)}
    contexts = {None}
    while remaining:
        if remaining.startswith("## "):
            header = remaining.partition("\n\n")[0] + "\n\n"
            if header not in headers or None not in contexts:
                conflict()
            section = header
            contexts = {None}
            remaining = remaining[len(header):]
        options = allowed.get(remaining.partition("\n")[0], ())
        exact = [(body, n, pos) for body, n, pos in options if remaining.startswith(body)
                 and (len(body) == len(remaining) or remaining[len(body):].startswith("\n\n"))]
        if not exact:
            conflict()
        body, n, _ = max(exact, key=lambda p: len(p[0]))
        following = set()
        matched = set()
        for candidate, number, pos in exact:
            if (candidate, number) != (body, n):
                continue
            parent = index[ordered[n - 1]].parents[pos - 1]
            expected = (n, parent) if parent else None
            if (n, pos - 1) in linked:
                expected = ("next", n, pos)
            if expected not in contexts:
                continue
            if pending:
                matched.add(pos)
            if (n, pos) in linked:
                following.add(("next", n, pos + 1))
            elif (n, pos) in prefixes:
                following.add((n, pos))
            else:
                following.add(None)
                # A sibling paragraph or table row may share the same
                # introduction. Nested scopes can return to outer siblings.
                while parent:
                    following.add((n, parent))
                    parent = index[ordered[n - 1]].parents[parent - 1]
        if not following:
            conflict()
        if matched:
            # An ambiguous sibling cannot jump back to a standalone rule
            # before the active qualifier, even if the editor repeats it.
            # Uniquely attributable passages can still be rearranged.
            previous = last_position.get(n, 0)
            if len(matched) > 1:
                matched = {pos for pos in matched if pos > previous}
                if not matched:
                    conflict()
            position = min(matched)
            last_position[n] = max(previous, position)
            pending.discard((n, position))
        contexts = following
        if section != section_heading(index[ordered[n - 1]]):
            conflict()
        for clause in re.split(r"[。；\n]", body.replace(f"[{n}]", "")):
            rule = re.fullmatch(r"(.{0,100}?)(无需|不得|禁止|不能|不允许|需要|必须|允许)(.{2,120})", clause.strip())
            if rule:
                key = (rule[1], rule[3])
                negative = rule[2] in {"无需", "不得", "禁止", "不能", "不允许"}
                if polarities.setdefault(key, negative) != negative:
                    conflict()
        seen.add(str(n))
        remaining = remaining[len(body):].lstrip("\n")
    expected = {str(i) for i in range(1, len(ordered) + 1)}
    if pending or None not in contexts or seen != expected or set(prose_numbers(evidence_body(text))) != expected:
        conflict()


def section_heading(slot):
    name = re.sub(r"\s*· 原型核对 [\da-f]+$", "", slot.name).strip()
    name = re.sub(r"<!--.*?-->|[\n\r#\[\]<>]", "", name)
    return f"## {name}\n\n"


def render_article(parts, ordered, index, *, baseline="", required=(), revision_context=None):
    if not ordered or len(ordered) != len(set(ordered)):
        conflict()
    if set(ordered) - index.keys():
        conflict()
    retained = protected_passages(baseline, required, index, revision_context=revision_context)
    rendered = []
    selections = [parts[f"s{n}"].strip() for n in range(1, len(parts) + 1)]
    if len(ordered) > len(parts):
        selections.extend(selections.pop().splitlines())
    if len(selections) != len(ordered):
        conflict()
    for n, (rid, part) in enumerate(zip(ordered, selections, strict=True), 1):
        slot = index[rid]
        if set(prose_numbers(evidence_body(part))) != {str(n)}:
            conflict()
        body = render_selection(part, n, slot, retained.get(rid, ()))
        # A chapter title can be the only indication that a quoted
        # operation is forbidden, deprecated or a counterexample.
        rendered.append(section_heading(slot) + body)
    article = "\n\n".join(rendered)
    verify_article(article, ordered, index)
    return article


def bound_passage(row, summary):
    """Find a unique standalone bound passage in an authorized chapter.

    Never derive the hint from a draft title, lexical overlap or a
    partial text match. The model only receives the current source.
    """
    slot = SourceSlot.read(row)
    if len(slot.blocks) < 2:
        return None
    matches = []
    for i, block in enumerate(slot.blocks, 1):
        if (slot.with_context([i]) != [i] or i in slot.parents or list(prose_numbers(block))):
            continue
        if section_heading(slot) + attach(block, 1) == summary:
            matches.append(i)
    if len(matches) != 1:
        return None
    return {**indexed_chapter(row, {slot.revision_id: slot}), "bound_passage": matches[0]}
