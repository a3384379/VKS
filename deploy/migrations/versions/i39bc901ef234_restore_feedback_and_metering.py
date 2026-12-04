"""Keep feedback after restoring a relationship and persist commit storage receipts."""
import sqlalchemy as sa
from alembic import op

revision = "i39bc901ef234"
down_revision = "h28ab890de123"
branch_labels = None
depends_on = None

FK = "fk_relationship_feedback_relation_id_relation"
CONVENTION = {"fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s"}


def upgrade():
    connection = op.get_bind()
    if not sa.inspect(connection).has_table("v5_frozen_view"):
        op.create_table(
            "v5_frozen_view",
            sa.Column("release_id", sa.String(36), sa.ForeignKey("knowledge_release.id", ondelete="CASCADE"),
                      primary_key=True),
            sa.Column("view_id", sa.String(36), primary_key=True),
            sa.Column("definition", sa.JSON(), nullable=False),
        )
    constraints = sa.inspect(connection).get_foreign_keys("relationship_feedback")
    linked = next((row for row in constraints if row["constrained_columns"] == ["relation_id"]), None)
    if linked:
        with op.batch_alter_table("relationship_feedback", naming_convention=CONVENTION) as batch:
            batch.drop_constraint(linked["name"] or FK, type_="foreignkey")
    if "new_stored_bytes" not in {row["name"] for row in sa.inspect(connection).get_columns("project_commit")}:
        op.add_column("project_commit", sa.Column("new_stored_bytes", sa.BigInteger(), nullable=True))


def downgrade():
    connection = op.get_bind()
    detached = connection.execute(sa.text(
        "SELECT 1 FROM relationship_feedback AS f LEFT JOIN relation AS r ON r.id=f.relation_id "
        "WHERE r.id IS NULL LIMIT 1"
    )).first()
    if detached:
        raise RuntimeError("Cannot downgrade while retained feedback refers to a historical relationship")
    with op.batch_alter_table("relationship_feedback") as batch:
        batch.create_foreign_key(FK, "relation", ["relation_id"], ["id"])
    op.drop_column("project_commit", "new_stored_bytes")
    op.drop_table("v5_frozen_view")
