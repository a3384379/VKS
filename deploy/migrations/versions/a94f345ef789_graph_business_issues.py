"""Separate business issue histories from graph revisions and material gaps."""

from alembic import op
from sqlalchemy import select
from vks_api.graph_evolution_models import GraphBusinessIssue, GraphBusinessIssueRevision

revision = "a94f345ef789"
down_revision = "a83f234de678"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    GraphBusinessIssue.__table__.create(bind, checkfirst=True)
    GraphBusinessIssueRevision.__table__.create(bind, checkfirst=True)


def downgrade():
    bind = op.get_bind()
    if bind.execute(select(1).select_from(GraphBusinessIssue.__table__).limit(1)).first():
        raise RuntimeError("Graph business issues exist. Retain their history when rolling back the application.")
    GraphBusinessIssueRevision.__table__.drop(bind, checkfirst=True)
    GraphBusinessIssue.__table__.drop(bind, checkfirst=True)
