"""Allow a migrated instance to preserve identities and share legacy payloads."""

import sqlalchemy as sa
from alembic import op

from vks_api.versioning.migration import EXTERNAL_TEXT_COLUMNS, add_external_text_columns
from vks_api.versioning.models import LegacyReleaseRoot

revision = "h28ab890de123"
down_revision = "g17fa789cd012"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    add_external_text_columns(connection)
    LegacyReleaseRoot.__table__.create(connection, checkfirst=True)


def downgrade():
    connection = op.get_bind()
    if connection.scalar(sa.text("SELECT 1 FROM v5_legacy_release_root LIMIT 1")):
        raise RuntimeError("Migrated instances require a verified pre-upgrade backup for rollback")
    for table, columns in EXTERNAL_TEXT_COLUMNS.items():
        for column in columns:
            if connection.scalar(sa.text(f"SELECT 1 FROM {table} WHERE {column} IS NOT NULL LIMIT 1")):
                raise RuntimeError("External payloads require a verified pre-upgrade backup for rollback")
    op.drop_table(LegacyReleaseRoot.__tablename__)
    for table, columns in EXTERNAL_TEXT_COLUMNS.items():
        for column in columns:
            op.drop_column(table, column)
