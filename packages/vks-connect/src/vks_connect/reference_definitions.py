"""Select auxiliary Markdown definitions without modifying source bodies."""

import re

from markdown_it import MarkdownIt
from mdit_py_plugins.footnote import footnote_plugin

_UNRESOLVED_REFERENCE = re.compile(r"\[\^[^[\]\n]+\]|\[[^[\]\n]+\]\[[^[\]\n]*\]")


def definition_parser(*, move_notes=True):
    return MarkdownIt("commonmark", {"store_labels": True, "inline_definitions": True}).use(
        footnote_plugin, inline=False, move_to_end=move_notes,
    )


def chapter_definitions(chapters):
    parser = definition_parser(move_notes=False)
    definitions = {}
    for section_id, content in chapters:
        if "]:" not in content:
            continue
        lines = content.split("\n")
        for token in parser.parse(content):
            if token.level != 0:
                continue
            if token.type == "definition":
                key = ("link", token.meta["id"])
            elif token.type == "footnote_reference_open":
                key = ("footnote", token.meta["label"])
            else:
                continue
            start, end = token.map
            definitions.setdefault(key, (section_id, "\n".join(lines[start:end]).rstrip()))
    return definitions


def definition_context(section_id, content, definitions, *, max_chars=None):
    external = {key: item for key, item in definitions.items() if item[0] != section_id}
    if not external and max_chars is None:
        return "", set(), False
    source = "\n\n".join([content, *(text for _, text in external.values())])
    # Footnotes may themselves contain reference links or images.
    used = set()
    unresolved = False
    for token in definition_parser().parse(source):
        if token.type == "footnote_open":
            used.add(("footnote", token.meta["label"]))
        for child in token.children or ():
            if child.type in {"link_open", "image"} and "label" in child.meta:
                used.add(("link", child.meta["label"]))
            if child.type == "text" and _UNRESOLVED_REFERENCE.search(child.content):
                unresolved = True
    included, dependencies, chars = [], set(), 0
    for key, (rid, text) in external.items():
        if key not in used:
            continue
        next_chars = chars + len(text) + (2 if included else 0)
        if max_chars is not None and next_chars > max_chars:
            unresolved = True
            continue
        included.append(text)
        dependencies.add(rid)
        chars = next_chars
    return "\n\n".join(included), dependencies, unresolved
