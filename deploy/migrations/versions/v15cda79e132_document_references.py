"""Add rebuildable document-reference projections."""

import sqlalchemy as sa
from alembic import op

revision = "v15cda79e132"
down_revision = "u04bfc68d021"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    existing = sa.inspect(connection).get_table_names()
    if "document_reference_generation" not in existing:
        op.create_table(
            "document_reference_generation",
            sa.Column("analysis_set_id", sa.String(36), sa.ForeignKey("analysis_set.id"), primary_key=True),
            sa.Column("project_id", sa.String(36), sa.ForeignKey("project.id"), nullable=False),
            sa.Column("scope_fingerprint", sa.String(64), nullable=False),
            sa.Column("generation", sa.String(64), nullable=False),
            sa.Column("index_state", sa.String(20), nullable=False),
            sa.Column("generated_at", sa.String(40), nullable=False),
            sa.Column("warnings", sa.JSON(), nullable=False),
            sa.Column("inputs", sa.JSON(), nullable=False),
            sa.Column("reference_count", sa.Integer(), nullable=False),
        )
    if "document_reference_index" not in existing:
        op.create_table(
            "document_reference_index",
            sa.Column("analysis_set_id", sa.String(36), sa.ForeignKey("analysis_set.id"), primary_key=True),
            sa.Column("reference_id", sa.String(128), primary_key=True),
            sa.Column("project_id", sa.String(36), sa.ForeignKey("project.id"), nullable=False),
            sa.Column("source_document_id", sa.String(36), sa.ForeignKey("entity.id"), nullable=False),
            sa.Column(
                "source_document_revision_id", sa.String(36), sa.ForeignKey("entity_revision.id"), nullable=False
            ),
            sa.Column("source_section_revision_id", sa.String(36), sa.ForeignKey("entity_revision.id")),
            sa.Column("target_document_revision_id", sa.String(36), sa.ForeignKey("entity_revision.id")),
            sa.Column("target_section_revision_id", sa.String(36), sa.ForeignKey("entity_revision.id")),
            sa.Column("occurrence_key", sa.String(128), nullable=False),
            sa.Column("selector_sha256", sa.String(64), nullable=False),
            sa.Column("resolution_status", sa.String(20), nullable=False),
            sa.Column("content_status", sa.String(20), nullable=False),
            sa.Column("excluded", sa.Boolean(), nullable=False),
            sa.Column("declaration_sha256", sa.String(64), nullable=False),
            sa.Column("payload", sa.JSON(), nullable=False),
            sa.UniqueConstraint("analysis_set_id", "source_document_revision_id", "occurrence_key"),
        )
        op.create_index(
            "ix_document_reference_source",
            "document_reference_index",
            ["analysis_set_id", "source_document_revision_id", "source_section_revision_id"],
        )
        op.create_index(
            "ix_document_reference_target",
            "document_reference_index",
            ["analysis_set_id", "target_document_revision_id", "target_section_revision_id"],
        )
        op.create_index(
            "ix_document_reference_selector",
            "document_reference_index",
            ["analysis_set_id", "selector_sha256"],
        )


def downgrade():
    op.drop_table("document_reference_index")
    op.drop_table("document_reference_generation")
