"""Precalculate diagram totals for immutable document revisions."""

from alembic import op
from vks_api.diagram_statistics import DocumentDiagramCount

revision = "af05927ed345"
down_revision = "ae94816dc234"
branch_labels = None
depends_on = None


def upgrade():
    DocumentDiagramCount.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    DocumentDiagramCount.__table__.drop(op.get_bind(), checkfirst=True)
