"""Classify read-only checks without changing the original request or its origin."""

import sqlalchemy as sa
from alembic import op

revision = "b016038fe456"
down_revision = "af05927ed345"
branch_labels = None
depends_on = None

TABLES = ("integration_client", "integration_request")
INDEX = "ix_integration_request_checks"


def upgrade():
    bind = op.get_bind()
    for table in TABLES:
        if "check_kind" not in {c["name"] for c in sa.inspect(bind).get_columns(table)}:
            op.add_column(table, sa.Column("check_kind", sa.String(16), nullable=True))
    if INDEX not in {i["name"] for i in sa.inspect(bind).get_indexes("integration_request")}:
        predicate = sa.text("check_kind IS NOT NULL")
        op.create_index(INDEX, "integration_request", ["project_id", "created_at"],
                        postgresql_where=predicate, sqlite_where=predicate)


def downgrade():
    bind = op.get_bind()
    for table in TABLES:
        if bind.execute(sa.text(f"SELECT 1 FROM {table} WHERE check_kind IS NOT NULL LIMIT 1")).first():
            raise RuntimeError("Keep the additive columns while request labels or client defaults exist.")
    op.drop_index(INDEX, table_name="integration_request")
    for table in TABLES:
        op.drop_column(table, "check_kind")
