"""Move routine WAL checkpoints outside API write transactions."""

import logging
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event, Thread

from sqlalchemy import event

from .service import DomainError

LOG = logging.getLogger(__name__)
# Concurrent writer/checkpointer fixes are available in the newer SQLite series.
MIN_SQLITE = (3, 51, 3)
CHECKPOINT_INTERVAL = 2
CHECKPOINT_BYTES = 32 * 1024 * 1024
AUTO_CHECKPOINT_BYTES = 768 * 1024 * 1024
WRITER_CACHE_KIB = 64 * 1024


class SQLiteCheckpoints:
    @classmethod
    def for_service(cls, service):
        url = service.engine.url
        if (
            url.get_backend_name() != "sqlite"
            or sqlite3.sqlite_version_info < MIN_SQLITE
            or not url.database
            or url.database == ":memory:"
            or url.database.startswith("file:")
        ):
            return None
        return cls(service, Path(url.database).resolve())

    def __init__(self, service, database):
        self.service = service
        self.database = database
        self.wal = database.with_name(database.name + "-wal")
        self.stopping = Event()
        self.stopping.set()
        event.listen(service.engine, "checkout", self._configure_connection)
        event.listen(service.engine, "checkin", self._restore_writer_cache)

    def _configure_connection(self, connection, record, _proxy):
        info = record.info
        if "vks_wal_default" not in info:
            info["vks_wal_default"] = connection.execute("PRAGMA wal_autocheckpoint").fetchone()[0]
            info["vks_wal_page_size"] = connection.execute("PRAGMA page_size").fetchone()[0]
        pages = info["vks_wal_default"]
        if not self.stopping.is_set():
            pages = max(pages, AUTO_CHECKPOINT_BYTES // info["vks_wal_page_size"])
        if pages != info.get("vks_wal_current"):
            connection.execute(f"PRAGMA wal_autocheckpoint={pages}")
            info["vks_wal_current"] = pages

    def prepare_writer(self, connection):
        if self.stopping.is_set():
            return
        dbapi = connection.connection.driver_connection
        current = dbapi.execute("PRAGMA cache_size").fetchone()[0]
        current_kib = -current if current < 0 else current * connection.info["vks_wal_page_size"] // 1024
        if current_kib < WRITER_CACHE_KIB:
            connection.info["vks_wal_writer_cache"] = current
            dbapi.execute(f"PRAGMA cache_size=-{WRITER_CACHE_KIB}")

    @staticmethod
    def _restore_writer_cache(connection, record):
        original = record.info.pop("vks_wal_writer_cache", None)
        if connection is not None and original is not None:
            try:
                connection.execute(f"PRAGMA cache_size={original}")
            except sqlite3.Error as reason:
                record.invalidate(reason)

    @contextmanager
    def running(self):
        self.stopping.clear()
        worker = Thread(target=self._run, name="vks-sqlite-checkpoints", daemon=True)
        worker.start()
        try:
            yield
        finally:
            self.stopping.set()
            worker.join()

    def _checkpoint(self):
        self.service._check_data_volume()
        with closing(sqlite3.connect(
            self.database.as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=0
        )) as connection:
            connection.execute("PRAGMA synchronous=FULL")
            return connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()

    def _run(self):
        completed = None
        while not self.stopping.wait(CHECKPOINT_INTERVAL):
            try:
                info = self.wal.stat()
                observed = (info.st_mtime_ns, info.st_size)
                if observed == completed or info.st_size < CHECKPOINT_BYTES:
                    continue
                busy, frames, saved = self._checkpoint()
                if not busy and frames == saved:
                    completed = observed
            except FileNotFoundError:
                continue
            except (OSError, sqlite3.Error, DomainError) as reason:
                # Busy readers and storage errors can defer a checkpoint.
                # The writer retains its own automatic checkpoint threshold.
                LOG.debug("SQLite checkpoint deferred (%s)", type(reason).__name__)
