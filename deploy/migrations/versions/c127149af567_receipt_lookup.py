"""Narrow graph receipt lookup before reading the artifact metadata."""

import sqlalchemy as sa
from alembic import op

revision = "c127149af567"
down_revision = "b016038fe456"
branch_labels = None
depends_on = None

INDEX = "ix_artifact_project_kind_snapshot"


def upgrade():
    if INDEX not in {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("artifact")}:
        op.create_index(INDEX, "artifact", ["project_id", "kind", "snapshot_id"])
        op.execute(sa.text("ANALYZE artifact"))


def downgrade():
    op.drop_index(INDEX, table_name="artifact")
