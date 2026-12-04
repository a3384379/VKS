"""Map immutable revision identities to shared raw text."""

from alembic import op

from vks_api.versioning.models import RevisionPayload

revision = "f06ef678bc901"
down_revision = "e95de567ab890"
branch_labels = None
depends_on = None


def upgrade():
    RevisionPayload.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    RevisionPayload.__table__.drop(op.get_bind(), checkfirst=True)
