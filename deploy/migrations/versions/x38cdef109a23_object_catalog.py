"""Add the content-addressed object catalogue."""

from alembic import op

from vks_api.object_store import ObjectCatalog

revision = "x38cdef109a23"
down_revision = "w27bcde98a095"
branch_labels = None
depends_on = None


def upgrade():
    ObjectCatalog.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    ObjectCatalog.__table__.drop(op.get_bind(), checkfirst=True)
