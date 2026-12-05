"""Compare request collection on and off using independent SQLite fixtures."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import platform
import sqlite3
import sys
import tempfile
from time import perf_counter, sleep

from fastapi.testclient import TestClient
from sqlalchemy import func, select

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "services/api")]

from vks_api.app import create_app
from vks_api.integration_models import AccessRequest
from vks_api.models import Job, uid


def measure(client, path, headers, count, clients):
    def request(_index):
        start = perf_counter()
        response = client.get(path, headers=headers)
        return (perf_counter() - start) * 1000, response.status_code

    with ThreadPoolExecutor(max_workers=clients) as pool:
        results = list(pool.map(request, range(count)))
    times = sorted(value for value, _ in results)
    return {
        "requests": count, "parallel_clients": clients,
        **{f"p{p}_ms": round(times[(len(times) - 1) * p // 100], 3) for p in (50, 95, 99)},
        "errors": sum(not 200 <= code < 300 for _, code in results),
    }


def sqlite_size(directory):
    return {suffix: path.stat().st_size if path.exists() else 0
            for suffix in ("", "-wal") if (path := directory / ("vks.db" + suffix))}


def sample(enabled, count, clients, tasks):
    os.environ["VKS_INTEGRATION_REQUESTS"] = str(int(enabled))
    with tempfile.TemporaryDirectory(prefix="vks-integration-bench-") as temporary:
        directory = Path(temporary)
        app = create_app(directory, database_url=f"sqlite:///{directory / 'vks.db'}", enable_worker=False)
        service = app.state.service
        with TestClient(app) as web:
            _, owner = service.login(service.bootstrap_token)
            pid = service.create_project(owner, {"key": "bench", "name": "Synthetic benchmark"}, "bench")["id"]
            token = service.create_token(owner, pid, {
                "name": "bench", "scopes": ["knowledge:read", "knowledge:edit", "trace:read", "source:read"],
            })
            headers = {"Authorization": "Bearer " + token["token"]}
            actor = service.authenticate(token["token"], "token")
            with service.db() as session:
                for start in range(0, tasks, 500):
                    session.execute(Job.__table__.insert(), [
                        {"id": uid(), "project_id": pid, "created_by": actor.id, "kind": "version_compare",
                         "state": "succeeded", "stage": "COMPLETE", "progress": 100,
                         "input_json": {"_authorization": {"scopes": sorted(actor.scopes)}}}
                        for _ in range(start, min(start + 500, tasks))
                    ])
            task_path = f"/api/v5/projects/{pid}/tasks"
            project_path = f"/api/v1/projects/{pid}"
            for index in range(20):
                web.get(task_path if index % 2 else project_path, headers=headers).raise_for_status()
            sleep(0.25)
            before = sqlite_size(directory)
            timings = {
                "project_get": measure(web, project_path, headers, count, clients),
                "task_page": measure(web, task_path, headers, count, clients),
            }
        with service.Session() as session:
            observed = session.scalar(select(func.count()).select_from(AccessRequest))
        usage = sqlite_size(directory)
        service.engine.dispose()
        return {
            "enabled": enabled, "tasks": tasks, **timings, "observed": observed,
            "dropped": app.state.integration_requests.dropped(pid),
            "db_delta_bytes": usage[""] - before[""], "wal_delta_bytes": usage["-wal"] - before["-wal"],
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=500)
    parser.add_argument("--clients", type=int, default=8)
    parser.add_argument("--tasks", type=int, default=10000)
    args = parser.parse_args()
    if min(args.requests, args.clients, args.tasks) < 1:
        parser.error("all sample sizes must be positive")
    print(json.dumps({
        "platform": platform.platform(), "sqlite": sqlite3.sqlite_version,
        "samples": [sample(enabled, args.requests, args.clients, args.tasks) for enabled in (False, True)],
    }, indent=2))


if __name__ == "__main__":
    main()
