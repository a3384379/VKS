"""Add project connection, request and sync metadata."""

from alembic import op
from sqlalchemy import inspect, select
from vks_api.integration_models import (
    AccessHour,
    AccessRequest,
    ClientBinding,
    ExternalClient,
    GraphPreviewCheckpoint,
    OperationLink,
    SyncEvent,
    SyncSession,
)
from vks_api.models import Job

revision = "a61f012bc456"
down_revision = ("a51fa123cd456", "j40cd012fa34")
branch_labels = None
depends_on = None

TABLES = (ExternalClient, ClientBinding, SyncSession, SyncEvent, OperationLink, AccessRequest, AccessHour, GraphPreviewCheckpoint)

TASK_INDEX = next(index for index in Job.__table__.indexes if index.name == "ix_job_project_creator_time")


def upgrade():
    TASK_INDEX.create(op.get_bind(), checkfirst=True)
    for model in TABLES:
        model.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    bind = op.get_bind()
    table_names = set(inspect(bind).get_table_names())
    if any(
        bind.execute(select(1).select_from(model.__table__).limit(1)).first()
        for model in TABLES if model.__tablename__ in table_names
    ):
        raise RuntimeError("Integration data exists. Retain the additive schema when rolling back the application.")
    for model in reversed(TABLES):
        model.__table__.drop(op.get_bind(), checkfirst=True)
    TASK_INDEX.drop(op.get_bind(), checkfirst=True)
