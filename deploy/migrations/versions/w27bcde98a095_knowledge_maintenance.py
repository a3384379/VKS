"""Add bounded maintenance rules and durable run checkpoints."""

import sqlalchemy as sa
from alembic import op

revision = "w27bcde98a095"
down_revision = "w26bcde98a095"
branch_labels = None
depends_on = None


def upgrade():
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if "knowledge_maintenance_rule" not in existing:
        op.create_table(
            "knowledge_maintenance_rule",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("created_at", sa.String(40), nullable=False),
            sa.Column("project_id", sa.String(36), sa.ForeignKey("project.id"), nullable=False),
            sa.Column("owner_id", sa.String(36), nullable=False),
            sa.Column("trigger", sa.String(48), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False),
            sa.Column("row_version", sa.Integer(), nullable=False),
            sa.Column("definition_json", sa.JSON(), nullable=False),
            sa.Column("scope_ceiling", sa.JSON(), nullable=False),
            sa.Column("updated_at", sa.String(40), nullable=False),
        )
        op.create_index("ix_maintenance_rule_project", "knowledge_maintenance_rule", ["project_id", "enabled", "trigger"])
    if "knowledge_maintenance_run" not in existing:
        op.create_table(
            "knowledge_maintenance_run",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("created_at", sa.String(40), nullable=False),
            sa.Column("project_id", sa.String(36), sa.ForeignKey("project.id"), nullable=False),
            sa.Column("owner_id", sa.String(36), nullable=False),
            sa.Column("analysis_set_id", sa.String(36), sa.ForeignKey("analysis_set.id"), nullable=False),
            sa.Column("rule_id", sa.String(36), sa.ForeignKey("knowledge_maintenance_rule.id"), nullable=False),
            sa.Column("rule_version", sa.Integer(), nullable=False),
            sa.Column("root_event_id", sa.String(36), sa.ForeignKey("knowledge_origin_event.id"), nullable=False),
            sa.Column("event_id", sa.String(36), sa.ForeignKey("knowledge_origin_event.id"), nullable=False),
            sa.Column("parent_run_id", sa.String(36), sa.ForeignKey("knowledge_maintenance_run.id")),
            sa.Column("job_id", sa.String(36), sa.ForeignKey("job.id"), nullable=False, unique=True),
            sa.Column("input_sha256", sa.String(64), nullable=False),
            sa.Column("round", sa.Integer(), nullable=False),
            sa.Column("checkpoint_json", sa.JSON(), nullable=False),
            sa.UniqueConstraint("rule_id", "rule_version", "input_sha256", name="uq_maintenance_run_input"),
        )
        op.create_index("ix_maintenance_run_project", "knowledge_maintenance_run", ["project_id", "created_at"])
        op.create_index("ix_maintenance_run_event", "knowledge_maintenance_run", ["root_event_id"])


def downgrade():
    op.drop_table("knowledge_maintenance_run")
    op.drop_table("knowledge_maintenance_rule")
