"""Keep PostgreSQL restore and its verification in one target transaction."""

import json
import os
import subprocess
from contextlib import contextmanager
from secrets import randbits
from threading import Timer
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import dialect

from scripts.backup_restore import _pg_command

from ..service import DomainError

TIMEOUT = 1200
BINARY_COLUMNS = {"inline_data", "child_hashes"}


def _failed():
    return DomainError("VKS_BACKUP_FAILED", "PostgreSQL 恢复事务未完成", 409)


@contextmanager
def _process(command, environment, stdin):
    child = subprocess.Popen(
        command, env=environment, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    timer = Timer(TIMEOUT, child.kill)
    timer.daemon = True
    timer.start()
    try:
        yield child
    finally:
        timer.cancel()
        if child.poll() is None:
            child.kill()
        child.communicate()


class _Transaction:
    def __init__(self, child, devnull):
        self.child = child
        self.devnull = devnull

    def send(self, packet):
        try:
            self.child.stdin.write(packet)
            self.child.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise _failed() from exc

    def _turn(self, sql):
        marker = uuid4().hex.encode("ascii")
        self.send(sql.encode("utf-8") + b";\n\\echo " + marker + b"\n")
        for line in self.child.stdout:
            if line.rstrip() == marker:
                return
            yield line
        raise _failed()

    def query(self, sql):
        for line in self._turn(f"SELECT row_to_json(vks_restore_row) FROM ({sql}) vks_restore_row"):
            row = json.loads(line)
            for key in BINARY_COLUMNS & row.keys():
                if row[key] is not None:
                    row[key] = bytes.fromhex(row[key][2:])
            yield row

    def execute(self, sql, params):
        if params:
            sql = str(text(sql).bindparams(**params).compile(dialect=dialect(), compile_kwargs={"literal_binds": True}))
        for _ in self._turn(sql):
            pass

    def load_script(self, source, checkpoint):
        self.send(f"\\o {self.devnull}\n".encode())
        while block := source.read(1024 * 1024):
            checkpoint()
            self.send(block)
        # pg_dump resets search_path. Restore connection defaults for the
        # catalogue validation and the transaction's remaining writes.
        self.send(
            b"\n\\o\nRESET search_path;\nSET bytea_output='hex';\nSET client_encoding='UTF8';\n"
            b"SET LOCAL synchronous_commit='on';\n"
        )


@contextmanager
def bound_postgres_transaction(connection, database_url, *, container=None):
    # The independent client must see a database-local lock held by the
    # preflight connection before receiving any dump instructions.
    target_lock = randbits(63)
    if not connection.scalar(
        text("SELECT pg_try_advisory_xact_lock(CAST(:target_lock AS bigint))"),
        {"target_lock": target_lock},
    ):
        raise DomainError("VKS_BACKUP_FAILED", "无法确认 PostgreSQL 目标，请重试", 409)
    writer, writer_env = _pg_command("psql", database_url, container=container)
    writer.remove("--single-transaction")
    writer.extend(("--no-password", "--no-align", "--tuples-only", "--file=-"))
    with _process(writer, writer_env, subprocess.PIPE) as child:
        transaction = _Transaction(child, "/dev/null" if container else os.devnull)
        transaction.send(b"BEGIN;\n")
        same_database = list(transaction.query(
            f"SELECT NOT pg_try_advisory_xact_lock({target_lock}::bigint) AS same_database"
        ))
        if same_database != [{"same_database": True}]:
            raise DomainError("VKS_BACKUP_FAILED", "客户端未连接到通过预检的 PostgreSQL 数据库", 409)
        yield transaction


@contextmanager
def restore_transaction(archive, database_url, checkpoint, connection):
    container = os.getenv("VKS_PG_TOOLS_CONTAINER")
    reader, reader_env = _pg_command("pg_restore", database_url, container=container, restore_script=True)
    with bound_postgres_transaction(connection, database_url, container=container) as transaction:
        with archive.open("rb") as data, _process(reader, reader_env, data) as dumped:
            transaction.load_script(dumped.stdout, checkpoint)
            if dumped.wait():
                raise _failed()
        yield transaction
