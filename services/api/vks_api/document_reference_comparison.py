"""Read verified prior and current document-reference text within current grants."""

from sqlalchemy import func, or_, select, true
from sqlalchemy.orm import load_only

from .document_references import DocumentReferenceService, _index_data, _scope, _visible_endpoints, _visible_reference
from .documents import DocumentService
from .materials import MaterialTrash
from .models import DocumentReferenceIndex, Entity, Release, Revision, Selection
from .service import DomainError, sha

MAX_TEXT_CHARS = 12000


def _can_read_text(service, s, actor, pid, revision, choices):
    if not service._visible_revision(s, actor, pid, revision):
        return False
    entity = s.get(Entity, revision.entity_id)
    if entity.type != "document":
        return True
    try:
        chapters = DocumentService._sections(s, entity, revision)
    except DomainError as exc:
        if exc.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
            raise
        return False
    return bool(chapters) and all(
        (choices is None or choices.get(row.entity_id) == row.id) and service._visible_revision(s, actor, pid, row)
        for row in chapters
    )


def _history(service, reader, s, actor, pid, release, target, basis):
    criteria = (
        Revision.project_id == pid,
        Revision.entity_id == target.entity_id,
        or_(Revision.semantic_content_sha256 == basis, Revision.semantic_content_sha256 == ""),
    )
    if not release:
        if not service._can(s, actor, pid, "knowledge:edit"):
            return None
        revisions = select(Revision).where(*criteria).order_by(Revision.created_at.desc(), Revision.id.desc())
        for row in s.scalars(revisions.execution_options(yield_per=32)):
            if _can_read_text(service, s, actor, pid, row, None) and sha(row.content.encode()) == basis:
                return row
        return None
    trashed = (
        select(MaterialTrash.target_id)
        .where(
            MaterialTrash.project_id == pid,
            MaterialTrash.target_id == Release.id,
            MaterialTrash.kind.in_(("version", "purged_version")),
        )
        .exists()
    )
    catalog = service._release_catalog(pid).where(Release.created_at <= release.created_at, ~trashed)
    catalog = catalog.options(load_only(Release.id, Release.project_id, Release.analysis_set_id, Release.manifest_sha256))

    def candidate_versions():
        # The normal selection table narrows the common case without reading
        # each manifest. The verified manifest always authorizes the result.
        yield (
            catalog.join(Selection, Selection.analysis_set_id == Release.analysis_set_id)
            .join(Revision, Revision.id == Selection.entity_revision_id)
            .where(Selection.entity_id == target.entity_id, *criteria)
        )
        # Older frozen selections remain readable after their live map drifts
        # or disappears. Match the stored membership before loading a manifest.
        if s.scalar(select(Revision.id).where(*criteria).limit(1)) is None:
            return
        if s.bind.dialect.name == "postgresql":
            members = func.json_array_elements(Release.manifest_json["selections"]).table_valued("value")
            revision_id = members.c.value.op("->>")("entity_revision_id")
        else:
            members = func.json_each(Release.manifest_json, "$.selections").table_valued("value")
            revision_id = func.json_extract(members.c.value, "$.entity_revision_id")
        yield catalog.join_from(Release, members, true()).join(Revision, Revision.id == revision_id).where(*criteria)

    for query in candidate_versions():
        for saved, row in s.execute(query.add_columns(Revision).execution_options(yield_per=32)):
            choices = reader.index(s, saved).selections
            if choices.get(row.entity_id) != row.id or not _can_read_text(service, s, actor, pid, row, choices):
                continue
            if sha(row.content.encode()) == basis:
                return row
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
        docs, choices = references._documents(s, actor, pid, analysis, release, [form["document_id"]])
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
        if not _can_read_text(service, s, actor, pid, target, choices):
            raise DomainError("VKS_TARGET_UNAVAILABLE", "当前范围没有完整可读取的目标原文", 404)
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
