"""Count diagram declarations from the exact Markdown offered by a reader."""

import logging
import re
from functools import lru_cache
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED

from markdown_it import MarkdownIt
from sqlalchemy import CheckConstraint, ForeignKey, select
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, Revision

_DIAGRAM_LANGUAGES = frozenset({"mermaid", "mmd", "plantuml", "puml", "uml"})
_DIAGRAM_HINT = re.compile(r"\b(?:mermaid|mmd|plantuml|puml|uml)\b", re.IGNORECASE)
_MARKDOWN = MarkdownIt("commonmark")
_COUNTER_VERSION = 1
LOG = logging.getLogger(__name__)


class DocumentDiagramCount(Base):
    __tablename__ = "document_diagram_count"
    __table_args__ = (CheckConstraint("diagram_count >= 0", name="ck_document_diagram_count_nonnegative"),)

    revision_id: Mapped[str] = mapped_column(ForeignKey("entity_revision.id", ondelete="CASCADE"), primary_key=True)
    counter_version: Mapped[int] = mapped_column(primary_key=True)
    diagram_count: Mapped[int]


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


def record_document_count(s, revision_id, markdown):
    s.add(DocumentDiagramCount(
        revision_id=revision_id, counter_version=_COUNTER_VERSION, diagram_count=count_diagrams(markdown),
    ))


def _insert_missing_counts(connection, counts):
    from .reading import chunks

    postgres = connection.dialect.name == "postgresql"
    if postgres:
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert

    for batch in chunks(counts):
        query = select(Revision.id).where(Revision.id.in_(batch))
        live = list(connection.scalars(query.with_for_update(read=True, key_share=True) if postgres else query))
        if live:
            connection.execute(insert(DocumentDiagramCount).values([
                {"revision_id": rid, "counter_version": _COUNTER_VERSION, "diagram_count": counts[rid]}
                for rid in live
            ]).on_conflict_do_nothing())


def remember_document_counts(service, counts):
    from .service import DomainError

    if not counts or not service.lock.acquire(blocking=False):
        return
    try:
        service._check_data_volume()
        # These rows are derived from immutable revisions. Persist them in a
        # separate optional transaction with its own lock wait policy.
        with service.engine.connect() as connection:
            busy_timeout = None
            try:
                with connection.begin():
                    if connection.dialect.name == "sqlite":
                        busy_timeout = connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
                        connection.exec_driver_sql("PRAGMA busy_timeout = 0")
                        connection.exec_driver_sql("BEGIN IMMEDIATE")
                    else:
                        connection.exec_driver_sql("SET LOCAL lock_timeout = '1ms'")
                    _insert_missing_counts(connection, counts)
            finally:
                if busy_timeout is not None and not connection.invalidated:
                    try:
                        connection.exec_driver_sql(f"PRAGMA busy_timeout = {busy_timeout:d}")
                    except SQLAlchemyError:
                        connection.invalidate()
                        raise
    except DomainError as error:
        if error.code not in {"VKS_STORAGE_FULL", "VKS_STORAGE_UNAVAILABLE", "VKS_STATE_CONFLICT"}:
            raise
        LOG.warning("Unable to persist document diagram counts", exc_info=True)
    except SQLAlchemyError as error:
        original = error.orig if isinstance(error, DBAPIError) else None
        sqlite_code = getattr(original, "sqlite_errorcode", 0) or 0
        if sqlite_code & 0xFF not in {SQLITE_BUSY, SQLITE_LOCKED} and getattr(original, "sqlstate", None) != "55P03":
            LOG.warning("Unable to persist document diagram counts", exc_info=True)
    finally:
        service.lock.release()


def document_diagram_total(s, documents, visible_chapters):
    from .document_projection import readable_document
    from .documents import DocumentService
    from .reading import ReadingService, chunks
    from .service import DomainError

    complete, partial = [], []
    for entity, revision in documents:
        try:
            if "section_revision_ids" in revision.metadata_json:
                ids, _ = DocumentService._membership_mapping(entity, revision)
                # The catalogue already proves selection, visibility and chapter
                # ownership. Two visible revisions cannot share a section identity.
                member = (revision.artifact_id, entity.stable_key)
                visible_ids = {
                    rid for rid in ids if rid in visible_chapters and visible_chapters[rid][1:] == member
                }
                if not visible_ids:
                    continue
                if len(visible_ids) == len(ids):
                    complete.append(revision)
                    continue
            else:
                visible_ids = visible_chapters
            sections = DocumentService._sections(s, entity, revision)
        except DomainError as error:
            if error.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
                raise
            continue
        if sections and all(row.id in visible_ids for row in sections):
            complete.append(revision)
        else:
            partial.append((revision, sections, visible_ids))

    totals = {}
    for batch in chunks(row.id for row in complete):
        totals.update(s.execute(
            select(DocumentDiagramCount.revision_id, DocumentDiagramCount.diagram_count).where(
                DocumentDiagramCount.revision_id.in_(batch), DocumentDiagramCount.counter_version == _COUNTER_VERSION
            )
        ).tuples().all())
    missing = [row for row in complete if row.id not in totals]
    reading = ReadingService(None)
    reading.preload_document_bodies(s, missing)
    reading.preload_document_bodies(s, [
        chapter for _, chapters, visible in partial for chapter in chapters if chapter.id in visible
    ])
    backfill = {}
    try:
        for row in missing:
            backfill[row.id] = count_diagrams(row.content)
        partial_count = sum(
            count_diagrams(readable_document(row, chapters, visible)["content"])
            for row, chapters, visible in partial
        )
    except (OSError, UnicodeError):
        LOG.warning("Unable to read content for document diagram totals", exc_info=True)
        return None, backfill
    return sum(totals.values()) + sum(backfill.values()) + partial_count, backfill
