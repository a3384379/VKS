"""Local SQLite upgrade for the dual-format release table."""

from sqlalchemy import inspect

from ..personal_migration import _rebuild


EXTERNAL_TEXT_COLUMNS = {
    "entity_revision": ("external_content_hash",),
    "evidence": ("external_excerpt_hash", "external_claim_hash"),
}


def add_external_text_columns(connection):
    schema = inspect(connection)
    for table, columns in EXTERNAL_TEXT_COLUMNS.items():
        existing = {field["name"] for field in schema.get_columns(table)}
        for column in columns:
            if column not in existing:
                connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {column} VARCHAR(64)")


def migrate_sqlite_releases(connection):
    tables = inspect(connection)
    if not tables.has_table("knowledge_release") or any(
        column["name"] == "storage_format" for column in tables.get_columns("knowledge_release")
    ):
        connection.commit()
        return
    connection.commit()
    connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
    connection.exec_driver_sql("BEGIN IMMEDIATE")
    try:
        # Check after acquiring the writer lock. Startup can race in another process.
        if not any(
            column["name"] == "storage_format" for column in inspect(connection).get_columns("knowledge_release")
        ):
            _rebuild(connection, "knowledge_release", {"storage_format": "'legacy_manifest'"})
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        connection.commit()


def migrate_sqlite_restore_receipts(connection):
    schema = inspect(connection)
    if "new_stored_bytes" not in {row["name"] for row in schema.get_columns("project_commit")}:
        connection.exec_driver_sql("ALTER TABLE project_commit ADD COLUMN new_stored_bytes BIGINT")
    if any(row["constrained_columns"] == ["relation_id"] for row in schema.get_foreign_keys("relationship_feedback")):
        _rebuild(connection, "relationship_feedback", {})
