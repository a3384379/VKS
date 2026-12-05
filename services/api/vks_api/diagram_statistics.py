"""Count diagram declarations from the exact Markdown offered by a reader."""

import re
from functools import lru_cache

from markdown_it import MarkdownIt

_DIAGRAM_LANGUAGES = frozenset({"mermaid", "mmd", "plantuml", "puml", "uml"})
_DIAGRAM_HINT = re.compile(r"\b(?:mermaid|mmd|plantuml|puml|uml)\b", re.IGNORECASE)
_MARKDOWN = MarkdownIt("commonmark")


def count_diagrams(markdown: str) -> int:
    if not _DIAGRAM_HINT.search(markdown):
        return 0
    return _count_fences(markdown) if len(markdown) <= 128 * 1024 else _count_fences.__wrapped__(markdown)


@lru_cache(maxsize=384)
def _count_fences(markdown):
    return sum(
        1 for token in _MARKDOWN.parse(markdown)
        if token.type == "fence"
        and (info := token.info.split(None, 1))
        and info[0].lower() in _DIAGRAM_LANGUAGES
        and token.content.strip()
    )
