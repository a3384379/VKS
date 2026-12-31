"""Bind renewal text to whole authorized passages, without trusting model numbering."""

import re
from dataclasses import dataclass

from markdown_it import MarkdownIt

from .association_lineage import evidence_body, passage
from .association_text import prose_numbers, visible_evidence
from .service import DomainError


def conflict():
    raise DomainError(
        "VKS_INVALID_EVIDENCE", "正文与引用原文不一致，已保留原关联",
        422, details={"reason_code": "source_conflict"},
    )


def table_parts(block):
    lines = block.splitlines()
    if (len(lines) >= 3 and lines[0].startswith("|") and re.fullmatch(r"\|(?:\s*:?-+:?\s*\|)+", lines[1])
            and all(line.startswith("|") and line.endswith("|") for line in lines)):
        return "\n".join(lines[:2]), lines[2:]
    return None


def _scope_length(intro):
    """Count explicitly scoped siblings, keeping open-ended scopes to a block boundary."""
    counted = re.search(r"(?<![第0-9一二两三四五六七八九十百])([0-9]{1,4}|[一二两三四五六七八九十])\s*(?:项|条|段|种|个|点|类|步)", intro)
    if counted:
        value = counted[1].replace("两", "二")
        return max(1, int(value)) if value.isdecimal() else "〇一二三四五六七八九十".index(value)
    if re.search(r"以下|下列|如下|下面|后续|接下来|均为|均属|全部|\b(?:following|below)\b", intro, re.IGNORECASE):
        return None
    return 1


@dataclass(frozen=True)
class SourceSlot:
    revision_id: str
    name: str
    blocks: tuple[str, ...]
    # One-based source positions. 0 means a standalone Markdown block.
    parents: tuple[int, ...]

    @classmethod
    def read(cls, row):
        # Parse the whole chapter first. Splitting on blank lines inside a
        # fence/list/table could turn an example or exception into a rule.
        original = passage(row["name"], row["content"])
        text = evidence_body(original)
        lines = text.splitlines()
        original_lines = original.splitlines()
        blocks, parents = [], []
        scopes = []
        previous_end = 0
        for token in MarkdownIt("commonmark").parse(text):
            if token.level or not token.map or token.type not in {
                "paragraph_open", "bullet_list_open", "ordered_list_open", "blockquote_open",
            }:
                continue
            start, end = token.map
            block = "\n".join(lines[start:end]).strip()
            block = re.sub(r'<a\s+id="[^"]*"></a>', '', block).strip()
            # Link-only indexes can locate evidence but cannot substantiate claims.
            plain = re.sub(r"!?\[[^\]\n]*\]\([^()\n]*\)", "", block)
            if not re.search(r"\w", plain) or block == row["name"]:
                continue
            # Keep passage numbering stable. A colon introducing a following
            # list/paragraph applies to that whole block, including every row
            # of a split table. Do not jump over headings or code fences.
            if any(line.strip() for line in original_lines[previous_end:start]):
                scopes.clear()
            parent = 0
            if scopes:
                parent, left = scopes.pop()
                if left is None or left > 1:
                    scopes.append((parent, None if left is None else left - 1))
            table = table_parts(block)
            if table and not any(re.search(r"\|\s*`?\d{5,8}`?\s*\|", line) for line in table[1]):
                header, rows = table
                blocks.extend(header + "\n" + line for line in rows)
            else:
                blocks.append(block)
            parents.extend([parent] * (len(blocks) - len(parents)))
            introduces = token.type == "paragraph_open" and block.rstrip("*_ \t").endswith(("：", ":"))
            if introduces:
                scopes.append((len(blocks), _scope_length(block)))
            previous_end = end
        return cls(row["revision_id"], row["name"], tuple(blocks), tuple(parents))

    def with_context(self, ids):
        chosen = set(ids)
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


# A quantity by itself (or an index in a reference list) is not an anchor.
# Preserve the *statement* or table row that assigns it its meaning.
_FACT = re.compile(
    r"必须|需要|应当|不得|允许|禁止|仅限|不能|无需|除非|否则|只有|如果|超过|不足|上限|下限|"
    r"条件|例外|前提|前需|后才|公式|计算式|[0-9]+(?:\.\d+)?(?:[a-zA-Z%\u4e00-\u9fff])|"
    r"[\w)][×÷*=+<>≤≥≠/][\w(]"
)


def _facts(text):
    # Strip only Markdown container markers before whitespace removal.
    # "-500" is a signed quantity and "1.5" is not a list item.
    lines = [re.sub(r"^(?:[ \t]*(?:>[ \t]?|(?:[-+*]|[0-9]{1,9}[.)])[ \t]+))+", "", line)
             for line in visible_evidence(text).splitlines()]
    for i, line in enumerate(lines):
        if line.startswith("|") and i + 1 < len(lines) and re.fullmatch(r"[|: \t-]+", lines[i + 1]):
            continue
        line = re.sub(r"\[\d+\]|[\s`$]|\*\*", "", line)
        # Compare whole rows, not individual cells from unrelated actions.
        if line.startswith("|"):
            if _FACT.search(line):
                yield line
            continue
        for clause in re.split(r"[。！？；;]", line):
            if len(clause) >= 3 and _FACT.search(clause):
                yield clause


def protected_passages(baseline, required, index):
    """Recover only old facts still in authorized, required sources, locally."""
    if not baseline or not required:
        return {}
    old = set(_facts(evidence_body(baseline)))
    protected = {}
    if old:
        for rid in required:
            if rid not in index:
                continue
            for pos, block in enumerate(index[rid].blocks, 1):
                if not old.isdisjoint(_facts(block)):
                    protected.setdefault(rid, set()).add(pos)
    return protected


def source_index(rows):
    return {r["revision_id"]: SourceSlot.read(r) for r in rows}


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


def verify_article(text, ordered, index):
    """Used for both rendered output and edits, never relying on the preview flag."""
    seen = set()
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
    for piece in text.strip().split("\n\n"):
        table = table_parts(piece)
        if table and not any(piece == body for body, _, _ in allowed.get(piece.partition("\n")[0], ())):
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
        for candidate, number, pos in exact:
            if (candidate, number) != (body, n):
                continue
            parent = index[ordered[n - 1]].parents[pos - 1]
            if ((n, parent) if parent else None) not in contexts:
                continue
            if (n, pos) in prefixes:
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
        remaining = remaining[len(body):].lstrip()
    expected = {str(i) for i in range(1, len(ordered) + 1)}
    if None not in contexts or seen != expected or set(prose_numbers(evidence_body(text))) != expected:
        conflict()


def section_heading(slot):
    name = re.sub(r"\s*· 原型核对 [\da-f]+$", "", slot.name).strip()
    name = re.sub(r"<!--.*?-->|[\n\r#\[\]<>]", "", name)
    return f"## {name}\n\n"


def render_article(parts, ordered, index, *, baseline="", required=()):
    if not ordered or len(ordered) != len(set(ordered)):
        conflict()
    if set(ordered) - index.keys():
        conflict()
    retained = protected_passages(baseline, required, index)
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
