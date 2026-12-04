"""Store project state roots, commits, and content edges."""

from alembic import op

from vks_api.versioning.models import CommitChange, ObjectEdge, ProjectCommit, ProjectHead, RetentionRoot

revision = "y49def01ab234"
down_revision = "x38cdef109a23"
branch_labels = None
depends_on = None

TABLES = (ObjectEdge, ProjectCommit, ProjectHead, CommitChange, RetentionRoot)


def upgrade():
    for model in TABLES:
        model.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    for model in reversed(TABLES):
        model.__table__.drop(op.get_bind(), checkfirst=True)
