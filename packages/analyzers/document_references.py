"""Parse explicit, non-executable document link declarations."""

import re
import unicodedata
from bisect import bisect_right
from collections import Counter, defaultdict
from hashlib import sha256
from html import unescape
from html.entities import html5
from html.parser import HTMLParser
from pathlib import PurePosixPath
from types import SimpleNamespace
from urllib.parse import quote, unquote

from markdown_it import MarkdownIt
from markdown_it.helpers import parseLinkDestination
from markdown_it.rules_block import table
from markdown_it.rules_block.fence import make_fence_rule
from markdown_it.rules_inline import autolink, link
from markdown_it.rules_inline.html_inline import html_inline
from mdit_py_plugins.footnote import footnote_plugin

DOCUMENT_SUFFIXES = {".md", ".markdown", ".txt", ".html", ".htm"}
SOURCE_PARSER_VERSION = 3
RANGE_BASIS = "document_markdown_unicode_codepoints"
STABLE_PREFIX = "vks:document/"
EMBED_PREFIX = "vks:embed/"
WIKI_PREFIX = "vks:wiki/"
_WIKI = re.compile(r"!?\[\[([^\[\]\r\n]{1,4096})\]\]")


def embedded_href(href):
    return href.startswith(EMBED_PREFIX)


def _wiki_link(state, silent):
    if state.linkLevel or state.src[state.pos] not in "[!":
        return False
    match = _WIKI.match(state.src, state.pos, state.posMax)
    if match is None or not match[1].strip():
        return False
    if not silent:
        token = state.push("wiki_link", "a", 0)
        prefix = EMBED_PREFIX + "wiki/" if match[0].startswith("!") else WIKI_PREFIX
        token.attrSet("href", _Destination(prefix + quote(match[1], safe=""), match[1]))
        token.content = match[1]
        token.meta["span"] = match.span()
    state.pos = match.end()
    return True
REFERENCE_ID_PATTERN = r"[A-Za-z0-9_.:-]{1,96}"
MAX_REFERENCE_HREF_CHARS = 4096


def valid_reference_id(value):
    return isinstance(value, str) and re.fullmatch(REFERENCE_ID_PATTERN, value) is not None


def valid_binding(binding, basis):
    if "status" in binding:
        return (
            set(binding) == {"status", "target_kind"}
            and binding["status"] in ("unavailable", "out_of_scope")
            and binding["target_kind"] in ("document", "section")
            and basis is None
        )
    return isinstance(binding.get("document_key"), str) and (
        binding.get("section_key") is None or isinstance(binding["section_key"], str)
    )


def _record_link(rule):
    def record(state, silent):
        start, mark = state.pos, len(state.tokens)
        result = rule(state, silent)
        if result and not silent:
            token = next(token for token in state.tokens[mark:] if token.type == "link_open")
            token.meta["span"] = (start, state.pos)
        return result

    return record


# remark-math uses dollar runs like code spans: the closer has exactly the
# opener's length, including after a backslash inside the literal. An unmatched
# run stays ordinary text. Index runs once per inline block for bounded lookup.
_DOLLARS = re.compile(r"\$+")


def _math_text(state, silent):
    if state.src[state.pos] != "$":
        return False
    start = state.pos
    end = _DOLLARS.match(state.src, start, state.posMax).end()
    width = end - start
    if not hasattr(state, "vks_math_runs"):
        runs = defaultdict(list)
        for match in _DOLLARS.finditer(state.src):
            runs[match.end() - match.start()].append(match.start())
        state.vks_math_runs = runs
    candidates = state.vks_math_runs.get(width, ())
    index = bisect_right(candidates, start)
    if index < len(candidates) and candidates[index] + width <= state.posMax:
        close = candidates[index]
        if not silent:
            token = state.push("math_inline", "math", 0)
            token.content = state.src[end:close]
        state.pos = close + width
    else:
        if not silent:
            state.pending += state.src[start:end]
        state.pos = end
    return True


_math_flow = make_fence_rule(markers=("$",), token_type="math_block", min_markers=2, disallow_marker_in_info=("$",))


