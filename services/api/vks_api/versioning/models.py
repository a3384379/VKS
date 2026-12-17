"""Persistent identities for published state and its content dependencies."""

from typing import ClassVar

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..models import Base, Identified

GRAPH_SOURCE_RELEASE_PREFIX = "graph-source-"


class ObjectEdge(Base):
    __tablename__ = "v5_object_edge"

    parent_hash: Mapped[str] = mapped_column(ForeignKey("v5_object_catalog.hash", ondelete="CASCADE"), primary_key=True)
    child_hash: Mapped[str] = mapped_column(ForeignKey("v5_object_catalog.hash"), primary_key=True, index=True)


class ObjectLinkSet(Base):
    __tablename__ = "v5_object_link_set"
    __table_args__ = (
        CheckConstraint("length(child_hashes) > 0 AND length(child_hashes) % 32 = 0", name="ck_v5_link_hashes"),
        {"sqlite_with_rowid": False},
    )

    parent_hash: Mapped[str] = mapped_column(
        ForeignKey("v5_object_catalog.hash", ondelete="CASCADE"), primary_key=True,
    )
    child_hashes: Mapped[bytes] = mapped_column(LargeBinary)


class ProjectCommit(Identified, Base):
    __tablename__ = "project_commit"
    __table_args__ = (
        UniqueConstraint("project_id", "sequence", name="uq_project_commit_sequence"),
        UniqueConstraint("project_id", "operation_id", name="uq_project_commit_operation"),
    )

    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"))
    analysis_set_id: Mapped[str] = mapped_column(ForeignKey("analysis_set.id"))
    sequence: Mapped[int] = mapped_column(Integer)
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("project_commit.id"))
    root_hash: Mapped[str] = mapped_column(String(64))
    operation_id: Mapped[str] = mapped_column(String(36))
    kind: Mapped[str] = mapped_column(String(96))
    actor_id: Mapped[str] = mapped_column(String(36))
    restore_source_id: Mapped[str | None] = mapped_column(ForeignKey("project_commit.id"))
    new_stored_bytes: Mapped[int | None] = mapped_column(BigInteger)


class ProjectHead(Base):
    __tablename__ = "v5_workspace_head"

    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), primary_key=True)
    head_commit_id: Mapped[str] = mapped_column(ForeignKey("project_commit.id"))
    workspace_generation: Mapped[int] = mapped_column(Integer)
    projection_generation: Mapped[int] = mapped_column(Integer)
    __mapper_args__: ClassVar[dict] = {"version_id_col": workspace_generation, "version_id_generator": False}


class CommitChange(Base):
    __tablename__ = "v5_commit_change"
    __table_args__ = (
        Index("ix_v5_change_history", "project_id", "stable_id", "sequence"),
        Index("ix_v5_change_project_commit", "project_id", "commit_id", "collection", "stable_id"),
    )

    commit_id: Mapped[str] = mapped_column(ForeignKey("project_commit.id"), primary_key=True)
    collection: Mapped[str] = mapped_column(String(64), primary_key=True)
    stable_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"))
    sequence: Mapped[int] = mapped_column(Integer)
    before_ref: Mapped[str | None] = mapped_column(String(64))
    after_ref: Mapped[str | None] = mapped_column(String(64))


class RetentionRoot(Base):
    __tablename__ = "v5_retention_root"

    kind: Mapped[str] = mapped_column(String(24), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    root_hash: Mapped[str] = mapped_column(ForeignKey("v5_object_catalog.hash"), index=True)
    expires_at: Mapped[str | None] = mapped_column(String(40), index=True)


class FrozenVersionView(Base):
    __tablename__ = "v5_frozen_view"

    release_id: Mapped[str] = mapped_column(ForeignKey("knowledge_release.id", ondelete="CASCADE"), primary_key=True)
    view_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    definition: Mapped[dict] = mapped_column(JSON)


class LegacyReleaseRoot(Base):
    __tablename__ = "v5_legacy_release_root"

    release_id: Mapped[str] = mapped_column(ForeignKey("knowledge_release.id"), primary_key=True)
    manifest_sha256: Mapped[str] = mapped_column(String(64))
    root_hash: Mapped[str] = mapped_column(ForeignKey("v5_object_catalog.hash"))
    graph_coverage: Mapped[str] = mapped_column(String(32))


class RestorePlan(Identified, Base):
    __tablename__ = "v5_restore_plan"

    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    actor_id: Mapped[str] = mapped_column(String(36))
    source_commit_id: Mapped[str] = mapped_column(ForeignKey("project_commit.id"))
    generation: Mapped[int] = mapped_column(Integer)
    scope_kind: Mapped[str] = mapped_column(String(20))
    target_id: Mapped[str | None] = mapped_column(String(160))
    fingerprint: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[str] = mapped_column(String(40), index=True)


class GraphSelection(Base):
    __tablename__ = "v5_graph_selection"

    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), primary_key=True)
    release_id: Mapped[str] = mapped_column(ForeignKey("knowledge_release.id"), primary_key=True)
    graph_key: Mapped[str] = mapped_column(String(96), primary_key=True)
    revision_id: Mapped[str] = mapped_column(String(36))
    payload_hash: Mapped[str] = mapped_column(ForeignKey("v5_object_catalog.hash"))


class StorageLease(Identified, Base):
    __tablename__ = "v5_storage_lease"

    kind: Mapped[str] = mapped_column(String(20))
    expires_at: Mapped[str] = mapped_column(String(40), index=True)


class StoragePlan(Identified, Base):
    __tablename__ = "v5_storage_plan"

    actor_id: Mapped[str] = mapped_column(String(36))
    project_id: Mapped[str | None] = mapped_column(ForeignKey("project.id"))
    kind: Mapped[str] = mapped_column(String(20))
    state: Mapped[str] = mapped_column(String(20), default="planned")
    expires_at: Mapped[str] = mapped_column(String(40), index=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSON)


class BackupRecord(Identified, Base):
    __tablename__ = "v5_backup_record"

    job_id: Mapped[str] = mapped_column(ForeignKey("job.id"), unique=True)
    instance_id: Mapped[str] = mapped_column(String(36))
    snapshot_id: Mapped[str] = mapped_column(String(64))
    manifest_sha256: Mapped[str] = mapped_column(String(64))
    database_kind: Mapped[str] = mapped_column(String(20))
    raw_bytes: Mapped[int] = mapped_column(BigInteger)
    added_bytes: Mapped[int] = mapped_column(BigInteger)
    object_count: Mapped[int] = mapped_column(Integer)


class BackupSchedule(Base):
    __tablename__ = "v5_backup_schedule"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"))
    actor_id: Mapped[str] = mapped_column(String(36))
    interval_hours: Mapped[int] = mapped_column(Integer)
    enabled: Mapped[bool] = mapped_column(Boolean)
    next_run_at: Mapped[str] = mapped_column(String(40))


class RevisionPayload(Base):
    __tablename__ = "v5_revision_payload"

    revision_id: Mapped[str] = mapped_column(ForeignKey("entity_revision.id"), primary_key=True)
    payload_hash: Mapped[str] = mapped_column(String(64))
    format_version: Mapped[int] = mapped_column(Integer, default=1)
