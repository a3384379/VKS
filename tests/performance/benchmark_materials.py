"""Compare bounded material summaries with the v3 compatibility read on synthetic data."""

import argparse
import json
from hashlib import sha256
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from fastapi.testclient import TestClient
from sqlalchemy import event, insert
from vks_api.app import create_app
from vks_api.material_workspace import MaterialWorkspace
from vks_api.materials import MaterialService
from vks_api.models import Entity, Revision, uid

from tests.interactive.test_materials import activate, stage


def measure(client, path, headers, engine, samples):
    statements = 0

    def count(*_args):
        nonlocal statements
        statements += 1

    event.listen(engine, "before_cursor_execute", count)
    try:
        milliseconds, body_sizes, query_counts = [], [], []
        for index in range(samples + 5):
            statements = 0
            start = perf_counter()
            response = client.get(path, headers=headers)
            elapsed = (perf_counter() - start) * 1000
            response.raise_for_status()
            if index >= 5:
                milliseconds.append(elapsed)
                body_sizes.append(len(response.content))
                query_counts.append(statements)
        packages = response.json()["data"]["packages"]
        return {
            "p50_ms": round(median(milliseconds), 2),
            "p95_ms": round(sorted(milliseconds)[(samples * 95 + 99) // 100 - 1], 2),
            "max_response_bytes": max(body_sizes),
            "max_sql_statements": max(query_counts),
            "revision_array_entries": sum(len(package.get("versions", [])) for package in packages),
            "visible_packages": len(packages),
            "measured_samples": samples,
        }
    finally:
        event.remove(engine, "before_cursor_execute", count)


def add_archived_rows(service, project, starting, total, prepared):
    with service.db() as session:
        for descriptor in prepared:
            original = session.get(Revision, descriptor["revision_id"])
            session.execute(insert(Revision), [
                {
                    "id": uid(), "entity_id": original.entity_id, "project_id": project,
                    "artifact_id": original.artifact_id, "name": original.name, "inline_content": "",
                    "content_sha256": sha256(f"{project}:{original.entity_id}:{version}".encode()).hexdigest(),
                    "semantic_content_sha256": original.semantic_content_sha256,
                    "locator": original.locator, "metadata_json": original.metadata_json,
                    "created_at": original.created_at,
                }
                for version in range(starting, total)
            ])


def run(directory, database, samples, legacy_samples):
    app = create_app(directory, database_url=database, enable_worker=False)
    service = app.state.service
    service.catalogue_writes = True
    try:
        with TestClient(app) as client:
            _, owner = service.login(service.bootstrap_token)
            pid = service.create_project(owner, {"key": f"material-perf-{uid()}", "name": "Materials benchmark"}, uid())["id"]
            manager = MaterialService(service)
            aid = manager.open(owner, pid)["analysis_set_id"]
            prepared = [
                stage(service, owner, manager, pid, aid, "documents", f"# Rule {index}\n\nBenchmark {index}.",
                      name=f"Rule {index}", filename=f"rule-{index}.md")
                for index in range(20)
            ]
            activate(service, owner, manager, pid, aid, prepared)
            token = service.create_token(owner, pid, {
                "name": "Audit fixture", "scopes": ["knowledge:read", "source:read", "trace:read"],
            })["token"]
            headers = {"Authorization": "Bearer " + token}
            result = {"database": service.engine.dialect.name, "objects": {}}
            for starting, depth in [(1, 10), (10, 1000)]:
                add_archived_rows(service, pid, starting, depth, prepared)
                path = f"/api/v3/projects/{pid}/materials"
                result["objects"][depth] = {
                    "current": measure(client, f"{path}/current?analysis_set_id={aid}&limit=50", headers, service.engine, samples),
                    "legacy": measure(client, f"{path}?analysis_set_id={aid}&include_versions=false", headers, service.engine, legacy_samples),
                }
            query = MaterialWorkspace(service)._package_query(pid, aid).where(
                Entity.id > "",
            ).order_by(Entity.id).limit(51)
            with service.engine.connect() as connection:
                sql = str(query.compile(dialect=connection.dialect, compile_kwargs={"literal_binds": True}))
                prefix = "EXPLAIN QUERY PLAN" if connection.dialect.name == "sqlite" else "EXPLAIN (ANALYZE, BUFFERS)"
                result["query_plan"] = [list(row) for row in connection.exec_driver_sql(f"{prefix} {sql}")]
            return result
    finally:
        service.engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres", action="store_true", help="Use the isolated VKS_TEST_POSTGRES_URL database")
    parser.add_argument("--samples", type=int, default=50)
    parser.add_argument("--legacy-samples", type=int, default=3)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.samples < 1 or args.legacy_samples < 1:
        parser.error("sample counts must be positive")
    database = None
    if args.postgres:
        import os
        database = os.environ.get("VKS_TEST_POSTGRES_URL")
        if not database:
            parser.error("--postgres needs VKS_TEST_POSTGRES_URL")
    with TemporaryDirectory(prefix="vks-materials-benchmark-") as directory:
        result = run(directory, database, args.samples, args.legacy_samples)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
