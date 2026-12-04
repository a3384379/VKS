"""Track verified restic snapshots independently from knowledge history."""

from alembic import op

from vks_api.versioning.models import BackupRecord

revision = "d84cd456fa789"
down_revision = "c73bc345ef678"
branch_labels = None
depends_on = None


def upgrade():
    BackupRecord.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    BackupRecord.__table__.drop(op.get_bind(), checkfirst=True)
