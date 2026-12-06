"""Persist editor-owned graph proposals independently of published graphs."""

from sqlalchemy import JSON, Boolean, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, Identified, now


class GraphEvolutionProposal(Identified, Base):
    __tablename__ = "graph_evolution_proposal"
    __table_args__ = (
        Index("ix_graph_evolution_owner_scope", "project_id", "actor_id", "graph_key", "created_at", "id"),
    )
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"))
    actor_id: Mapped[str] = mapped_column(String(36))
    graph_key: Mapped[str] = mapped_column(String(96))
    draft: Mapped[dict] = mapped_column(JSON)
    base_evidence: Mapped[list] = mapped_column(JSON)
    base_release_id: Mapped[str] = mapped_column(String(36))
    applied: Mapped[list] = mapped_column(JSON, default=list)


class GraphBusinessIssue(Identified, Base):
    __tablename__ = "graph_business_issue"
    __table_args__ = (
        Index("ix_graph_business_issue_project_state", "project_id", "state", "created_at", "id"),
    )
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"))
    state: Mapped[str] = mapped_column(String(20))
    version: Mapped[int] = mapped_column(Integer)


class GraphBusinessIssueRevision(Base):
    __tablename__ = "graph_business_issue_revision"
    issue_id: Mapped[str] = mapped_column(ForeignKey("graph_business_issue.id"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[str] = mapped_column(String(40), default=now)
    actor_id: Mapped[str] = mapped_column(String(36))
    reason: Mapped[str] = mapped_column(String(300))
    content: Mapped[dict] = mapped_column(JSON)


class GraphEvolutionRun(Identified, Base):
    __tablename__ = "graph_evolution_run"
    __table_args__ = (
        Index("ix_graph_evolution_run_scope", "project_id", "actor_id", "created_at", "id"),
    )
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"))
    actor_id: Mapped[str] = mapped_column(String(36))
    job_id: Mapped[str] = mapped_column(ForeignKey("job.id"))
    scope_hash: Mapped[str] = mapped_column(String(64))
    scope: Mapped[dict] = mapped_column(JSON)


class GraphEvolutionChapter(Base):
    __tablename__ = "graph_evolution_chapter"
    __table_args__ = (
        Index("ix_graph_evolution_chapter_run_work", "run_id", "state", "section_id"),
        Index("ix_graph_evolution_chapter_reverse", "section_id", "section_revision_id", "run_id"),
    )
    run_id: Mapped[str] = mapped_column(ForeignKey("graph_evolution_run.id"), primary_key=True)
    section_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    section_revision_id: Mapped[str] = mapped_column(String(36))
    document_revision_id: Mapped[str] = mapped_column(String(36))
    body_sha256: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(24))
    fact_keys: Mapped[list] = mapped_column(JSON, default=list)
    prior_fact_keys: Mapped[list] = mapped_column(JSON, default=list)
    error_code: Mapped[str | None] = mapped_column(String(80))
    usage_id: Mapped[str | None] = mapped_column(String(36))


class GraphEvolutionExtraction(Base):
    __tablename__ = "graph_evolution_extraction"
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), primary_key=True)
    extraction_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    fact_keys: Mapped[list] = mapped_column(JSON)
    coverage: Mapped[int] = mapped_column(Integer)
    complete: Mapped[bool] = mapped_column(Boolean)


class GraphEvolutionFactRevision(Base):
    __tablename__ = "graph_fact_revision"
    __table_args__ = (Index("ix_graph_fact_revision_identity", "project_id", "fact_id"),)
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    fact_id: Mapped[str] = mapped_column(String(64))
    statement: Mapped[dict] = mapped_column(JSON)


class GraphEvolutionDecision(Base):
    __tablename__ = "graph_evolution_decision"
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    section_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    fact_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    fact_digest: Mapped[str] = mapped_column(String(64))
    decision: Mapped[dict] = mapped_column(JSON)


class GraphEvolutionModelFlight(Base):
    __tablename__ = "graph_evolution_model_flight"
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), primary_key=True)
    extraction_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("graph_evolution_run.id"))
    section_id: Mapped[str] = mapped_column(String(36))
    job_id: Mapped[str] = mapped_column(ForeignKey("job.id"))
    attempt: Mapped[int] = mapped_column(Integer)
    usage_id: Mapped[str] = mapped_column(String(36))
    sent: Mapped[bool] = mapped_column(Boolean, default=False)
    uncertain: Mapped[bool] = mapped_column(Boolean, default=False)


class GraphEvolutionFactTarget(Base):
    __tablename__ = "graph_fact_target"
    __table_args__ = (Index("ix_graph_fact_target_reverse", "project_id", "fact_id", "fact_digest"),)
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), primary_key=True)
    graph_revision_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    fact_digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    element_kind: Mapped[str] = mapped_column(String(24), primary_key=True)
    element_key: Mapped[str] = mapped_column(String(96), primary_key=True)
    field_path: Mapped[str] = mapped_column(String(80), primary_key=True)
    fact_id: Mapped[str] = mapped_column(String(64))
    graph_key: Mapped[str] = mapped_column(String(96))


class GraphEvolutionSchedule(Base):
    __tablename__ = "graph_evolution_schedule"
    __table_args__ = (Index("ix_graph_evolution_schedule_due", "mode", "next_check_at"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(36))
    mode: Mapped[str] = mapped_column(String(12))
    engine: Mapped[str] = mapped_column(String(12))
    generation: Mapped[int] = mapped_column(Integer)
    scope_ceiling: Mapped[list] = mapped_column(JSON)
    next_check_at: Mapped[str] = mapped_column(String(40))
    last_input_sha256: Mapped[str | None] = mapped_column(String(64))
    last_run_id: Mapped[str | None] = mapped_column(ForeignKey("graph_evolution_run.id"))
    status: Mapped[str] = mapped_column(String(24))


class GraphEvolutionEvent(Identified, Base):
    __tablename__ = "graph_evolution_event"
    __table_args__ = (Index("ix_graph_evolution_event_project", "project_id", "created_at", "id"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"))
    kind: Mapped[str] = mapped_column(String(48))


class GraphEvolutionEventDelivery(Base):
    __tablename__ = "graph_evolution_event_delivery"

    consumer: Mapped[str] = mapped_column(String(36), primary_key=True)
    event_id: Mapped[str] = mapped_column(ForeignKey("graph_evolution_event.id"), primary_key=True)
    run_id: Mapped[str | None] = mapped_column(ForeignKey("graph_evolution_run.id"))
    outcome: Mapped[str] = mapped_column(String(24))
    created_at: Mapped[str] = mapped_column(String(40), default=now)


class GraphOfflineReplay(Base):
    __tablename__ = "graph_offline_replay"
    __table_args__ = (
        Index("ix_graph_offline_replay_owner", "project_id", "actor_id", "updated_at", "operation_id"),
    )
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), primary_key=True)
    operation_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(36))
    graph_key: Mapped[str] = mapped_column(String(96))
    source_commit_id: Mapped[str] = mapped_column(String(36))
    selection_sha256: Mapped[str] = mapped_column(String(64))
    packet_sha256: Mapped[str] = mapped_column(String(64))
    packet: Mapped[dict | None] = mapped_column(JSON)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    local_commit_id: Mapped[str | None] = mapped_column(ForeignKey("project_commit.id"))
    updated_at: Mapped[str] = mapped_column(String(40), default=now)
