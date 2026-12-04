"""Allow state-root releases while preserving old manifest bytes."""

import sqlalchemy as sa
from alembic import op

from vks_api.models import RELEASE_FORMAT_CHECK

revision = "z50ef012bc345"
down_revision = "y49def01ab234"
branch_labels = None
depends_on = None


def upgrade():
    if "storage_format" in {row["name"] for row in sa.inspect(op.get_bind()).get_columns("knowledge_release")}:
        return
    with op.batch_alter_table("knowledge_release") as batch:
        batch.alter_column("analysis_set_id", existing_type=sa.String(36), nullable=True)
        batch.alter_column("manifest_json", existing_type=sa.JSON(), nullable=True)
        batch.alter_column("manifest_sha256", existing_type=sa.String(64), nullable=True)
        batch.add_column(sa.Column("storage_format", sa.String(20), server_default="legacy_manifest", nullable=False))
        batch.add_column(sa.Column("commit_id", sa.String(36)))
        batch.add_column(sa.Column("root_hash", sa.String(64)))
        batch.create_foreign_key("fk_release_commit", "project_commit", ["commit_id"], ["id"])
        batch.create_index("ix_knowledge_release_commit_id", ["commit_id"])
        batch.create_check_constraint("ck_knowledge_release_format", RELEASE_FORMAT_CHECK)


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT 1 FROM knowledge_release WHERE storage_format='state_root' LIMIT 1")):
        raise RuntimeError("State-root releases require a verified pre-upgrade instance for rollback")
    with op.batch_alter_table("knowledge_release") as batch:
        batch.drop_constraint("ck_knowledge_release_format", type_="check")
        batch.drop_index("ix_knowledge_release_commit_id")
        batch.drop_constraint("fk_release_commit", type_="foreignkey")
        batch.drop_column("root_hash")
        batch.drop_column("commit_id")
        batch.drop_column("storage_format")
        batch.alter_column("analysis_set_id", existing_type=sa.String(36), nullable=False)
        batch.alter_column("manifest_json", existing_type=sa.JSON(), nullable=False)
        batch.alter_column("manifest_sha256", existing_type=sa.String(64), nullable=False)
