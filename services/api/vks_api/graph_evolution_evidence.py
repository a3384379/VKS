"""Reauthorize saved passages with exact document membership and Unicode offsets."""

from collections import defaultdict
from collections.abc import Iterable

from .service import DomainError


def resolve_saved_passages(evolution, session, actor, pid, anchors: Iterable):
    """Return authorized document/section pairs keyed by their frozen anchor."""
    by_release = defaultdict(dict)
    for anchor in anchors:
        passage = anchor.passage
        pair = (str(passage.document_revision_id), str(passage.section_revision_id))
        by_release[str(anchor.release_id)].setdefault(pair, []).append(anchor)

    resolved = {}
    for release_id, entries in by_release.items():
        _, _, choices = evolution._release(session, actor, pid, release_id)
        ids = {revision_id for pair in entries for revision_id in pair}
        for document, _, section in evolution._sources(session, actor, pid, choices, ids):
            for anchor in entries.get((document.id, section.id), ()):
                passage = anchor.passage
                if section.content[passage.start:passage.end] != passage.quote:
                    raise DomainError("VKS_INVALID_EVIDENCE", "证据摘录与保存版本的准确章节不一致", 422)
                resolved[anchor.identity()] = (document, section)
    expected = {anchor.identity() for entries in by_release.values() for anchors in entries.values() for anchor in anchors}
    if resolved.keys() != expected:
        raise DomainError("VKS_NOT_FOUND", "未找到可读取的证据", 404)
    return resolved
