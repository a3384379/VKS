"""Parse explicit, non-executable document link declarations."""

import re
import unicodedata
from bisect import bisect_right
from collections import defaultdict
from pathlib import PurePosixPath
from urllib.parse import unquote

from bs4 import BeautifulSoup
from markdown_it import MarkdownIt
from markdown_it.rules_inline import link
from markdown_it.rules_inline.html_inline import html_inline

DOCUMENT_SUFFIXES = {".md", ".markdown", ".txt", ".html", ".htm"}
RANGE_BASIS = "document_markdown_unicode_codepoints"
STABLE_PREFIX = "vks:document/"
REFERENCE_ID_PATTERN = r"[A-Za-z0-9_.:-]{1,96}"
MAX_REFERENCE_HREF_CHARS = 4096


def valid_reference_id(value):
    return isinstance(value, str) and re.fullmatch(REFERENCE_ID_PATTERN, value) is not None


def _record_link(state, silent):
    start, mark = state.pos, len(state.tokens)
    result = link(state, silent)
    if result and not silent:
        token = next(token for token in state.tokens[mark:] if token.type == "link_open")
        token.meta["span"] = (start, state.pos)
    return result


def _record_html(state, silent):
    start = state.pos
    result = html_inline(state, silent)
    if result and not silent:
        state.tokens[-1].meta["span"] = (start, state.pos)
    return result


def source_range(start, end):
    return {"basis": RANGE_BASIS, "start_offset": start, "end_offset": end}


class SourceLines:
    def __init__(self, markdown):
        self.lines = []
        self.offsets = []
        start = 0
        for match in re.finditer(r"\r\n?|\n", markdown):
            self.lines.append(markdown[start : match.start()])
            self.offsets.append(start)
            start = match.end()
        self.lines.append(markdown[start:])
        self.offsets.append(start)

    def block_offsets(self, text, line_range):
        if not line_range:
            return None
        parts = text.split("\n")
        start, end = line_range
        # Block tokens may strip quote/list prefixes and trailing whitespace.
        # A source match requires one exact placement for every nonempty line.
        if end - start < len(parts):
            return None
        pending = iter(self.lines[start:end])
        line_number, offsets = start, []
        for part in parts:
            while True:
                line = next(pending, None)
                if line is None:
                    return None
                position = line.find(part)
                absolute = self.offsets[line_number]
                line_number += 1
                if position < 0:
                    continue
                if part and line.find(part, position + 1) >= 0:
                    return None
                offsets.append(absolute + position)
                break
        return offsets

    def inline_range(self, line_starts, offsets, span):
        if not offsets or not span:
            return None
        start, end = span
        start_line = bisect_right(line_starts, start) - 1
        end_line = bisect_right(line_starts, end - 1) - 1
        return source_range(
            offsets[start_line] + start - line_starts[start_line],
            offsets[end_line] + end - line_starts[end_line],
        )

    def line_range(self, start, end):
        return source_range(
            self.offsets[start],
            self.offsets[min(end, len(self.offsets) - 1)] + (len(self.lines[-1]) if end >= len(self.offsets) else 0),
        )


def _decode(value):
    if re.search(r"%(?![0-9a-fA-F]{2})", value):
        raise ValueError("Invalid percent encoding")
    value = unquote(value, encoding="utf-8", errors="strict")
    if any(ord(char) < 32 or ord(char) == 127 for char in value) or "\\" in value:
        raise ValueError("Invalid target character")
    return value


def selector(href, current_path):
    """Return a stable or exact package-relative selector, or None for other links."""
    if href.startswith(STABLE_PREFIX):
        raw_key, _, raw_fragment = href.removeprefix(STABLE_PREFIX).partition("#")
        try:
            if not raw_key:
                raise ValueError("Empty document key")
            return {"document_key": _decode(raw_key), "section_key": _decode(raw_fragment) or None}
        except ValueError:
            return {"unsupported": True}
    if href.startswith(("//", "/")) or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", href):
        return None
    raw_path, hash_marker, raw_fragment = href.partition("#")
    raw_path, _, _query = raw_path.partition("?")
    if not raw_path and (not hash_marker or not raw_fragment):
        return None
    try:
        path, fragment = _decode(raw_path), _decode(raw_fragment)
    except ValueError:
        return (
            {"unsupported": True}
            if raw_fragment or PurePosixPath(raw_path).suffix.lower() in DOCUMENT_SUFFIXES
            else None
        )
    if path.startswith("/"):
        return {"unsupported": True}
    if path and PurePosixPath(path).suffix.lower() not in DOCUMENT_SUFFIXES:
        return None
    if not path:
        return {"path": current_path, "fragment": fragment or None, "same_document": True}
    parts = list(PurePosixPath(current_path).parent.parts)
    for part in path.split("/"):
        if part == "..":
            if not parts:
                return {"unsupported": True}
            parts.pop()
        elif part and part != ".":
            parts.append(part)
    return {"path": "/".join(parts), "fragment": fragment or None}


