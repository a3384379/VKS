"""Retain transaction-level synchronization outcomes."""

from alembic import op
from sqlalchemy import select

from vks_api.integration_models import AccessRequest, SyncOperation, SyncSession

revision = "a72f123cd567"
down_revision = "a61f012bc456"
branch_labels = None
depends_on = None


INDEXES = sorted((
    index for model in (AccessRequest, SyncSession) for index in model.__table__.indexes if index.name in {
        "ix_integration_request_sync_time", "ix_integration_request_retention", "ix_integration_sync_closing",
    }
), key=lambda index: index.name)


def upgrade():
    SyncOperation.__table__.create(op.get_bind(), checkfirst=True)
    for index in INDEXES:
        index.create(op.get_bind(), checkfirst=True)


def downgrade():
    bind = op.get_bind()
    if bind.execute(select(1).select_from(SyncOperation.__table__).limit(1)).first():
        raise RuntimeError("Sync operation outcomes exist. Retain this schema when rolling back the application.")
    SyncOperation.__table__.drop(bind, checkfirst=True)
    for index in INDEXES:
        index.drop(bind, checkfirst=True)
