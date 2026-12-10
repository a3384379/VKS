"""Keep target information for independently recorded synchronization failures."""

import sqlalchemy as sa
from alembic import op

revision = "b83f234de678"
down_revision = "a72f123cd567"
branch_labels = None
depends_on = None

TABLE = "integration_sync_operation"
COLUMN = "write_target"


def upgrade():
    if COLUMN not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}:
        op.add_column(TABLE, sa.Column(COLUMN, sa.JSON(), nullable=True))


def downgrade():
    table = sa.table(TABLE, sa.column(COLUMN))
    if op.get_bind().execute(sa.select(1).select_from(table).where(table.c.write_target.is_not(None)).limit(1)).first():
        raise RuntimeError("Sync operation target information exists. Retain this schema when rolling back the application.")
    op.drop_column(TABLE, COLUMN)
