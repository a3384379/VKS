"""Existing SQLite instances gain covering indexes without changing knowledge."""

from sqlalchemy import inspect
from vks_api.integration_models import AccessRequest
from vks_api.models import uid
from vks_api.query_indexes import INDEXES
from vks_api.service import Service
from vks_api.versioning.service import VersionService

from tests.interactive import test_materials

materials = test_materials.materials


def immutable_rows(connection):
    return {
        table: connection.exec_driver_sql(f'SELECT * FROM "{table}" ORDER BY 1,2').mappings().all()
        for table in (
            "project_commit",
            "v5_commit_change",
            "entity",
            "entity_revision",
            "analysis_set_entity",
            "relation",
            "artifact",
            "job",
            "job_checkpoint",
            "integration_sync",
            "integration_request",
        )
    }


def test_existing_sqlite_upgrade_adds_only_indexes_and_is_repeatable(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    prototype, _documents = test_materials.install(service, owner, manager, pid, aid)
    test_materials.bind(service, owner, pid, aid, prototype, model=True)
    # ANALYZE writes no statistics for an empty index. Capture real workspace changes.
    VersionService(service).save_named(owner, pid, {"name": "Before upgrade"}, 0, "index-version")
    credential = service.create_token(owner, pid, {
        "name": "index fixture", "scopes": ["knowledge:read", "knowledge:edit"],
    })
    sync = web.post(f"/api/v5/projects/{pid}/integrations/sync-sessions", headers={
        "Authorization": "Bearer " + credential["token"], "Idempotency-Key": "index-fixture",
    }, json={"title": "index fixture"})
    assert sync.is_success, sync.text
    with service.db() as db:
        # SQLite omits statistics for empty indexes, including partial indexes
        # over a project with no observed sync calls.
        db.add(AccessRequest(
            id=uid(), project_id=pid, sync_id=sync.json()["data"]["id"], origin="rest",
            operation="fixture", state="succeeded", duration_ms=0,
        ))
    with service.engine.begin() as connection:
        before = immutable_rows(connection)
        assert before["v5_commit_change"]
        connection.exec_driver_sql("DROP INDEX ix_integration_request_checks")
        for table in ("integration_client", "integration_request"):
            connection.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN check_kind")
        extra = {"document_reference_index": {"ix_reference_out_page", "ix_reference_in_page"},
                 "evidence": {"ix_evidence_scope_id", "ix_evidence_analysis_artifact"},
                 "artifact": {"ix_artifact_project_kind_snapshot"}}
        for names in extra.values():
            for name in names:
                connection.exec_driver_sql(f'DROP INDEX "{name}"')
        for name, _columns in INDEXES.values():
            connection.exec_driver_sql(f'DROP INDEX "{name}"')
    service.engine.dispose()
    upgraded = Service(service.data_dir)
    try:
        with upgraded.engine.connect() as connection:
            assert immutable_rows(connection) == before
            assert "ix_integration_request_checks" in {idx["name"] for idx in inspect(connection).get_indexes("integration_request")}
            for table, names in extra.items():
                assert names <= {idx["name"] for idx in inspect(connection).get_indexes(table)}
            for table, (name, columns) in INDEXES.items():
                index = next(row for row in inspect(connection).get_indexes(table) if row["name"] == name)
                assert index["column_names"] == columns
            stats = set(connection.exec_driver_sql("SELECT idx FROM sqlite_stat1").scalars())
            assert {name for name, _columns in INDEXES.values()} <= stats
            schema_version = connection.exec_driver_sql("PRAGMA schema_version").scalar_one()
        upgraded.engine.dispose()
        again = Service(service.data_dir)
        try:
            with again.engine.connect() as connection:
                assert immutable_rows(connection) == before
                assert connection.exec_driver_sql("PRAGMA schema_version").scalar_one() == schema_version
        finally:
            again.engine.dispose()
    finally:
        upgraded.engine.dispose()