def _table_cells(state, start_line, end_line, silent):
    """Retain raw cell spelling and columns while the GFM table rule owns its boundaries."""
    mark = len(state.tokens)
    result = table(state, start_line, end_line, silent)
    if not result or silent:
        return result
    current_line = None
    for token in state.tokens[mark:]:
        if token.type != "inline":
            continue
        line = token.map[0]
        if line != current_line:
            current_line = line
            start = state.bMarks[line] + state.tShift[line]
            raw = state.src[start : state.eMarks[line]]
            base = start - (state.src.rfind("\n", 0, start) + 1)
            # Match markdown-it's escapedSplit, retaining escaped pipes for raw_href.
            cells = iter(re.split(r"(?<!\\)\|", raw))
            offset = 0
            if raw.startswith("|"):
                next(cells)
                offset = 1
        cell = next(cells, "")
        token.content = cell.strip()
        token.meta["source_column"] = base + offset + len(cell) - len(cell.lstrip())
        offset += len(cell) + 1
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
        self.source = markdown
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
    if href.startswith(EMBED_PREFIX):
        href = "vks:" + href.removeprefix(EMBED_PREFIX)
    if href.startswith(WIKI_PREFIX):
        try:
            spelling = _decode(href.removeprefix(WIKI_PREFIX)).strip()
        except ValueError:
            return {"unsupported": True}
        if spelling.startswith(STABLE_PREFIX):
            return selector(spelling, current_path)
        path, _, fragment = spelling.partition("#")
        path = unicodedata.normalize("NFC", path.strip())
        fragment = unicodedata.normalize("NFC", fragment.strip()) or None
        if not path:
            return {"path": current_path, "fragment": fragment, "same_document": True} if fragment else {"unsupported": True}
        if "/" in path or PurePosixPath(path).suffix.lower() in DOCUMENT_SUFFIXES:
            # Wiki titles are literal. Encode the input before reusing the exact path rules.
            relative = path if PurePosixPath(path).suffix.lower() in DOCUMENT_SUFFIXES else path + ".md"
            return selector(quote(relative, safe="/") + ("#" + quote(fragment, safe="") if fragment else ""), current_path)
        return {"wiki_title": path, "fragment": fragment}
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


_HEADING_ID = re.compile(r"<!--\s*heading-id:\s*([^\s<>#]{1,512})\s*-->")


def heading_aliases(heading):
    children = [child for token in MarkdownIt("commonmark").parseInline(heading) for child in token.children or ()]
    explicit = {
        unicodedata.normalize("NFC", match[1])
        for child in children
        if child.type == "html_inline" and (match := _HEADING_ID.fullmatch(child.content))
    }
    plain = "".join(child.content for child in children if child.type in {"text", "code_inline"})
    normalized = unicodedata.normalize("NFC", plain or heading).strip()
    slug = "".join(char for char in normalized.casefold() if char.isalnum() or char in {" ", "-", "_"})
    return explicit, {normalized, "-".join(slug.split())} - {""}


class _Destination(str):
    """Carry the spelling read by CommonMark through inline and reference rules."""

    def __new__(cls, decoded, raw):
        value = super().__new__(cls, decoded)
        value.raw = raw
        return value


def _destination(source, pos, maximum):
    result = parseLinkDestination(source, pos, maximum)
    if result.ok:
        raw = source[pos : result.pos]
        result.str = _Destination(result.str, raw[1:-1] if raw.startswith("<") else raw)
    return result


# HTMLParser supplies decoded attribute values and the exact start tag. Scan
# complete attributes so text inside another quoted value cannot become a href.
_ATTRIBUTE = re.compile(r"""\s+([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?""")
_ANCHOR_TAG = re.compile(r"<a(?=[\s/>])", re.IGNORECASE)
_LITERAL_CONTAINERS = {"code", "pre", "script", "style", "template", "textarea", "iframe", "noscript", "object"}


