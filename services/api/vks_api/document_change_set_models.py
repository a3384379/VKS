"""Persistent immutable change plans and their resumable execution receipts."""

from sqlalchemy import JSON, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, Identified


class DocumentChangeSet(Identified, Base):
    __tablename__ = "document_change_set"

    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    analysis_set_id: Mapped[str] = mapped_column(ForeignKey("analysis_set.id"), index=True)
    actor_id: Mapped[str] = mapped_column(String(36))
    plan_json: Mapped[dict] = mapped_column(JSON)
    execution_json: Mapped[dict] = mapped_column(JSON, default=dict)
