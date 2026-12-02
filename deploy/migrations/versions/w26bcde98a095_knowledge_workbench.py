"""Add versioned workbench configuration and durable maintenance inputs."""

import sqlalchemy as sa
from alembic import op

revision = "w26bcde98a095"
down_revision = "v15cda79e132"
branch_labels = None
depends_on = None


def upgrade():
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if "knowledge_property_schema" not in existing:
        op.create_table(
            "knowledge_property_schema",
            sa.Column("project_id", sa.String(36), sa.ForeignKey("project.id"), primary_key=True),
            sa.Column("schema_version", sa.Integer(), primary_key=True),
            sa.Column("definitions_json", sa.JSON(), nullable=False),
            sa.Column("sha256", sa.String(64), nullable=False),
            sa.Column("created_by", sa.String(36), nullable=False),
            sa.Column("created_at", sa.String(40), nullable=False),
        )
    if "knowledge_saved_view" not in existing:
        op.create_table(
            "knowledge_saved_view",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("created_at", sa.String(40), nullable=False),
            sa.Column("project_id", sa.String(36), sa.ForeignKey("project.id"), nullable=False),
            sa.Column("owner_id", sa.String(36), nullable=False),
            sa.Column("visibility", sa.String(20), nullable=False),
            sa.Column("row_version", sa.Integer(), nullable=False),
            sa.Column("name", sa.String(160), nullable=False),
            sa.Column("definition_json", sa.JSON(), nullable=False),
            sa.Column("updated_at", sa.String(40), nullable=False),
            sa.Column("archived", sa.Boolean(), nullable=False),
        )
        op.create_index("ix_knowledge_saved_view_project", "knowledge_saved_view", ["project_id", "archived", "id"])
    if "knowledge_evidence_pack" not in existing:
        op.create_table(
            "knowledge_evidence_pack",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("created_at", sa.String(40), nullable=False),
            sa.Column("project_id", sa.String(36), sa.ForeignKey("project.id"), nullable=False),
            sa.Column("actor_id", sa.String(36), nullable=False),
            sa.Column("fingerprint", sa.String(64), nullable=False),
            sa.Column("object_key", sa.String(64), nullable=False),
        )
        op.create_index("ix_knowledge_evidence_pack_project_id", "knowledge_evidence_pack", ["project_id"])
    if "document_change_set" not in existing:
        op.create_table(
            "document_change_set",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("created_at", sa.String(40), nullable=False),
            sa.Column("project_id", sa.String(36), sa.ForeignKey("project.id"), nullable=False),
            sa.Column("analysis_set_id", sa.String(36), sa.ForeignKey("analysis_set.id"), nullable=False),
            sa.Column("actor_id", sa.String(36), nullable=False),
            sa.Column("plan_json", sa.JSON(), nullable=False),
            sa.Column("execution_json", sa.JSON(), nullable=False),
        )
        for column in ("project_id", "analysis_set_id"):
            op.create_index(f"ix_document_change_set_{column}", "document_change_set", [column])
    if "knowledge_origin_event" not in existing:
        op.create_table(
            "knowledge_origin_event",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("created_at", sa.String(40), nullable=False),
            sa.Column("project_id", sa.String(36), sa.ForeignKey("project.id"), nullable=False),
            sa.Column("analysis_set_id", sa.String(36), sa.ForeignKey("analysis_set.id"), nullable=False),
            sa.Column("actor_id", sa.String(36), nullable=False),
            sa.Column("kind", sa.String(48), nullable=False),
            sa.Column("input_sha256", sa.String(64), nullable=False),
            sa.Column("inputs_json", sa.JSON(), nullable=False),
            sa.Column("processed", sa.Boolean(), nullable=False),
        )
        op.create_index("ix_knowledge_origin_pending", "knowledge_origin_event", ["processed", "created_at", "id"])


def downgrade():
    for table in (
        "knowledge_origin_event",
        "document_change_set",
        "knowledge_evidence_pack",
        "knowledge_saved_view",
        "knowledge_property_schema",
    ):
        op.drop_table(table)