def html_href_span(source, start=0):
    """Offsets of the original href value in an anchor at an exact source position."""
    tag = _ANCHOR_TAG.match(source, start)
    if tag is None:
        return None
    offset = tag.end()
    while attribute := _ATTRIBUTE.match(source, offset):
        if attribute[1].casefold() == "href":
            return attribute.span(attribute.lastindex) if attribute.lastindex > 1 else None
        offset = attribute.end()
    return None


_CHARACTER_REFERENCE = re.compile(r"&#(?:[xX][a-fA-F0-9]+|[0-9]+);?|&[a-zA-Z][a-zA-Z0-9]*;?")


def html_attribute_value(raw):
    """An ambiguous ampersand before an alphanumeric or '=' stays literal in attributes."""
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")

    def decode(match):
        name = match[0][1:]
        if name.startswith("#"):
            return unescape(match[0])
        if not name.endswith(";") and raw[match.end() : match.end() + 1] == "=":
            return match[0]
        return html5.get(name, match[0])

    return _CHARACTER_REFERENCE.sub(decode, raw)


def converted_html_href(row, canonical_raw, origin):
    """Verify the original attribute and the destination written by the legacy HTML converter."""
    raw = row["raw_href"]
    return (
        origin == "markdown"
        and row["origin"] in {"html", "explicit_binding"}
        and unescape(raw) == canonical_raw
        and html_attribute_value(raw) == row.get("href", raw)
    )


class _StaticHTML(HTMLParser):
    """Keep inert-container and navigation context across CommonMark tokens."""

    def __init__(self, path, lines, navigation_hrefs, declarations, anchors, locators):
        super().__init__()
        self.path = path
        self.lines = lines
        self.navigation_hrefs = navigation_hrefs
        self.declarations = declarations
        self.anchors = anchors
        self.locators = locators
        self.literal = []
        self.nav_depth = 0
        self.pending = None

    def begin(self, token, source, offsets, starts, navigational):
        self.source = source
        self.first_line = token.map[0]
        self.block = token.type == "html_block"
        self.offsets = offsets
        self.starts = starts
        self.navigational = navigational

    def consume(self, chunk, base=0):
        self.reset()
        self.base = base
        self.chunk_starts = [0, *(m.end() for m in re.finditer("\n", chunk))]
        self.feed(chunk)

    def tag_offset(self):
        line, column = self.getpos()
        return self.base + self.chunk_starts[line - 1] + column

    def handle_starttag(self, tag, attributes):
        if tag in _LITERAL_CONTAINERS:
            self.literal.append(tag)
        if self.literal:
            return
        if tag == "nav":
            self.nav_depth += 1
        # Browsers use the first attribute when a name is repeated.
        attrs = dict(reversed(attributes))
        start = self.tag_offset()
        line_index = bisect_right(self.starts, start) - 1
        column = start - self.starts[line_index]
        line = (
            bisect_right(self.lines.offsets, self.offsets[line_index] + column)
            if self.offsets
            else self.first_line + line_index + 1
        )
        for name in {attrs.get("id"), attrs.get("name") if tag == "a" else None} - {None, ""}:
            self.anchors[name].append(line)
        if tag != "a":
            return
        self.pending = None
        raw_tag = self.get_starttag_text()
        end = start + len(raw_tag)
        span = html_href_span(raw_tag)
        if span is None:
            return
        raw_href = raw_tag[span[0] : span[1]]
        href = html_attribute_value(raw_href)
        if not href or not selector(href, self.path):
            return
        # CommonMark normalized line endings before tokenization. Retain the
        # actual attribute spelling from the document when its span is mapped.
        exact = self.lines.inline_range(self.starts, self.offsets, (start + span[0], start + span[1]))
        if exact:
            raw_href = self.lines.source[exact["start_offset"] : exact["end_offset"]]
        row = {
            "raw_href": raw_href,
            "href": href,
            "source_range": self.lines.inline_range(self.starts, self.offsets, (start, end)),
            "definition_range": None,
            "link_text": "",
            "line": line,
            "role": "navigation" if self.nav_depth or self.navigational or href in self.navigation_hrefs else "content",
            "origin": "html",
            "context": "" if self.block else self.source.strip(),
        }
        self.declarations.append(row)
        if self.locators is not None:
            location = (
                ("html", self.first_line, line_index + 1, column) if self.block else ("inline", self.first_line, start)
            )
            self.locators.append(("source", row["source_range"]["start_offset"]) if row["source_range"] else location)
        self.pending = (row, self.block)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag == "a":
            self.pending = None
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        from bs4 import BeautifulSoup

        if self.literal:
            if tag in self.literal:
                del self.literal[len(self.literal) - 1 - self.literal[::-1].index(tag) :]
            return
        if tag == "nav":
            self.nav_depth = max(0, self.nav_depth - 1)
        if tag == "a" and self.pending is not None:
            row, block = self.pending
            start = self.tag_offset()
            end = self.source.find(">", start) + 1
            opening = row["source_range"]
            closing = self.lines.inline_range(self.starts, self.offsets, (start, end))
            if opening and closing:
                label = self.lines.source[opening["end_offset"] : closing["start_offset"]]
                row["source_range"] = source_range(opening["start_offset"], closing["end_offset"])
                if block:
                    label = BeautifulSoup(label, "html.parser").get_text(" ", strip=True)
                    row["context"] = label
                row["link_text"] = label
            else:
                row["source_range"] = None
            self.pending = None


