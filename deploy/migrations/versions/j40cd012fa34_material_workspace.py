"""Track explicit Studio material preflight and effective revisions."""
import sqlalchemy as sa
from alembic import op

revision = "j40cd012fa34"
down_revision = "i39bc901ef234"
branch_labels = None
depends_on = None


def upgrade():
    tables = sa.inspect(op.get_bind())
    if not tables.has_table("studio_material_effective"):
        op.create_table(
            "studio_material_effective",
            sa.Column("analysis_set_id", sa.String(36), sa.ForeignKey("analysis_set.id"), primary_key=True),
            sa.Column("package_id", sa.String(36), sa.ForeignKey("entity.id"), primary_key=True),
            sa.Column("revision_id", sa.String(36), sa.ForeignKey("entity_revision.id"), nullable=False),
        )
    if not tables.has_table("studio_material_preparation"):
        op.create_table(
            "studio_material_preparation",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("created_at", sa.String(40), nullable=False),
            sa.Column("project_id", sa.String(36), sa.ForeignKey("project.id"), nullable=False),
            sa.Column("analysis_set_id", sa.String(36), sa.ForeignKey("analysis_set.id"), nullable=False),
            sa.Column("package_id", sa.String(36), sa.ForeignKey("entity.id"), nullable=False),
            sa.Column("revision_id", sa.String(36), sa.ForeignKey("entity_revision.id"), nullable=False),
            sa.Column("actor_id", sa.String(36), nullable=False),
            sa.Column("base_revision_id", sa.String(36), sa.ForeignKey("entity_revision.id"), nullable=True),
            sa.Column("base_selection_version", sa.Integer(), nullable=False),
            sa.Column("base_generation", sa.Integer(), nullable=False),
            sa.Column("state", sa.String(16), nullable=False),
            sa.Column("expires_at", sa.String(40), nullable=False),
            sa.Column("input_hash", sa.String(64), nullable=False),
            sa.Column("input_json", sa.JSON(), nullable=False),
            sa.Column("receipt", sa.JSON(), nullable=False),
        )
    indexes = {row["name"] for row in tables.get_indexes("studio_material_preparation")}
    for name, fields in (
        ("ix_studio_preparation_pending", ["project_id", "analysis_set_id", "actor_id", "state", "id"]),
        ("ix_studio_preparation_package", ["project_id", "package_id", "state", "created_at", "id"]),
        ("ix_studio_preparation_revision", ["revision_id", "state"]),
    ):
        if name not in indexes:
            op.create_index(name, "studio_material_preparation", fields)
    if "ix_revision_entity_time" not in {row["name"] for row in tables.get_indexes("entity_revision")}:
        op.create_index("ix_revision_entity_time", "entity_revision", ["entity_id", "created_at", "id"])


def downgrade():
    connection = op.get_bind()
    for table in ("studio_material_preparation", "studio_material_effective"):
        if connection.execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first():
            raise RuntimeError("Cannot downgrade after the materials workspace has persisted preparation or effective revisions")
    op.drop_index("ix_revision_entity_time", table_name="entity_revision")
    op.drop_table("studio_material_preparation")
    op.drop_table("studio_material_effective")
