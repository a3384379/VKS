import sqlite3
from contextlib import closing
from queue import Empty, Queue
from time import monotonic

import pytest
from fastapi.testclient import TestClient

from vks_api import sqlite_checkpoints
from vks_api.app import create_app


@pytest.mark.skipif(sqlite3.sqlite_version_info < sqlite_checkpoints.MIN_SQLITE, reason="requires patched SQLite")
def test_api_checkpoints_preserve_writer_durability_and_active_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(sqlite_checkpoints, "CHECKPOINT_INTERVAL", 0.03)
    monkeypatch.setattr(sqlite_checkpoints, "CHECKPOINT_BYTES", 1)
    results = Queue()
    original = sqlite_checkpoints.SQLiteCheckpoints._checkpoint

    def observe(self):
        result = original(self)
        results.put(result)
        return result

    monkeypatch.setattr(sqlite_checkpoints.SQLiteCheckpoints, "_checkpoint", observe)
    path = tmp_path / "vks.db"
    app = create_app(tmp_path, f"sqlite:///{path}", enable_worker=False)
    service = app.state.service

    def await_checkpoint(matched):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            try:
                if matched(results.get(timeout=max(0, deadline - monotonic()))):
                    return
            except Empty:
                break
        pytest.fail("Background checkpoint did not reach the expected state")

    with TestClient(app):
        _, owner = service.login(service.bootstrap_token)
        with service.engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA synchronous").scalar_one() == 2
            threshold = connection.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one()
            page_size = connection.exec_driver_sql("PRAGMA page_size").scalar_one()
            default_cache = connection.exec_driver_sql("PRAGMA cache_size").scalar_one()
            assert threshold >= sqlite_checkpoints.AUTO_CHECKPOINT_BYTES // page_size
        with service.db() as session:
            assert session.connection().exec_driver_sql("PRAGMA cache_size").scalar_one() == -sqlite_checkpoints.WRITER_CACHE_KIB
        with service.engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA cache_size").scalar_one() == default_cache
        with closing(sqlite3.connect(path, isolation_level=None)) as reader:
            reader.execute("BEGIN")
            assert reader.execute("SELECT count(*) FROM project").fetchone() == (0,)
            service.create_project(owner, {"name": "提交后可回读", "key": "checkpoint"}, "create")
            await_checkpoint(lambda state: 0 <= state[2] < state[1])
            assert reader.execute("SELECT count(*) FROM project").fetchone() == (0,)
            reader.execute("COMMIT")
        await_checkpoint(lambda state: state[1] > 0 and state[1] == state[2])

    with service.engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar_one() == 1000
    service.engine.dispose()
    with closing(sqlite3.connect(path)) as reopened:
        assert reopened.execute("SELECT key FROM project").fetchall() == [("checkpoint",)]
        assert reopened.execute("PRAGMA quick_check").fetchone() == ("ok",)
