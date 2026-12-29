"""Additive covering indexes for exact revision/selection validation."""

from sqlalchemy import inspect

# Include malformed JSON in the candidate set so the original metadata
# expression still handles it. The index never decides version or visibility.
EMBED_CANDIDATE = """CASE WHEN json_valid(metadata_json)
    THEN json_type(metadata_json, '$.document_embeds') IS NOT NULL ELSE 1 END"""


def install_endpoint_indexes(connection):
    from .project_jobs import ACTIVE
    from .models import Job

    # Only code-defined states enter this DDL. Rendering the same predicate
    # on active pages lets SQLite ignore historical jobs while paginating.
    active = Job.state.in_(sorted(ACTIVE)).compile(
        dialect=connection.dialect, compile_kwargs={"literal_binds": True, "include_table": False}
    )
    connection.exec_driver_sql(f"""CREATE INDEX IF NOT EXISTS ix_job_active_page
        ON job(project_id, created_by, created_at, id) WHERE {active}""")
    connection.exec_driver_sql("""CREATE INDEX IF NOT EXISTS ix_job_project_kind_state
        ON job(project_id, kind, state)""")
    # Dashboard totals read a date range, then match each reservation to
    # the same project, usage and actor without scanning the audit history.
    connection.exec_driver_sql("""CREATE INDEX IF NOT EXISTS ix_usage_period
        ON model_usage(project_id, created_at, state, id, actor_id, input_tokens, output_tokens)""")
    connection.exec_driver_sql("""CREATE INDEX IF NOT EXISTS ix_usage_reservations
        ON audit_event(project_id, action, resource_id, actor_id)""")
    # A large manifest can span many overflow pages before the trailing
    # display fields. Keep only directory metadata in the listing index.
    connection.exec_driver_sql("""CREATE INDEX IF NOT EXISTS ix_release_directory
        ON knowledge_release(project_id, created_at DESC, id, analysis_set_id, storage_format, release_no, change_note)""")
    connection.exec_driver_sql("""CREATE INDEX IF NOT EXISTS ix_relation_incoming
        ON relation(analysis_set_id, to_revision_id, from_revision_id)""")
    # Group a workspace's evidence by source without fetching excerpts or
    # claims. The same prefix locates a chapter's existing prototype proof.
    connection.exec_driver_sql("""CREATE INDEX IF NOT EXISTS ix_evidence_analysis_artifact
        ON evidence(analysis_set_id, artifact_id)""")
    # Avoid pulling two content hashes per revision into a cold ownership
    # check. Instance counts only need one small entry per row.
    if not connection.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='ix_revision_ownership'"
    ).scalar():
        connection.exec_driver_sql("""CREATE INDEX IF NOT EXISTS ix_revision_ownership
            ON entity_revision(id, project_id, entity_id, artifact_id)""")
        connection.exec_driver_sql("ANALYZE ix_revision_ownership")
    for table in ("relation", "evidence", "entity_revision"):
        connection.exec_driver_sql(f"CREATE INDEX IF NOT EXISTS ix_vks_{table}_count ON {table}(1)")
    connection.exec_driver_sql(f"""CREATE INDEX IF NOT EXISTS ix_vks_embed_candidates
        ON entity_revision(project_id, id) WHERE {EMBED_CANDIDATE}""")


INDEXES = {
    "v5_commit_change": ("ix_v5_change_project_commit", ["project_id", "commit_id", "collection", "stable_id"]),
    "integration_sync": ("ix_integration_sync_closing", ["state", "close_requested_at", "id"]),
    "integration_request": (
        "ix_integration_request_sync_time", ["project_id", "sync_id", "parent_id", "created_at", "id"],
    ),
    "artifact": ("ix_artifact_scope_facts", ["id", "project_id"]),
    "entity": ("ix_entity_scope_facts", ["id", "project_id", "type", "stable_key"]),
    "entity_revision": (
        "ix_revision_scope_inputs",
        ["id", "project_id", "entity_id", "artifact_id", "content_sha256", "semantic_content_sha256"],
    ),
    "analysis_set_entity": (
        "ix_selection_revision_inputs",
        ["analysis_set_id", "entity_revision_id", "entity_id"],
    ),
}


