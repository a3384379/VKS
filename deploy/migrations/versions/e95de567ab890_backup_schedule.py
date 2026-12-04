"""Allow explicitly configured scheduled backup jobs."""

from alembic import op

from vks_api.versioning.models import BackupSchedule

revision = "e95de567ab890"
down_revision = "d84cd456fa789"
branch_labels = None
depends_on = None


def upgrade():
    BackupSchedule.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    BackupSchedule.__table__.drop(op.get_bind(), checkfirst=True)
