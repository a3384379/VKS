"""Content-addressed storage with exact reads for legacy and catalogued objects."""

from __future__ import annotations

import hashlib
import io
import os
import re
import stat
import tempfile
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import BinaryIO

import zstandard
from sqlalchemy import BigInteger, CheckConstraint, Integer, LargeBinary, String, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, now, uid

HASH = re.compile(r"[0-9a-f]{64}")
GENERATIONS = re.compile(r"[0-9a-f-]{36}")
INLINE_LIMIT = 4096
CHUNK = 128 * 1024
COPY_CACHE_ENTRIES = 4096
PREPARATION_FILES = {"raw", "zstd"}
PREPARATION_LEASE = "writer.lock"


def _lock_preparation(stream):
    if os.name == "nt":
        import msvcrt

        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


class CorruptObject(OSError):
    """An object disagrees with the identity or encoding recorded for it."""


class ContentUnavailable(FileNotFoundError):
    """An object has no available physical representation."""


class ObjectLimitExceeded(ValueError):
    """The requested transfer exceeds a caller's byte budget."""


class ObjectCatalog(Base):
    __tablename__ = "v5_object_catalog"
    __table_args__ = (
        CheckConstraint("raw_size >= 0 AND stored_size >= 0", name="ck_v5_object_sizes"),
        CheckConstraint("codec IN ('raw', 'zstd')", name="ck_v5_object_codec"),
        CheckConstraint("state IN ('available', 'quarantined', 'deleting')", name="ck_v5_object_state"),
        CheckConstraint(
            "(location = 'inline' AND inline_data IS NOT NULL AND codec = 'raw') "
            "OR (location IN ('file', 'legacy') AND inline_data IS NULL)",
            name="ck_v5_object_location",
        ),
    )

    hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    codec: Mapped[str] = mapped_column(String(8))
    raw_size: Mapped[int] = mapped_column(BigInteger)
    stored_size: Mapped[int] = mapped_column(BigInteger)
    stored_sha256: Mapped[str] = mapped_column(String(64))
    location: Mapped[str] = mapped_column(String(8))
    inline_data: Mapped[bytes | None] = mapped_column(LargeBinary)
    state: Mapped[str] = mapped_column(String(16), index=True)
    storage_generation: Mapped[str] = mapped_column(String(36))
    delete_token: Mapped[str | None] = mapped_column(String(36))
    quarantined_at: Mapped[str | None] = mapped_column(String(40))
    last_protected_epoch: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[str] = mapped_column(String(40))
    last_verified_at: Mapped[str] = mapped_column(String(40))

    @classmethod
    def read_fields(cls):
        return (cls.hash, cls.state, cls.location, cls.codec, cls.raw_size, cls.stored_size,
                cls.stored_sha256, cls.storage_generation, cls.inline_data)


@dataclass(frozen=True)
class WriteReceipt:
    hash: str
    raw_size: int
    new_stored_bytes: int
    reused: bool


@dataclass(frozen=True)
class PreparedObject:
    hash: str
    raw_size: int
    stored_size: int
    stored_sha256: str
    codec: str
    inline_data: bytes | None = None
    path: Path | None = None


def _valid(key):
    if not isinstance(key, str) or not HASH.fullmatch(key):
        raise CorruptObject("Invalid object identity")
    return key


def _sync_directory(directory):
    if os.name != "nt":
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextmanager
def _open_regular(path):
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            raise CorruptObject("Object must be a regular file")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    except FileNotFoundError as exc:
        raise ContentUnavailable("Object is unavailable") from exc
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or (before.st_dev, before.st_ino) != (info.st_dev, info.st_ino):
            raise CorruptObject("Object changed while opening")
        yield stream, info


def _write_and_sync(target, raw):
    target.write(raw)
    target.flush()
    os.fsync(target.fileno())