def _anchor_html(content):
    from bs4 import BeautifulSoup

    if not re.match(r"^\s*<a\b", content, flags=re.IGNORECASE):
        return None
    return BeautifulSoup(content, "html.parser").find("a")


def extract(
    markdown, path, *, origin="markdown", navigation_hrefs=(), legacy=False, previous_syntax=False, locators=None,
    wiki=True,
):
    from bs4 import BeautifulSoup

    parser = MarkdownIt("commonmark", {"store_labels": True})
    if not legacy:
        parser.use(footnote_plugin, inline=False)
    if not legacy and not previous_syntax:
        parser.normalizeLinkText = lambda url: url
        parser.block.ruler.at("table", _table_cells, {"alt": ["paragraph", "reference"]})
        parser.enable("table")
        parser.inline.ruler.before("backticks", "math_text", _math_text)
        parser.block.ruler.before(
            "fence", "math_flow", _math_flow, {"alt": ["paragraph", "reference", "blockquote", "list"]}
        )
    if wiki and not legacy and not previous_syntax:
        parser.inline.ruler.before("link", "vks_wiki", _wiki_link)
    parser.inline.ruler.at("autolink", _record_link(autolink))
    # The default helpers are a shared module. Replace them only on this parser.
    parser.helpers = SimpleNamespace(**{**vars(parser.helpers), "parseLinkDestination": _destination})
    parser.normalizeLink = lambda href: href
    parser.inline.ruler.at("link", _record_link(link))
    parser.inline.ruler.at("html_inline", _record_html)
    env = {}
    from .markdown_frontmatter import without_frontmatter

    tokens = parser.parse(markdown if legacy or previous_syntax else without_frontmatter(markdown), env)
    lines = SourceLines(markdown)
    declarations = []
    anchors = defaultdict(list)
    navigational = False
    html = _StaticHTML(path, lines, navigation_hrefs, declarations, anchors, locators)
    for token in tokens:
        if token.type == "html_block" and token.map:
            marker = token.content.strip().casefold()
            if not html.literal and marker in {"<!-- vks:toc:start -->", "<!-- vks:toc:end -->"}:
                navigational = marker.endswith("start -->")
                continue
            if not legacy:
                content = token.content.removesuffix("\n")
                offsets = lines.block_offsets(content, token.map)
                starts = [0, *(match.end() for match in re.finditer("\n", content))]
                html.begin(token, content, offsets, starts, navigational)
                html.consume(content)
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
                    if locators is not None:
                        offsets = lines.block_offsets(token.content.removesuffix("\n"), token.map)
                        if offsets and anchor.sourceline:
                            locators.append(("source", offsets[anchor.sourceline - 1] + anchor.sourcepos))
                        else:
                            locators.append(("html", token.map[0], anchor.sourceline, anchor.sourcepos))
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
        if "source_column" in token.meta:
            offsets = [lines.offsets[token.map[0]] + token.meta["source_column"]]
        else:
            offsets = lines.block_offsets(token.content, token.map)
        inline_starts = [0, *(match.end() for match in re.finditer("\n", token.content))]
        children = token.children or []
        html.begin(token, token.content, offsets, inline_starts, navigational)
        for i, child in enumerate(children):
            if not legacy and child.type == "html_inline":
                html.consume(child.content, child.meta["span"][0])
                continue
            if not legacy and html.literal:
                continue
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
            elif child.type == "wiki_link":
                href, label = child.attrGet("href"), child.content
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
            if locators is not None:
                locators.append(
                    ("source", placement["start_offset"]) if placement else ("inline", token.map[0], span[0] if span else i)
                )
            if (legacy or previous_syntax) and child.markup == "autolink":
                # Historic extractors had no autolink span and reported the block's line.
                placement, line = None, token.map[0] + 1
            declarations.append(
                {
                    "raw_href": href if legacy else getattr(href, "raw", href),
                    "href": str(href),
                    "link_text": label,
                    "source_range": placement,
                    "definition_range": definition,
                    "line": line,
                    "role": "navigation" if html.nav_depth or navigational or href in navigation_hrefs else "content",
                    "origin": declaration_origin,
                    "context": token.content.strip(),
                }
            )
    return declarations, dict(anchors)


