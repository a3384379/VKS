"""Index active project tasks by creator and state."""

from alembic import op

revision = "ae94816dc234"
down_revision = "ad83789cd123"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index("ix_job_project_creator_state", "job", ["project_id", "created_by", "state"], if_not_exists=True)


def downgrade():
    op.drop_index("ix_job_project_creator_state", table_name="job", if_exists=True)
