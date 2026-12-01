"""Read verified prior and current document-reference text within current grants."""

from sqlalchemy import select
from sqlalchemy.orm import load_only

from .document_references import DocumentReferenceService, _index_data, _scope, _visible_endpoints, _visible_reference
from .materials import MaterialTrash
from .models import DocumentReferenceIndex, Release, Revision
from .service import DomainError, sha

MAX_TEXT_CHARS = 12000


def _history(service, reader, s, actor, pid, release, target, basis):
    candidates = s.scalars(
        select(Revision)
        .where(
            Revision.project_id == pid,
            Revision.entity_id == target.entity_id,
            Revision.semantic_content_sha256 == basis,
        )
        .order_by(Revision.created_at.desc(), Revision.id.desc())
        .limit(32)
    ).all()
    readable = {
        row.id: row
        for row in candidates
        if sha(row.content.encode()) == basis and service._visible_revision(s, actor, pid, row)
    }
    if not readable:
        return None
    if not release and service._can(s, actor, pid, "knowledge:edit"):
        return next(iter(readable.values()))
    trashed = (
        select(MaterialTrash.target_id)
        .where(
            MaterialTrash.project_id == pid,
            MaterialTrash.target_id == Release.id,
            MaterialTrash.kind.in_(("version", "purged_version")),
        )
        .exists()
    )
    for saved in s.scalars(
        service._release_catalog(pid)
        .options(
            load_only(Release.id, Release.project_id, Release.analysis_set_id, Release.manifest_sha256),
        )
        .where(Release.created_at <= release.created_at, ~trashed)
        .limit(24)
    ).all():
        old = reader.index(s, saved).selections.get(target.entity_id)
        if old in readable:
            return readable[old]
    return None


def _window(previous, current):
    if previous is None or max(len(previous.content), len(current.content)) <= MAX_TEXT_CHARS:
        return 0
    first_change = next(
        (i for i, pair in enumerate(zip(previous.content, current.content)) if pair[0] != pair[1]),
        min(len(previous.content), len(current.content)),
    )
    return max(0, first_change - MAX_TEXT_CHARS // 4)


def _excerpt(revision, offset):
    return {
        "revision_id": revision.id,
        "content_sha256": sha(revision.content.encode()),
        "content": revision.content[offset : offset + MAX_TEXT_CHARS],
        "offset": offset,
    }


def compare(service, actor, pid, form):
    references = DocumentReferenceService(service)
    with references.reading.db() as s:
        analysis, release = references._scope(s, actor, pid, form)
        docs, _ = references._documents(s, actor, pid, analysis, release, [form["document_id"]])
        _, source = docs[form["document_id"]]
        if source.id != form["revision_id"]:
            raise DomainError("VKS_NOT_FOUND", "未找到当前范围内可读取的文档修订", 404)
        _, _, rows, details = _index_data(
            service,
            s,
            analysis,
            release,
            condition=(
                (DocumentReferenceIndex.source_document_revision_id == source.id)
                & (DocumentReferenceIndex.reference_id == form["reference_id"])
            ),
            saved_filter=("outgoing", {source.id}, ()),
        )
        row = next((row for row in rows if row["id"] == form["reference_id"]), None)
        if row is None:
            raise DomainError("VKS_NOT_FOUND", "未找到当前范围内的引用", 404)
        detail = details.get(row["id"], {})
        visible = _visible_endpoints(service, s, actor, pid, (row,), (detail,))
        projected = _visible_reference(row, visible, detail)
        if (
            projected is None
            or projected["resolution_status"] != "resolved"
            or projected["content_status"] != "changed"
        ):
            raise DomainError("VKS_TARGET_UNAVAILABLE", "当前引用没有可比较的已变化目标", 404)
        endpoint = projected["target"]
        target = visible[endpoint["section_revision_id"] or endpoint["document_revision_id"]]
        if sha(target.content.encode()) != endpoint["content_sha256"]:
            raise DomainError("VKS_REFERENCE_INDEX_INVALID", "目标正文摘要与当前引用索引不符", 409)
        previous = _history(
            service,
            references.reading,
            s,
            actor,
            pid,
            release,
            target,
            projected["basis_target_content_sha256"],
        )
        offset = _window(previous, target)
        return {
            "scope": _scope(analysis, release),
            "reference_id": projected["id"],
            "before": _excerpt(previous, offset) if previous else None,
            "after": _excerpt(target, offset),
            "truncated": bool(
                offset or len(target.content) > MAX_TEXT_CHARS or previous and len(previous.content) > MAX_TEXT_CHARS
            ),
        }