class SourceOccurrences:
    """Verify each frozen range against one actual document link, at most once."""

    def __init__(self, markdown, path, *, previous_syntax=False):
        links, _ = extract(markdown, path, previous_syntax=previous_syntax)
        self.unlocated = Counter((r["raw_href"], r["href"]) for r in links if r["source_range"] is None)
        self.remaining = {
            position["start_offset"]: (position["end_offset"], link["raw_href"], link["href"], link["origin"])
            for link in links
            if (position := link["source_range"]) is not None
        }

    def take(self, row, position, *, strict_raw=False):
        start = position["start_offset"]
        declaration = self.remaining.get(start)
        if declaration is None:
            return False
        end, raw, href, origin = declaration
        # Older v1 exports stored only the decoded destination in raw_href.
        exact = href == row.get("href", row["raw_href"]) and (
            raw == row["raw_href"] or ("href" not in row and not strict_raw)
        )
        if end != position["end_offset"] or not (exact or converted_html_href(row, raw, origin)):
            return False
        del self.remaining[start]
        return True

    @classmethod
    def matches_previous_document(cls, markdown, path, rows):
        """An unversioned frozen document may match the entire previous syntax, never a mix of both."""
        old = cls(markdown, path, previous_syntax=True)
        sidecar_only = Counter()
        for row in rows:
            if (position := row["source_range"]) is not None:
                if not old.take(row, position):
                    return False
            elif row["origin"] != "explicit_binding":
                key = row["raw_href"], row.get("href", row["raw_href"])
                if old.unlocated[key] <= 0:
                    return False
                old.unlocated[key] -= 1
            else:
                sidecar_only[row["raw_href"], row.get("href", row["raw_href"])] += 1
        # An old explicit binding can also belong to an authored autolink.
        return not old.remaining and old.unlocated <= sidecar_only


def declarations_for_links(links, document_key, section_at):
    from .vks_ingest import canonical_json

    def digest(value):
        return sha256(canonical_json(value)).hexdigest()

    repeated = Counter()
    rows = []
    for item in links:
        link = dict(item)
        source_key = section_at(link.pop("line"))
        context = link.pop("context")
        anchor = digest([source_key, link["href"], link["link_text"], context])
        ordinal = repeated[anchor]
        repeated[anchor] += 1
        occurrence = "occ-" + digest([document_key, anchor, ordinal])[:40]
        rows.append(
            {
                **link,
                "id": "ref-" + digest([document_key, occurrence])[:40],
                "occurrence_key": occurrence,
                "source_section_key": source_key,
                "anchor_text": anchor,
                "binding": None,
                "binding_origin": None,
                "basis_target_content_sha256": None,
                "excluded": False,
            }
        )
    return rows
