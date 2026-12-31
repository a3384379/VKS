"""Whole-chapter layout continuity, independent of claim and permission checks."""

import re
from dataclasses import dataclass

from markdown_it import MarkdownIt
from mdit_py_plugins.dollarmath import dollarmath_plugin

_BLOCKS = MarkdownIt("commonmark").disable(["inline", "text_join"])
_MARKDOWN = MarkdownIt("commonmark").enable("table").use(dollarmath_plugin)
_ANCHOR = re.compile(r'<a id="[\w-]+"></a>')
_NUMBER = re.compile(r"([0-9]+(?:\.[0-9]+)*)([.、][ \t]+|[ \t]+)(.+)")
_ORIGINAL = re.compile(r"(.+?) *（原第 *([0-9]+(?:\.[0-9]+)*) *节）")
_MARKER = re.compile(r" *<!-- *heading-id: *[\w.-]+ *-->$")


def _numbered(title, number, siblings):
    """Require a uniquely numbered chapter in a consecutive sibling sequence."""
    prefix, dot, index = number.rpartition(".")
    if not dot or not re.fullmatch(r"[1-9][0-9]{0,5}", index) or siblings.count(title) != 1:
        return False
    parsed = [_NUMBER.fullmatch(name) for name in siblings]
    numbers = [m[1] if m else None for m in parsed]
    labels = [m[3] if m else name for m, name in zip(parsed, siblings, strict=True)]
    i = siblings.index(title)
    if numbers.count(number) != 1 or labels.count(labels[i]) != 1:
        return False
    return any(0 <= i + step < len(numbers) and numbers[i + step] == f"{prefix}.{int(index) + step}"
               for step in (-1, 1))


def same_title(before: str, after: str, *, numbered_titles: tuple[str, ...] = ()) -> bool:
    """Use only authorized old sibling titles, in order, including this chapter."""
    if not before or not after:
        return False
    if before == after:
        return True
    original = before
    left, right = _MARKER.search(before), _MARKER.search(after)
    if left or right:
        if not left or not right or left[0] != right[0]:
            return False
        before, after = before[:left.start()], after[:right.start()]
    numbered = _NUMBER.fullmatch(before)
    if not numbered:
        return False
    number, separator, label = numbered.groups()
    if note := _ORIGINAL.fullmatch(after):
        return label == note[1] and number == note[2]
    # A bare leading quantity or decimal may be part of the subject.
    return label == after and (separator.startswith((".", "、")) or _numbered(original, number, numbered_titles))


def _standalone(text):
    lines = text.split("\n")
    for token in _MARKDOWN.parse(text):
        if token.type == "paragraph_open" and not token.level and token.map[1] == token.map[0] + 1:
            yield token.map[0], lines[token.map[0]]


def _body(text):
    text = text.strip("\n")
    if not _ANCHOR.fullmatch(text.rpartition("\n")[2]):
        return text
    anchors = {i for i, line in _standalone(text) if _ANCHOR.fullmatch(line)}
    lines = text.split("\n")
    while lines and (len(lines) - 1 in anchors or not lines[-1]):
        lines.pop()
    return "\n".join(lines)


@dataclass(frozen=True)
class _Chapter:
    title: str
    level: int
    body: str


def _chapter(row):
    title, text = row.get("name"), row.get("content")
    if not isinstance(title, str) or not title.strip() or not isinstance(text, str):
        return None
    text = text.replace("\r\n", "\n")
    if "\r" in text or "\x00" in text:
        return None
    tokens = _BLOCKS.parse(text)
    headings = [t for t in tokens if t.type == "heading_open"]
    if not headings:
        # An unheaded preface can only match itself verbatim.
        return _Chapter(title, 0, text) if text.strip() else None
    if len(headings) != 1 or headings[0] is not tokens[0] or headings[0].map[0] or tokens[1].content != title:
        return None
    body = _body("\n".join(text.split("\n")[headings[0].map[1]:]))
    return _Chapter(title, int(headings[0].tag[1:]), body) if body.strip() else None


def _layout(text):
    """Only plain paragraph boundaries may change. Keep all other Markdown syntax."""
    tokens = _MARKDOWN.parse(text)
    structure, breaks = [], {}
    ordered = False
    for i, token in enumerate(tokens):
        if not token.level:
            ordered = token.type == "ordered_list_open"
        if token.type == "paragraph_open":
            if i and tokens[i - 1].type == "paragraph_close":
                prior = tokens[i - 2]
                if (prior.content.endswith(("。", "；")) and token.map[0] == prior.map[1] + 1
                        and (not token.level or token.level == 2 and ordered)):
                    breaks[token.map[0]] = token.level
        elif token.type == "inline":
            structure.extend((c.type, c.markup, c.content, c.attrs) for c in token.children if c.type != "text")
        elif token.type != "paragraph_close":
            structure.append((token.type, token.markup, token.content, token.attrs))
    return structure, breaks


