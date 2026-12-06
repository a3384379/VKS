"""Stage verified graph replay packets independently of active graph selections."""

from alembic import op
from sqlalchemy import select
from vks_api.graph_evolution_models import GraphOfflineReplay

revision = "ac72678bc012"
down_revision = "ab61567gb901"
branch_labels = None
depends_on = None


def upgrade():
    GraphOfflineReplay.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    table = GraphOfflineReplay.__table__
    bind = op.get_bind()
    if bind.execute(select(1).select_from(table).limit(1)).first():
        raise RuntimeError("Graph replay receipts exist. Retain this table for application rollback.")
    table.drop(bind, checkfirst=True)
