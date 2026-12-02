"""Persistent maintenance configuration and restart-safe job checkpoints."""

from typing import ClassVar

from sqlalchemy import JSON, Boolean, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, Identified, now


class KnowledgeMaintenanceRule(Identified, Base):
    __tablename__ = "knowledge_maintenance_rule"
    __table_args__ = (Index("ix_maintenance_rule_project", "project_id", "enabled", "trigger"),)
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"))
    owner_id: Mapped[str] = mapped_column(String(36))
    trigger: Mapped[str] = mapped_column(String(48))
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    row_version: Mapped[int] = mapped_column(Integer, default=1)
    definition_json: Mapped[dict] = mapped_column(JSON)
    scope_ceiling: Mapped[list] = mapped_column(JSON)
    updated_at: Mapped[str] = mapped_column(String(40), default=now)
    __mapper_args__: ClassVar[dict] = {"version_id_col": row_version}


class KnowledgeMaintenanceRun(Identified, Base):
    __tablename__ = "knowledge_maintenance_run"
    __table_args__ = (
        UniqueConstraint("rule_id", "rule_version", "input_sha256", name="uq_maintenance_run_input"),
        Index("ix_maintenance_run_project", "project_id", "created_at"),
        Index("ix_maintenance_run_event", "root_event_id"),
    )
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"))
    owner_id: Mapped[str] = mapped_column(String(36))
    analysis_set_id: Mapped[str] = mapped_column(ForeignKey("analysis_set.id"))
    rule_id: Mapped[str] = mapped_column(ForeignKey("knowledge_maintenance_rule.id"))
    rule_version: Mapped[int] = mapped_column(Integer)
    root_event_id: Mapped[str] = mapped_column(ForeignKey("knowledge_origin_event.id"))
    event_id: Mapped[str] = mapped_column(ForeignKey("knowledge_origin_event.id"))
    parent_run_id: Mapped[str | None] = mapped_column(ForeignKey("knowledge_maintenance_run.id"), nullable=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("job.id"), unique=True)
    input_sha256: Mapped[str] = mapped_column(String(64))
    round: Mapped[int] = mapped_column(Integer)
    checkpoint_json: Mapped[dict] = mapped_column(JSON, default=dict)