class ObjectStore:
    def __init__(self, data_dir):
        self.directory = Path(data_dir) / "objects"
        self.sessions = None
        self.current = ContextVar("object_store_session", default=None)
        self._verification = OrderedDict()
        self._verification_lock = RLock()

    @contextmanager
    def bound(self, session):
        token = self.current.set(session)
        try:
            yield
        finally:
            self.current.reset(token)

    def legacy_path(self, key):
        return self.directory / _valid(key)

    def file_path(self, key, codec, generation):
        _valid(key)
        if codec not in {"raw", "zstd"} or not GENERATIONS.fullmatch(generation):
            raise CorruptObject("Invalid encoded object location")
        path = self.directory / "sha256" / key[:2]
        if path.parent.is_symlink() or path.is_symlink():
            raise CorruptObject("Object directory cannot be a symlink")
        return path / f"{key[2:]}.{generation}.{codec}"

    def _verify(self, stream, info, digest, size, *, streaming_read=False):
        if info.st_size != size:
            raise CorruptObject("Object encoding size differs from its catalogue")
        # Reading to EOF also checks the raw hash. Publication and reuse must
        # verify the bytes independently of the filesystem timestamps.
        fingerprint = None
        if streaming_read and info.st_mtime_ns % 1_000_000_000 and info.st_ctime_ns % 1_000_000_000:
            fingerprint = (digest, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            with self._verification_lock:
                if fingerprint in self._verification:
                    self._verification.move_to_end(fingerprint)
                    return
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise CorruptObject("Object encoding digest mismatch")
        stream.seek(0)
        if fingerprint is not None:
            with self._verification_lock:
                self._verification[fingerprint] = None
                if len(self._verification) > COPY_CACHE_ENTRIES:
                    self._verification.popitem(last=False)

    def exists(self, key, *, session=None):
        if session is None and not self.legacy_path(key).is_file():
            if (active := self.current.get()) is not None:
                return self.exists(key, session=active)
            if self.sessions:
                with self.sessions() as owned:
                    return self.exists(key, session=owned)
        row = session.get(ObjectCatalog, _valid(key)) if session is not None else None
        if row is not None:
            if row.state != "available":
                return False
            if row.location == "inline":
                return True
            path = self._catalogued_path(row)
        else:
            path = self.legacy_path(key)
        return not path.is_symlink() and path.is_file()

    def _catalogued_path(self, row):
        if row.location == "legacy":
            return self.legacy_path(row.hash)
        if row.location == "file":
            return self.file_path(row.hash, row.codec, row.storage_generation)
        raise CorruptObject("Invalid object location")

    def verify_catalogue_encoding(self, row):
        """Verify the stored bytes when a validated derivative already binds the raw digest."""
        if row.state != "available":
            raise ContentUnavailable("Object is unavailable")
        if row.location == "inline":
            self.read(row.hash, row=row)
        else:
            with _open_regular(self._catalogued_path(row)) as (stream, info):
                self._verify(stream, info, row.stored_sha256, row.stored_size, streaming_read=True)

    @contextmanager
    def _raw_stream(self, key, row):
        if row is None:
            with _open_regular(self.legacy_path(key)) as (stream, info):
                yield stream, info.st_size
            return
        if row.state != "available":
            raise ContentUnavailable("Object is unavailable")
        if row.location == "inline":
            if row.codec != "raw" or row.inline_data is None or len(row.inline_data) != row.stored_size:
                raise CorruptObject("Invalid inline object encoding")
            with io.BytesIO(row.inline_data) as stream:
                yield stream, row.raw_size
            return
        with _open_regular(self._catalogued_path(row)) as (stream, info):
            self._verify(stream, info, row.stored_sha256, row.stored_size, streaming_read=True)
            if row.codec == "raw":
                yield stream, row.raw_size
            elif row.codec == "zstd":
                try:
                    with zstandard.ZstdDecompressor(max_window_size=8 * 1024 * 1024).stream_reader(
                        stream, closefd=False
                    ) as decoded:
                        yield decoded, row.raw_size
                except zstandard.ZstdError as exc:
                    raise CorruptObject("Object decompression failed") from exc
            else:
                raise CorruptObject("Unknown object encoding")

    def iter_bytes(self, key, *, session=None, limit=None, row=None):
        """Yield bounded chunks. A consumer must exhaust the iterator to verify the raw hash."""
        from .read_metrics import observe

        observe("objects")
        key = _valid(key)
        if row is None and session is None and not self.legacy_path(key).exists():
            session = self.current.get()
            if session is None and self.sessions:
                with self.sessions() as owned:
                    yield from self.iter_bytes(key, session=owned, limit=limit)
                return
        if row is None and session is not None:
            row = session.get(ObjectCatalog, key)
        digest = hashlib.sha256()
        with self._raw_stream(key, row) as (stream, expected_size):
            observe("raw_bytes", expected_size)
            if row is not None and row.codec == "zstd":
                observe("decompressions")
            if limit is not None and expected_size > limit:
                raise ObjectLimitExceeded("Object exceeds the read limit")
            remaining = expected_size
            while chunk := stream.read(min(CHUNK, remaining + 1)):
                remaining -= len(chunk)
                if remaining < 0:
                    raise CorruptObject("Object exceeds its declared raw size")
                digest.update(chunk)
                yield chunk
            if remaining or digest.hexdigest() != key:
                raise CorruptObject("Object raw digest or size mismatch")

    def read(self, key, *, session=None, limit=None, row=None):
        return b"".join(self.iter_bytes(key, session=session, limit=limit, row=row))

    def read_many(self, session, keys, *, limit):
        """Fetch catalogue rows in bounded batches and apply a total byte budget."""
        keys = list(dict.fromkeys(_valid(key) for key in keys))
        output = {}
        from sqlalchemy import literal_column

        from .reading import lookup_batches, lookup_ids

        for batch in lookup_batches(session, keys):
            prepared = session.info.get("vks_graph_catalog", {})
            rows = {key: prepared[key] for key in batch if key in prepared}
            missing = [key for key in batch if key not in rows]
            if len(missing) > 128 and session.bind.dialect.name == "sqlite":
                # Resolve keys in the covering index before visiting body pages
                # in rowid order. A read session holds ORM instances until it
                # ends, so keep large batches of inline bodies in tuples only.
                src = ObjectCatalog.__table__.alias("object_ids")
                ids = select(literal_column("object_ids.rowid")).select_from(src).where(
                    src.c.hash.in_(lookup_ids(session, missing))
                )
                query = select(*ObjectCatalog.read_fields()).where(literal_column("v5_object_catalog.rowid").in_(ids))
                rows.update((row.hash, row) for row in session.execute(query))
            elif missing:
                rows.update((row.hash, row) for row in session.scalars(
                    select(ObjectCatalog).where(ObjectCatalog.hash.in_(missing))
                ))
            for key in batch:
                raw = b"".join(self.iter_bytes(key, row=rows.get(key), limit=limit))
                limit -= len(raw)
                output[key] = raw
        return output

    def put_legacy(self, data):
        """Install an exact raw object for consumers of the v4 backup format."""
        key = hashlib.sha256(data).hexdigest()
        path = self.legacy_path(key)
        try:
            with _open_regular(path) as (stream, info):
                self._verify(stream, info, key, len(data))
            return key
        except (ContentUnavailable, CorruptObject):
            pass
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.directory, prefix=".incoming-", delete=False) as target:
                temporary = Path(target.name)
                _write_and_sync(target, data)
            os.replace(temporary, path)
            _sync_directory(self.directory)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return key

    @contextmanager
    def prepare(self, source: BinaryIO, *, limit=None):
        """Produce a durable staging object outside the publishing transaction."""
        first = source.read(INLINE_LIMIT + 1)
        # Buffered streams can return a short first read. EOF is established by
        # the explicit next read before choosing inline encoding.
        while len(first) <= INLINE_LIMIT:
            if limit is not None and len(first) > limit:
                raise ObjectLimitExceeded("Object exceeds the write limit")
            block = source.read(INLINE_LIMIT + 1 - len(first))
            if not block:
                key = hashlib.sha256(first).hexdigest()
                yield PreparedObject(key, len(first), len(first), key, "raw", inline_data=first)
                return
            first += block
        staging = self.directory / ".staging"
        if staging.is_symlink():
            raise CorruptObject("Object staging directory cannot be a symlink")
        staging.mkdir(parents=True, exist_ok=True)
        with (
            tempfile.TemporaryDirectory(prefix="object-", dir=staging) as temporary,
            (Path(temporary) / PREPARATION_LEASE).open("x+b") as writer,
        ):
            writer.write(b"\x00")
            writer.flush()
            _lock_preparation(writer)
            raw_path = Path(temporary) / "raw"
            encoded_path = Path(temporary) / "zstd"
            raw_digest, size = hashlib.sha256(), 0
            with raw_path.open("wb") as raw:
                chunk = first
                while chunk:
                    size += len(chunk)
                    if limit is not None and size > limit:
                        raise ObjectLimitExceeded("Object exceeds the write limit")
                    raw_digest.update(chunk)
                    raw.write(chunk)
                    chunk = source.read(CHUNK)
                raw.flush()
                os.fsync(raw.fileno())
            with raw_path.open("rb") as raw, encoded_path.open("wb") as encoded:
                _, stored = zstandard.ZstdCompressor(level=3, write_checksum=True).copy_stream(raw, encoded, size=size)
                if size - stored >= max(256, size // 10):
                    encoded.flush()
                    os.fsync(encoded.fileno())
            key = raw_digest.hexdigest()
            if size - stored < max(256, size // 10):
                yield PreparedObject(key, size, size, key, "raw", path=raw_path)
            else:
                with encoded_path.open("rb") as encoded:
                    encoded_digest = hashlib.file_digest(encoded, "sha256").hexdigest()
                yield PreparedObject(key, size, stored, encoded_digest, "zstd", path=encoded_path)

    def stale_preparations(self, cutoff, limit, *, remove=False):
        """Count or sweep expired spool files only while holding the writer's lock."""
        staging = self.directory / ".staging"
        if staging.is_symlink() or not staging.is_dir():
            return 0, 0, 0
        directories = byte_count = retries = 0
        for directory in staging.iterdir():
            if directories + retries >= limit:
                break
            if not directory.name.startswith("object-") or directory.is_symlink() or not directory.is_dir():
                continue
            lease = directory / PREPARATION_LEASE
            try:
                if lease.is_symlink() or not lease.is_file() or directory.stat().st_mtime >= cutoff:
                    continue
                # A live writer can be idle or still streaming after the grace
                # period. Operating-system locks are released on process death.
                with lease.open("r+b") as writer:
                    _lock_preparation(writer)
                    paths = [(path, path.lstat()) for path in directory.iterdir() if path != lease]
                    if any(
                        path.name not in PREPARATION_FILES or not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff
                        for path, info in paths
                    ):
                        continue
                    if not remove:
                        directories += 1
                        byte_count += sum(info.st_size for _, info in paths)
                        continue
                    unfinished = False
                    for path, info in paths:
                        try:
                            path.unlink()
                        except OSError:
                            unfinished = True
                        else:
                            byte_count += info.st_size
                if unfinished:
                    retries += 1
                else:
                    lease.unlink()
                    directory.rmdir()
                    directories += 1
            except OSError:
                # Another writer or sweeper owns the path, or cleanup will
                # retry on the next scan after the filesystem becomes writable.
                continue
        return directories, byte_count, retries

    def install(self, session, prepared):
        """Register one available representation in the transaction publishing its references."""
        key = prepared.hash
        if prepared.path is not None:
            from .versioning.storage import write_fence

            write_fence(session)
        existing = session.get(ObjectCatalog, key)
        if existing is not None:
            self._verify_existing(session, existing, prepared)
            return WriteReceipt(key, prepared.raw_size, 0, True)

        values = self._catalogue_values(prepared, now())
        location = values["location"]
        codec, stored, stored_hash = values["codec"], values["stored_size"], values["stored_sha256"]
        generation = values["storage_generation"]
        published = session.scalar(self._catalogue_insert(session).values(**values))
        if published is None:
            existing = session.get(ObjectCatalog, key, populate_existing=True)
            self._verify_existing(session, existing, prepared)
            return WriteReceipt(key, prepared.raw_size, 0, True)

        if location == "file":
            path = self.file_path(key, codec, generation)
            path.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(prepared.path, 0o600)
            with _open_regular(prepared.path) as (stream, info):
                self._verify(stream, info, stored_hash, stored)
            os.replace(prepared.path, path)
            _sync_directory(path.parent)
            _sync_directory(path.parent.parent)
            _sync_directory(self.directory)
        reused = location == "legacy"
        if not reused:
            session.info["vks_catalogue_added_bytes"] = session.info.get("vks_catalogue_added_bytes", 0) + stored
        return WriteReceipt(key, prepared.raw_size, 0 if reused else stored, reused)

    @staticmethod
    def _catalogue_insert(session):
        insert = sqlite_insert if session.bind.dialect.name == "sqlite" else postgres_insert
        return (
            insert(ObjectCatalog.__table__)
            .on_conflict_do_nothing(index_elements=["hash"])
            .returning(ObjectCatalog.hash)
        )

    def _catalogue_values(self, prepared, stamp):
        key = prepared.hash
        location = "inline" if prepared.path is None else "file"
        codec, stored, stored_hash = prepared.codec, prepared.stored_size, prepared.stored_sha256
        try:
            with _open_regular(self.legacy_path(key)) as (stream, info):
                self._verify(stream, info, key, prepared.raw_size)
                location, codec, stored, stored_hash = "legacy", "raw", prepared.raw_size, key
        except ContentUnavailable:
            pass
        return {
            "hash": key,
            "codec": codec,
            "raw_size": prepared.raw_size,
            "stored_size": stored,
            "stored_sha256": stored_hash,
            "location": location,
            "inline_data": prepared.inline_data if location == "inline" else None,
            "state": "available",
            "storage_generation": uid(),
            "last_protected_epoch": 0,
            "created_at": stamp,
            "last_verified_at": stamp,
        }

    def store_inline_batch(self, session, objects):
        """Register a bounded batch of small state objects and return new stored bytes."""
        prepared = {}
        for key, raw in objects.items():
            if len(raw) > INLINE_LIMIT or hashlib.sha256(raw).hexdigest() != key:
                raise CorruptObject("Invalid inline state object")
            prepared[key] = PreparedObject(key, len(raw), len(raw), key, "raw", inline_data=raw)
        existing = {
            row.hash: row for row in session.scalars(select(ObjectCatalog).where(ObjectCatalog.hash.in_(prepared)))
        }
        stamp = now()
        entries = []
        for key, item in prepared.items():
            if row := existing.get(key):
                self._verify_existing(session, row, item)
            else:
                entries.append(self._catalogue_values(item, stamp))
        if not entries:
            return 0
        added = set(session.scalars(self._catalogue_insert(session), entries))
        missing = prepared.keys() - existing.keys() - added
        if missing:
            contested = {
                row.hash: row
                for row in session.scalars(
                    select(ObjectCatalog)
                    .where(ObjectCatalog.hash.in_(missing))
                    .execution_options(populate_existing=True)
                )
            }
            for key in missing:
                self._verify_existing(session, contested.get(key), prepared[key])
        stored = sum(row["stored_size"] for row in entries if row["hash"] in added and row["location"] == "inline")
        session.info["vks_catalogue_added_bytes"] = session.info.get("vks_catalogue_added_bytes", 0) + stored
        return stored

    def _verify_existing(self, session, row, prepared):
        rescued = row is not None and row.state == "quarantined"
        if rescued:
            from .versioning.storage import write_fence

            write_fence(session)
            row = session.get(ObjectCatalog, prepared.hash, populate_existing=True)
            rescued = row is not None and row.state == "quarantined"
        if row is None or row.state == "deleting":
            raise ContentUnavailable("Object is undergoing storage maintenance")
        if row.raw_size != prepared.raw_size:
            raise CorruptObject("Catalogue raw size differs for the same identity")
        if row.location == "inline":
            if row.inline_data != prepared.inline_data:
                raise CorruptObject("Inline object digest mismatch")
        else:
            with _open_regular(self._catalogued_path(row)) as (stream, info):
                self._verify(stream, info, row.stored_sha256, row.stored_size)
        if rescued:
            row.state = "available"
            row.quarantined_at = None
            row.delete_token = None
            session.flush()

    def adopt_legacy(self, session, key):
        """Register an existing immutable object without copying its payload."""
        if (row := session.get(ObjectCatalog, _valid(key))) is not None:
            if row.state != "available":
                raise ContentUnavailable("Object is undergoing storage maintenance")
            return key
        path = self.legacy_path(key)
        with _open_regular(path) as (stream, info):
            self._verify(stream, info, key, info.st_size)
        prepared = PreparedObject(key, info.st_size, info.st_size, key, "raw", path=path)
        return self.install(session, prepared).hash

    def put(self, session, data):
        key = hashlib.sha256(data).hexdigest()
        row = session.get(ObjectCatalog, key)
        if row is not None:
            prepared = PreparedObject(
                key,
                len(data),
                len(data),
                key,
                "raw",
                inline_data=data if len(data) <= INLINE_LIMIT else None,
            )
            self._verify_existing(session, row, prepared)
            return WriteReceipt(key, len(data), 0, True)
        with self.prepare(io.BytesIO(data), limit=len(data)) as prepared:
            return self.install(session, prepared)
