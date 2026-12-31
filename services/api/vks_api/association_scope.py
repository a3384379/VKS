"""Resolve qualified Markdown passages before exposing any selection numbers."""

import re
from dataclasses import dataclass

from markdown_it import MarkdownIt

from .association_lineage import evidence_body, passage


def table_parts(block):
    lines = block.splitlines()
    if (len(lines) >= 3 and lines[0].startswith("|") and re.fullmatch(r"\|(?:\s*:?-+:?\s*\|)+", lines[1])
            and all(line.startswith("|") and line.endswith("|") for line in lines)):
        return "\n".join(lines[:2]), lines[2:]
    return None


_COUNT = re.compile(r"(?<![第0-9一二两三四五六七八九十百])([0-9]{1,4}|[一二两三四五六七八九十])\s*(?:项|条|段|种|个|点|类|步)")
_ENUMERATION = re.compile(r"以下|下列|如下|下面|接下来|均为|均属|\b(?:following|below)\b", re.IGNORECASE)
_QUALIFIER = re.compile(
    r"^(?:仅适用|只适用|[仅只]限|错误(?:示例|说法|表述)|反例|禁止操作|不适用|前提条件|适用范围|例外情况|注意[，,])"
)
_NEW_RULE = re.compile(r"^(?:允许|另[一有]|其他场景|新场景|正常情况下|其余情况|转入|场景[\d一二三四五六七八九十])")
_BACK_REFERENCE = (
    r"(?!(?:以上|上述)仅(?:描述|说明|介绍))"
    r"(?:上述|前述|以上|上文|[上前]一?句|(?:本|该|此)(?:条|项|规则|规定|要求|限制|结论))"
)
_TRAILING_MARKER = re.compile(r"[ \t]+\[[1-9]\d*\]$")
_NOTE = re.compile(
    r"^(?:注[释意]?\d*[:：](?=\s*\S)|备注[:：]|例外[:：]|但|除非|否则|"
    rf"[^，,。；]+除外[。；]?$|{_BACK_REFERENCE})"
)


def _scope_length(intro):
    """Zero means no introduction, None an uncounted enumeration."""
    text = _TRAILING_MARKER.sub("", intro).strip("*_ \t")
    enumerates = _ENUMERATION.search(text)
    if not enumerates and not text.endswith(("：", ":")) and not _QUALIFIER.search(text):
        return 0
    if counted := _COUNT.search(text):
        value = counted[1].replace("两", "二")
        return max(1, int(value)) if value.isdecimal() else "〇一二三四五六七八九十".index(value)
    return None if enumerates or _QUALIFIER.search(text) else 1


@dataclass
class _Unit:
    kind: str
    body: str
    count: int = 1


def _units(text):
    """Keep lists whole and couple an attached note to the entire preceding unit."""
    lines = evidence_body(text).splitlines()
    tokens = MarkdownIt("commonmark").parse(text)
    units = []
    for i, token in enumerate(tokens):
        if token.level or not token.map:
            continue
        start, end = token.map
        if token.type == "heading_open":
            units.append(_Unit("heading", tokens[i + 1].content, int(token.tag[1:])))
            continue
        if token.type in {"fence", "code_block"}:
            # A code example consumes an immediately preceding introduction.
            # It is not prose and cannot be selected as a source passage.
            units.append(_Unit("code", ""))
            continue
        if token.type not in {"paragraph_open", "bullet_list_open", "ordered_list_open", "blockquote_open"}:
            if token.type != "inline":
                units.append(_Unit("boundary", ""))
            continue
        block = "\n".join(lines[start:end]).strip()
        block = re.sub(r'<a\s+id="[^"]*"></a>', '', block).strip()
        if not re.search(r"\w", re.sub(r"!?\[[^\]\n]*\]\([^()\n]*\)", "", block)):
            units.append(_Unit("boundary", ""))
            continue
        # The renderer adds a citation at the end of a note. Classify
        # the original note while retaining its marker for attribution.
        label = _TRAILING_MARKER.sub("", block).lstrip("> *_").rstrip("*_ ")
        if units and units[-1].kind not in {"heading", "boundary", "code"} and _NOTE.search(label):
            units[-1].body += "\n\n" + block
            units[-1].kind = "annotated"
            continue
        if token.type in {"bullet_list_open", "ordered_list_open"}:
            count = 0
            for j in range(i + 1, len(tokens)):
                child = tokens[j]
                if not child.level:
                    break
                count += child.level == 1 and child.type == "list_item_open"
            units.append(_Unit("list", block, count))
        elif table := table_parts(block):
            units.append(_Unit("table", block, len(table[1])))
        else:
            units.append(_Unit("paragraph" if token.type == "paragraph_open" else "quote", block))
    return units


def source_blocks(row):
    original = passage(row["name"], row["content"])
    # A leading subheading in a partial extract can itself carry a prohibition.
    start = re.match(r"^ {0,3}#{1,6}\s+([^\n]+)", row["content"])
    if start and start[1].strip(" #") != row["name"].strip():
        original = row["content"]
    blocks, parents, groups = [], [], []
    headings, scopes = [], []

    def append(block, parent):
        blocks.append(block)
        parents.append(parent)
        return len(blocks)

    def close():
        parent, _, complete = scopes.pop()
        if complete and len(blocks) > parent:
            groups.append((parent, len(blocks)))

    for unit in _units(original):
        # A divider or an ignored block cannot silently end an unfinished
        # restriction. It supplies no evidence and consumes no numbered item.
        if unit.kind == "boundary" and scopes:
            continue
        if unit.kind == "code":
            # Explicit enumerations still require all their evidence. Do not
            # let a code example silently complete a multi-item restriction.
            if (scopes and scopes[-1][0] == len(blocks)
                    and not _COUNT.search(blocks[-1]) and not _ENUMERATION.search(blocks[-1])):
                close()
                while scopes and scopes[-1][1] == 0:
                    close()
            continue
        if unit.kind in {"heading", "boundary"} or unit.body == row["name"]:
            while scopes:
                close()
            if unit.kind == "heading":
                while headings and headings[-1][0] >= unit.count:
                    headings.pop()
                # Materialize only when there is real body evidence beneath it.
                headings.append([unit.count, unit.body, 0])
            continue
        parent = 0
        for heading in headings:
            if not heading[2]:
                heading[2] = append(f"**{heading[1]}**", parent)
            parent = heading[2]
        if (_NEW_RULE.search(unit.body.lstrip("*_")) or _QUALIFIER.search(unit.body.lstrip("*_"))):
            while scopes and scopes[-1][1] is None and len(blocks) > scopes[-1][0]:
                close()
        length = _scope_length(unit.body) if unit.kind == "paragraph" else 0
        if scopes:
            parent, left, complete = scopes[-1]
            if left is None:
                # A list or table is one structural boundary, regardless of
                # nested items. Plain parallel paragraphs share the qualifier.
                parallel = unit.kind == "paragraph" and length == 0
                scopes[-1] = (parent, None if parallel else 0, complete or parallel)
            else:
                scopes[-1] = (parent, max(0, left - unit.count), complete)
        table = table_parts(unit.body)
        if table and not any(re.search(r"\|\s*`?\d{5,8}`?\s*\|", line) for line in table[1]):
            header, rows = table
            for line in rows:
                append(header + "\n" + line, parent)
        else:
            append(unit.body, parent)
        if length != 0:
            scopes.append((len(blocks), length, length is not None and length > 1))
        while scopes and scopes[-1][1] == 0:
            close()
    while scopes:
        close()
    return tuple(blocks), tuple(parents), tuple(groups)
