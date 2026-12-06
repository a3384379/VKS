"""Store pending graph changes and their frozen evidence anchors."""

from alembic import op
from sqlalchemy import select
from vks_api.graph_evolution_models import GraphEvolutionProposal
from vks_api.object_store import ObjectCatalog  # noqa: F401 - earlier migrations share table metadata

revision = "a83f234de678"
down_revision = "a72f123cd567"
branch_labels = None
depends_on = None


def upgrade():
    GraphEvolutionProposal.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    bind = op.get_bind()
    if bind.execute(select(1).select_from(GraphEvolutionProposal.__table__).limit(1)).first():
        raise RuntimeError("Graph proposals exist. Retain this table when rolling back the application.")
    GraphEvolutionProposal.__table__.drop(bind, checkfirst=True)