def _same_body(old, current):
    if old == current:
        return True
    structure, breaks = _layout(current)
    if not breaks or structure != _layout(old)[0]:
        return False
    # Consume the original in order. Never delete original whitespace, or
    # join an existing pair of paragraphs to make a different sentence.
    lines = current.split("\n")
    start = pos = 0
    for i, level in breaks.items():
        chunk = "\n".join(lines[start:i-1])
        if lines[i - 1] or not old.startswith(chunk, pos):
            return False
        pos += len(chunk)
        if old.startswith("\n\n", pos):
            pos += 2
        elif level:
            if not lines[i].startswith("   "):
                return False
            lines[i] = lines[i][3:]
        start = i
    return old[pos:] == "\n".join(lines[start:])


def boundary_note(old, current, *, numbered_titles=()):
    """Isolate one labelled note without editing or resegmenting the original.

    Only standalone prose outside the original Markdown may qualify. The
    caller must still check inherited scope and review the *entire* delta.
    """
    before, after = _chapter(old), _chapter(current)
    if (not before or not after or not before.level or not after.level
            or not same_title(before.title, after.title, numbered_titles=numbered_titles)):
        return None
    body = after.body
    blocks = body.split("\n\n")
    if len(blocks) < 2 or any(not b for b in blocks):
        return None
    standalone = dict(_standalone(body))
    start = 1 if _ANCHOR.fullmatch(blocks[0]) and standalone.get(0) == blocks[0] else 0
    matches = []
    for i in (start, len(blocks) - 1):
        note = blocks[i]
        at = sum(b.count("\n") + 2 for b in blocks[:i])
        if (standalone.get(at) != note or body.count(note) != 1 or note in before.body
                or not re.fullmatch(r"\*\*[^*\n]{2,64}\*\*[，,：:　 ].+[。！？.!?]", note)):
            continue
        inline = _MARKDOWN.parseInline(note)[0].children
        if [c.type for c in inline] != ["text", "strong_open", "text", "strong_close", "text"]:
            continue
        remaining = blocks[i+1:] if i == start else blocks[:i]
        if remaining and _same_body(before.body, "\n\n".join(remaining)):
            matches.append(note)
    return matches[0] if len(matches) == 1 else None


def _plain_label(value):
    children = _MARKDOWN.parseInline(value)[0].children
    return len(children) == 1 and children[0].type == "text" and children[0].content == value


def _table(text):
    """Invert only a two-column table with all headers, row keys and values present."""
    lines = text.split("\n")
    if len(lines) < 3 or not re.fullmatch(r"\| *-{3,} *\| *-{3,} *\|", lines[1]):
        return None
    rows = []
    for line in [lines[0], *lines[2:]]:
        if not line:
            break
        if not re.fullmatch(r"\|[^|]+\|[^|]+\|", line) or "\\|" in line:
            return None
        key, value = (v.strip(" ") for v in line[1:-1].split("|"))
        if not _plain_label(key) or not rows and not _plain_label(value):
            return None
        # A table cell is inline. Promoting a list marker, block quote,
        # code fence or reference definition would change its meaning.
        if [t.type for t in _MARKDOWN.parse(value)] != ["paragraph_open", "inline", "paragraph_close"]:
            return None
        rows.append((key, value))
    if len(rows) < 2:
        return None
    header = "　·　".join(rows[0])
    tail = _body("\n".join(lines[len(rows) + 1:]))
    if tail:
        # A list of navigation links may follow the last row. Never move a
        # rule applying to the entire table into just the last child's scope.
        from .association_navigation import _links

        if "\n" in tail or not _links(tail):
            return None
        key, value = rows[-1]
        rows[-1] = (key, value + "\n\n" + tail)
    return f"**{header}**", rows[1:]


def _split(body, children):
    lines = body.split("\n")
    names = {child.title for child in children[1:]}
    labels = [(i, m[1]) for i, line in _standalone(body)
              if (m := re.fullmatch(r"\*\*([^*]+)\*\*", line)) and m[1] in names]
    end = labels[0][0] if labels else len(lines)
    intro = _body("\n".join(lines[:end]))
    if not intro:
        return False
    prior, expected = _table(intro) or (intro, [])
    for (start, title), end in zip(labels, [i for i, _ in labels[1:]] + [len(lines)]):
        expected.append((title, _body("\n".join(lines[start + 1:end]))))
    return (len(children) == len(expected) + 1 and _same_body(prior, children[0].body)
            and all(title == child.title and _same_body(content, child.body)
                    for (title, content), child in zip(expected, children[1:], strict=True)))


def continuity(old: dict, successors: list[dict], *, numbered_titles: tuple[str, ...] = ()) -> bool:
    """Caller checks authorized, unique and adjacent revisions of one document."""
    before = _chapter(old)
    parts = [_chapter(row) for row in successors]
    if not before or not parts or not all(parts):
        return False
    if not same_title(before.title, parts[0].title, numbered_titles=numbered_titles):
        return False
    if not before.level or not parts[0].level:
        return parts == [before]
    if len(parts) == 1:
        return _same_body(before.body, parts[0].body)
    if (parts[1].level <= parts[0].level or any(p.level != parts[1].level for p in parts[2:])
            or len({p.title for p in parts}) != len(parts) or not all(_plain_label(p.title) for p in parts[1:])):
        return False
    return _split(before.body, parts)
