"""Persist generation-bound restore plans."""

from alembic import op

from vks_api.versioning.models import RestorePlan

revision = "a51fa123cd456"
down_revision = "z50ef012bc345"
branch_labels = None
depends_on = None


def upgrade():
    RestorePlan.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    RestorePlan.__table__.drop(op.get_bind(), checkfirst=True)
