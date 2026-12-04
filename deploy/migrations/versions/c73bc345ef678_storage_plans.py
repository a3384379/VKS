"""Record storage protection windows and explicit plans."""

import sqlalchemy as sa
from alembic import op

from vks_api.versioning.models import StorageLease, StoragePlan

revision = "c73bc345ef678"
down_revision = "b62ab234de567"
branch_labels = None
depends_on = None


def upgrade():
    if "quarantined_at" not in {row["name"] for row in sa.inspect(op.get_bind()).get_columns("v5_object_catalog")}:
        op.add_column("v5_object_catalog", sa.Column("quarantined_at", sa.String(40)))
    StorageLease.__table__.create(op.get_bind(), checkfirst=True)
    StoragePlan.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    StoragePlan.__table__.drop(op.get_bind(), checkfirst=True)
    StorageLease.__table__.drop(op.get_bind(), checkfirst=True)
    op.drop_column("v5_object_catalog", "quarantined_at")