def ensure_sqlite_query_indexes(connection):
    """Upgrade existing local tables too; create_all skips their new indexes."""
    from .models import Base

    tables = set(inspect(connection).get_table_names())
    if "integration_sync_operation" in tables and "write_target" not in {
        column["name"] for column in inspect(connection).get_columns("integration_sync_operation")
    }:
        connection.exec_driver_sql("ALTER TABLE integration_sync_operation ADD COLUMN write_target JSON")
    if "job" in tables:
        for index in Base.metadata.tables["job"].indexes:
            if index.name in {"ix_job_project_creator_time", "ix_job_project_creator_state"}:
                index.create(connection, checkfirst=True)
    for name in ("integration_client", "integration_request"):
        if name in tables and "check_kind" not in {c["name"] for c in inspect(connection).get_columns(name)}:
            connection.exec_driver_sql(f'ALTER TABLE {name} ADD COLUMN check_kind VARCHAR(16)')
    if "integration_request" in tables:
        checks = next(index for index in Base.metadata.tables["integration_request"].indexes
                      if index.name == "ix_integration_request_checks")
        checks.create(connection, checkfirst=True)
        retention = next(index for index in Base.metadata.tables["integration_request"].indexes
                         if index.name == "ix_integration_request_retention")
        retention.create(connection, checkfirst=True)
    # SQLite reflection omits expression indexes used for compact counts.
    # Ask the database for names, including when reopening an existing file.
    def index_names(table):
        return {row[0] for row in connection.exec_driver_sql(
            "SELECT name FROM pragma_index_list(?)", (table,)
        )}

    # A graph may have a handful of receipts among many large source artifacts.
    # Repeated project-only metadata scans can otherwise dominate both startup and reads.
    receipt_index = "ix_artifact_project_kind_snapshot"
    if "artifact" in tables and receipt_index not in index_names("artifact"):
        index = next(i for i in Base.metadata.tables["artifact"].indexes if i.name == receipt_index)
        index.create(connection, checkfirst=False)
        connection.exec_driver_sql(f"ANALYZE {receipt_index}")

    for table in ("document_reference_index", "evidence"):
        if table in tables:
            existing = index_names(table)
            for index in Base.metadata.tables[table].indexes:
                if (index.name in {"ix_reference_out_page", "ix_reference_in_page", "ix_evidence_scope_id"}
                        and index.name not in existing):
                    index.create(connection, checkfirst=False)
    created = False
    for table, (name, _columns) in INDEXES.items():
        if table not in tables:
            continue
        existing = index_names(table)
        if name not in existing:
            index = next(index for index in Base.metadata.tables[table].indexes if index.name == name)
            index.create(connection, checkfirst=True)
            created = True
    if created:
        # Statistics make the planner choose the covering path over a small
        # project-prefix estimate followed by repeated full selection scans.
        for table in INDEXES:
            if table in tables:
                connection.exec_driver_sql(f'ANALYZE "{table}"')


