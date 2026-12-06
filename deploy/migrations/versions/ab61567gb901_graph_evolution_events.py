"""Keep graph scheduling and its event receipts independent of other consumers."""

from alembic import op
from sqlalchemy import select
from vks_api.graph_evolution_models import GraphEvolutionEvent, GraphEvolutionEventDelivery, GraphEvolutionSchedule

revision = "ab61567gb901"
down_revision = "aa50456fa890"
branch_labels = None
depends_on = None

TABLES = (GraphEvolutionSchedule.__table__, GraphEvolutionEvent.__table__, GraphEvolutionEventDelivery.__table__)


def upgrade():
    for table in TABLES:
        table.create(op.get_bind(), checkfirst=True)


def downgrade():
    bind = op.get_bind()
    if any(bind.execute(select(1).select_from(table).limit(1)).first() for table in TABLES):
        raise RuntimeError("Graph schedule and delivery history exists. Retain these tables for application rollback.")
    for table in reversed(TABLES):
        table.drop(bind, checkfirst=True)
