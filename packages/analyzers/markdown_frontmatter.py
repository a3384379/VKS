"""Locate a leading YAML mapping without interpreting or modifying source bytes."""

import re


def frontmatter_bounds(markdown):
    """Return the data start, data end, and end of the closing delimiter line."""
    opening = re.match(r"^\ufeff?---[ \t]*\r?\n", markdown)
    if opening is None:
        return None
    start = opening.end()
    closing = re.search(r"^(?:---|\.\.\.)[ \t]*\r?(?:\n|$)", markdown[start:], flags=re.MULTILINE)
    if closing is None:
        return None
    end = start + closing.start()
    if not re.search(r"^\s*[\w\"'][^:\r\n]*:(?:\s|$)", markdown[start:end], re.MULTILINE):
        return None
    return start, end, start + closing.end()


def without_frontmatter(markdown):
    """Keep codepoint indexes and line endings intact for source locations."""
    bounds = frontmatter_bounds(markdown)
    if bounds is None:
        return markdown
    stop = bounds[-1]
    return re.sub(r"[^\r\n]", " ", markdown[:stop]) + markdown[stop:]