def install_storage_reads(connection):
    """Cover both the retained-hash join and instance summary without reading inline bodies."""
    # Keep the physical audit off artifact payloads and large compound selection keys.
    connection.exec_driver_sql("""CREATE INDEX IF NOT EXISTS ix_vks_artifact_accounting
        ON artifact(object_key, size_bytes)""")
    connection.exec_driver_sql("""CREATE INDEX IF NOT EXISTS ix_vks_selection_count
        ON analysis_set_entity(1)""")
    connection.exec_driver_sql("""CREATE INDEX IF NOT EXISTS ix_vks_storage_sizes
        ON v5_object_catalog(state, hash, location, raw_size, stored_size)""")
    # The retained walk needs hash order. Instance totals only need a
    # sequential, grouped scan, without hash keys or a temporary sort.
    connection.exec_driver_sql("""CREATE INDEX IF NOT EXISTS ix_vks_storage_rollup
        ON v5_object_catalog(state, location, raw_size, stored_size)""")
    connection.exec_driver_sql("""CREATE TABLE IF NOT EXISTS storage_read_epoch (
        id INTEGER PRIMARY KEY CHECK (id=1), token TEXT NOT NULL)""")
    connection.exec_driver_sql("INSERT OR IGNORE INTO storage_read_epoch VALUES (1, hex(randomblob(16)))")
    # One rebuildable, exact aggregate per project. No user grants, object
    # identities or closure contents are carried into the accounting table.
    connection.exec_driver_sql("""CREATE TABLE IF NOT EXISTS retained_project_total (
        project TEXT PRIMARY KEY REFERENCES project(id) ON DELETE CASCADE,
        epoch TEXT NOT NULL, roots TEXT NOT NULL, totals TEXT NOT NULL, digest TEXT NOT NULL
    ) WITHOUT ROWID""")
    # Only the scalar project totals are cached. A previously missing object
    # cannot be in a successful projection, but REPLACE can reuse a hash.
    for table in ("v5_object_catalog", "v5_object_edge", "v5_object_link_set"):
        for op in ("INSERT", "UPDATE", "DELETE"):
            columns = " OF hash, location, state, raw_size, stored_size" if (
                table == "v5_object_catalog" and op == "UPDATE"
            ) else ""
            connection.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS storage_sizes_{table}_{op.lower()}
                AFTER {op}{columns} ON {table} BEGIN
                UPDATE storage_read_epoch SET token=hex(randomblob(16)) WHERE id=1;
            END""")

    # A completed closure contains only available, previously registered objects.
    # New catalogue identities cannot alter it. A first link set, however, may
    # describe a former leaf. Journal the parent in the same writer transaction.
    connection.exec_driver_sql("""CREATE TABLE IF NOT EXISTS retained_change (
        seq INTEGER PRIMARY KEY, token TEXT NOT NULL, parent TEXT)""")
    connection.exec_driver_sql("""INSERT INTO retained_change(token)
        SELECT hex(randomblob(16)) WHERE NOT EXISTS (SELECT 1 FROM retained_change)""")
    for table in ("v5_object_catalog", "v5_object_link_set", "v5_object_edge"):
        for event in ("INSERT", "UPDATE", "DELETE"):
            parent = "NEW.parent_hash" if event == "INSERT" and table != "v5_object_catalog" else "NULL"
            condition = ""
            columns = ""
            if table == "v5_object_catalog":
                if event == "INSERT":
                    condition = "WHEN EXISTS (SELECT 1 FROM v5_object_catalog WHERE hash=NEW.hash)"
                if event == "UPDATE":
                    columns = " OF hash, location, state, raw_size, stored_size"
            connection.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS retained_{table}_{event}
                BEFORE {event}{columns} ON {table} {condition} BEGIN
                INSERT INTO retained_change(token,parent) VALUES(hex(randomblob(16)),{parent});
                DELETE FROM retained_change WHERE seq=last_insert_rowid()-4096;
            END""")


def install_sqlite_build_revisions(connection):
    connection.exec_driver_sql("""CREATE TABLE IF NOT EXISTS graph_build_revision (
        project TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
        creator TEXT NOT NULL, scope TEXT NOT NULL, revision TEXT NOT NULL,
        PRIMARY KEY (project, creator, scope)
    ) WITHOUT ROWID""")
    fields = ("project_id", "created_by", "kind", "state", "created_at", "input_json", "result_json", "error_json")
    watched = ", ".join(fields)
    changed = " OR ".join(f"NEW.{field} IS NOT OLD.{field}" for field in fields)
    for operation, records in (("INSERT", ("NEW",)), ("DELETE", ("OLD",)), ("UPDATE", ("OLD", "NEW"))):
        writes = []
        for record in records:
            for kind, path in (("analysis", "$.form.analysis_set_id"), ("release", "$.source_release_id")):
                scope = f"json_extract({record}.input_json, '{path}')"
                writes.append(f"""INSERT INTO graph_build_revision(project, creator, scope, revision)
                    SELECT {record}.project_id, {record}.created_by, '{kind}:' || {scope}, hex(randomblob(16))
                    WHERE {record}.kind = 'graph_generation_preview' AND {scope} IS NOT NULL
                      AND EXISTS (SELECT 1 FROM project WHERE id = {record}.project_id)
                    ON CONFLICT(project, creator, scope) DO UPDATE SET revision = excluded.revision;""")
        update = f" OF {watched}" if operation == "UPDATE" else ""
        condition = f" WHEN {changed}" if operation == "UPDATE" else ""
        connection.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS graph_build_revision_{operation.lower()}
            AFTER {operation}{update} ON job{condition} BEGIN {" ".join(writes)} END""")
