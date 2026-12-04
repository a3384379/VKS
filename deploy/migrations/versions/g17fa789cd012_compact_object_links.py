"""Store new SQLite dependency sets in a single row."""

from itertools import batched

from alembic import op
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from vks_api.versioning.models import ObjectEdge, ObjectLinkSet
from vks_api.versioning.object_links import packed_edges

revision = "g17fa789cd012"
down_revision = "f06ef678bc901"
branch_labels = None
depends_on = None


def upgrade():
    ObjectLinkSet.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    connection = op.get_bind()
    insert = sqlite_insert if connection.dialect.name == "sqlite" else postgres_insert
    statement = insert(ObjectEdge.__table__).on_conflict_do_nothing(index_elements=["parent_hash", "child_hash"])
    rows = connection.execute(select(ObjectLinkSet.parent_hash, ObjectLinkSet.child_hashes))
    for batch in batched(packed_edges(rows), 500):
        connection.execute(
            statement, [{"parent_hash": parent, "child_hash": child} for parent, child in batch],
        )
    ObjectLinkSet.__table__.drop(connection)
