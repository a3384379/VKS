"""Durable chapter scans, fact revisions and reviewed graph mappings."""

from alembic import op
from sqlalchemy import select
from vks_api.graph_evolution_models import (
    GraphEvolutionChapter,
    GraphEvolutionDecision,
    GraphEvolutionExtraction,
    GraphEvolutionFactRevision,
    GraphEvolutionFactTarget,
    GraphEvolutionModelFlight,
    GraphEvolutionRun,
)

revision = "aa50456fa890"
down_revision = "a94f345ef789"
branch_labels = None
depends_on = None

TABLES = (
    GraphEvolutionRun.__table__, GraphEvolutionChapter.__table__, GraphEvolutionFactRevision.__table__,
    GraphEvolutionExtraction.__table__, GraphEvolutionDecision.__table__, GraphEvolutionModelFlight.__table__, GraphEvolutionFactTarget.__table__,
)


def upgrade():
    bind = op.get_bind()
    for table in TABLES:
        table.create(bind, checkfirst=True)


def downgrade():
    bind = op.get_bind()
    if any(bind.execute(select(1).select_from(table).limit(1)).first() for table in TABLES):
        raise RuntimeError("Graph analysis history exists. Retain these tables when rolling back the application.")
    for table in reversed(TABLES):
        table.drop(bind, checkfirst=True)