def heading_aliases(heading):
    plain = "".join(
        child.content
        for token in MarkdownIt("commonmark").parseInline(heading)
        for child in token.children or ()
        if child.type in {"text", "code_inline"}
    )
    normalized = unicodedata.normalize("NFC", plain or heading).strip()
    slug = "".join(char for char in normalized.casefold() if char.isalnum() or char in {" ", "-", "_"})
    return {normalized, "-".join(slug.split())} - {""}


def _anchor_html(content):
    if not re.match(r"^\s*<a\b", content, flags=re.IGNORECASE):
        return None
    return BeautifulSoup(content, "html.parser").find("a")


def extract(markdown, path, *, origin="markdown", navigation_hrefs=()):
    parser = MarkdownIt("commonmark", {"store_labels": True})
    parser.normalizeLink = lambda href: href
    parser.inline.ruler.at("link", _record_link)
    parser.inline.ruler.at("html_inline", _record_html)
    env = {}
    tokens = parser.parse(markdown, env)
    lines = SourceLines(markdown)
    declarations = []
    anchors = defaultdict(list)
    navigational = False
    for token in tokens:
        if token.type == "html_block" and token.map:
            marker = token.content.strip().casefold()
            if marker in {"<!-- vks:toc:start -->", "<!-- vks:toc:end -->"}:
                navigational = marker.endswith("start -->")
                continue
            if not re.match(r"^\s*<a\b", token.content, flags=re.IGNORECASE):
                continue
            soup = BeautifulSoup(token.content, "html.parser")
            for anchor in soup.find_all("a"):
                for native in {anchor.get("id"), anchor.get("name")} - {None, ""}:
                    anchors[native].append(token.map[0] + 1)
                href = anchor.get("href")
                if (
                    href
                    and selector(href, path)
                    and not anchor.find_parent(["pre", "code", "script", "style", "template"])
                ):
                    declarations.append(
                        {
                            "raw_href": href,
                            "href": href,
                            "link_text": anchor.get_text(" ", strip=True),
                            "source_range": None,
                            "definition_range": None,
                            "line": token.map[0] + 1,
                            "role": "navigation" if navigational or href in navigation_hrefs else "content",
                            "origin": "html",
                            "context": anchor.get_text(" ", strip=True),
                        }
                    )
            continue
        if token.type != "inline":
            continue
        offsets = lines.block_offsets(token.content, token.map)
        inline_starts = [0, *(match.end() for match in re.finditer("\n", token.content))]
        children = token.children or []
        for i, child in enumerate(children):
            definition = None
            if child.type == "link_open":
                href = child.attrGet("href")
                close = next(
                    (j for j in range(i + 1, len(children)) if children[j].type == "link_close"), len(children)
                )
                label = "".join(
                    item.content for item in children[i + 1 : close] if item.type in {"text", "code_inline"}
                )
                reference = env.get("references", {}).get(child.meta.get("label"))
                if reference:
                    start, end = child.meta["span"]
                    if re.fullmatch(r"\[\d+\]", token.content[start:end]):
                        continue  # Existing numbered source annotations.
                    definition = lines.line_range(*reference["map"])
                declaration_origin = origin
            elif child.type == "html_inline":
                anchor = _anchor_html(child.content)
                if not anchor:
                    continue
                for native in {anchor.get("id"), anchor.get("name")} - {None, ""}:
                    if token.map:
                        anchors[native].append(token.map[0] + 1)
                href = anchor.get("href")
                label = anchor.get_text(" ", strip=True)
                declaration_origin = "html"
                # One HTML link may have plain/Markdown text between two inline tokens.
                if child.meta.get("span"):
                    close = next(
                        (
                            item
                            for item in children[i + 1 :]
                            if item.type == "html_inline" and item.content.strip().casefold() == "</a>"
                        ),
                        None,
                    )
                    if close and close.meta.get("span"):
                        child.meta["span"] = (child.meta["span"][0], close.meta["span"][1])
                        label = token.content[child.meta["span"][0] + len(child.content) : close.meta["span"][0]]
            else:
                continue
            if not href or not selector(href, path):
                continue
            span = child.meta.get("span")
            placement = lines.inline_range(inline_starts, offsets, span)
            line = (
                bisect_right(lines.offsets, placement["start_offset"])
                if placement
                else token.map[0] + 1
                if token.map
                else None
            )
            declarations.append(
                {
                    "raw_href": href,
                    "href": href,
                    "link_text": label,
                    "source_range": placement,
                    "definition_range": definition,
                    "line": line,
                    "role": "navigation" if navigational or href in navigation_hrefs else "content",
                    "origin": declaration_origin,
                    "context": token.content.strip(),
                }
            )
    return declarations, dict(anchors)
