"""Operational metadata. These rows are independent of the content version tree."""

from sqlalchemy import JSON, ForeignKey, ForeignKeyConstraint, Index, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, Identified, now


class ExternalClient(Identified, Base):
    __tablename__ = "integration_client"
    __table_args__ = (UniqueConstraint("project_id", "id"),)
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    label: Mapped[str] = mapped_column(String(100))
    check_kind: Mapped[str | None] = mapped_column(String(16))
    created_by: Mapped[str] = mapped_column(String(36))
    disabled: Mapped[bool] = mapped_column(default=False)
    row_version: Mapped[int] = mapped_column(default=1)


class ClientBinding(Base):
    __tablename__ = "integration_client_binding"
    __table_args__ = (ForeignKeyConstraint(["project_id", "client_id"], ["integration_client.project_id", "integration_client.id"]),)
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), primary_key=True)
    identity_ref: Mapped[str] = mapped_column(String(48), primary_key=True)
    client_id: Mapped[str] = mapped_column(String(36))
    inactive: Mapped[bool] = mapped_column(default=False)
    active_from: Mapped[str] = mapped_column(String(40), default=now)
    inactive_at: Mapped[str | None] = mapped_column(String(40))


class SyncSession(Identified, Base):
    __tablename__ = "integration_sync"
    __table_args__ = (
        UniqueConstraint("project_id", "id"),
        ForeignKeyConstraint(["project_id", "client_id"], ["integration_client.project_id", "integration_client.id"]),
        Index("ix_integration_sync_project_time", "project_id", "created_at", "id"),
        Index("ix_integration_sync_closing", "state", "close_requested_at", "id"),
    )
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"))
    client_id: Mapped[str] = mapped_column(String(36))
    identity_ref: Mapped[str] = mapped_column(String(48))
    client_label: Mapped[str] = mapped_column(String(100))
    title: Mapped[str] = mapped_column(String(160))
    state: Mapped[str] = mapped_column(String(20), default="active")
    last_activity_at: Mapped[str] = mapped_column(String(40), default=now)
    close_requested_at: Mapped[str | None] = mapped_column(String(40))
    closed_at: Mapped[str | None] = mapped_column(String(40))
    completion_key: Mapped[str | None] = mapped_column(String(90))
    outcome: Mapped[str | None] = mapped_column(String(20))
    row_version: Mapped[int] = mapped_column(default=1)


class SyncEvent(Identified, Base):
    __tablename__ = "integration_sync_event"
    __table_args__ = (
        ForeignKeyConstraint(["project_id", "sync_id"], ["integration_sync.project_id", "integration_sync.id"]),
        UniqueConstraint("sync_id", "event_key"),
        Index("ix_integration_event_sequence", "sync_id", "sequence"),
    )
    project_id: Mapped[str] = mapped_column(String(36))
    sync_id: Mapped[str] = mapped_column(String(36))
    event_key: Mapped[str] = mapped_column(String(90))
    phase: Mapped[str] = mapped_column(String(160))
    sequence: Mapped[int]
    done: Mapped[int | None]
    total: Mapped[int | None]


class SyncOperation(Base):
    __tablename__ = "integration_sync_operation"
    __table_args__ = (
        ForeignKeyConstraint(["project_id", "sync_id"], ["integration_sync.project_id", "integration_sync.id"]),
        Index("ix_integration_operation_state", "sync_id", "state", "required"),
    )
    sync_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    operation_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(36))
    scope: Mapped[str] = mapped_column(String(64))
    write_target: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    required: Mapped[bool]
    state: Mapped[str] = mapped_column(String(12))
    error_code: Mapped[str | None] = mapped_column(String(64))
    request_id: Mapped[str] = mapped_column(String(36))
    call_id: Mapped[str] = mapped_column(String(36))
    updated_at: Mapped[str] = mapped_column(String(40), default=now)


class OperationLink(Identified, Base):
    __tablename__ = "integration_operation_link"
    __table_args__ = (
        ForeignKeyConstraint(["project_id", "sync_id"], ["integration_sync.project_id", "integration_sync.id"]),
        UniqueConstraint("sync_id", "target_kind", "target_id", "role"),
        Index("ix_integration_link_request", "project_id", "request_id"),
        Index("ix_integration_link_target", "project_id", "target_kind", "target_id"),
    )
    project_id: Mapped[str] = mapped_column(String(36))
    sync_id: Mapped[str] = mapped_column(String(36))
    request_id: Mapped[str] = mapped_column(String(36))
    call_id: Mapped[str] = mapped_column(String(36))
    target_kind: Mapped[str] = mapped_column(String(20))
    target_id: Mapped[str] = mapped_column(String(96))
    stable_id: Mapped[str | None] = mapped_column(String(160))
    scope_id: Mapped[str | None] = mapped_column(String(36))
    digest: Mapped[str | None] = mapped_column(String(64))
    role: Mapped[str] = mapped_column(String(24))


class AccessRequest(Identified, Base):
    __tablename__ = "integration_request"
    __table_args__ = (
        ForeignKeyConstraint(["project_id", "client_id"], ["integration_client.project_id", "integration_client.id"]),
        ForeignKeyConstraint(["project_id", "sync_id"], ["integration_sync.project_id", "integration_sync.id"]),
        Index("ix_integration_request_project_time", "project_id", "created_at", "id"),
        Index(
            "ix_integration_request_checks", "project_id", "created_at",
            sqlite_where=text("check_kind IS NOT NULL"), postgresql_where=text("check_kind IS NOT NULL"),
        ),
        Index("ix_integration_request_retention", "created_at", "id"),
        Index("ix_integration_request_client_time", "project_id", "client_id", "created_at", "id"),
        Index("ix_integration_request_parent", "project_id", "parent_id"),
        Index(
            "ix_integration_request_sync_time", "project_id", "sync_id", "parent_id", "created_at", "id",
            sqlite_where=text("sync_id IS NOT NULL"), postgresql_where=text("sync_id IS NOT NULL"),
        ),
    )
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"))
    client_id: Mapped[str | None] = mapped_column(String(36))
    sync_id: Mapped[str | None] = mapped_column(String(36))
    parent_id: Mapped[str | None] = mapped_column(String(36))
    origin: Mapped[str] = mapped_column(String(16))
    check_kind: Mapped[str | None] = mapped_column(String(16))
    operation: Mapped[str] = mapped_column(String(180))
    duration_ms: Mapped[int]
    state: Mapped[str] = mapped_column(String(20))
    http_status: Mapped[int | None]
    error_code: Mapped[str | None] = mapped_column(String(64))


class GraphPreviewCheckpoint(Base):
    __tablename__ = "graph_preview_checkpoint"
    job_id: Mapped[str] = mapped_column(ForeignKey("job.id"), primary_key=True)
    proposal: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[str] = mapped_column(String(40), default=now)


class AccessHour(Base):
    __tablename__ = "integration_access_hour"
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), primary_key=True)
    hour: Mapped[str] = mapped_column(String(13), primary_key=True)
    origin: Mapped[str] = mapped_column(String(16), primary_key=True)
    state: Mapped[str] = mapped_column(String(20), primary_key=True)
    attempts: Mapped[int]
