"""Track business graph revisions as exact content addresses."""

from alembic import op

from vks_api.versioning.models import GraphSelection

revision = "b62ab234de567"
down_revision = "a51fa123cd456"
branch_labels = None
depends_on = None


def upgrade():
    GraphSelection.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    if op.get_bind().exec_driver_sql("SELECT 1 FROM v5_graph_selection LIMIT 1").first():
        raise RuntimeError("Stored graph revisions require a verified pre-upgrade instance for rollback")
    GraphSelection.__table__.drop(op.get_bind(), checkfirst=True)
