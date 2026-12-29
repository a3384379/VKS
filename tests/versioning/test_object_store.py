import hashlib
import io
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from vks_api import object_store
from vks_api.object_store import ContentUnavailable, CorruptObject, ObjectCatalog, ObjectLimitExceeded
from vks_api.service import DomainError, Service
from vks_api.storage_audit import summarize


@pytest.fixture
def instance(tmp_path):
    service = Service(tmp_path / "固定样本")
    try:
        yield service
    finally:
        service.engine.dispose()


def test_configured_instance_volume_does_not_create_a_fallback_store(tmp_path, monkeypatch):
    expected = "b80776b1-e6af-455b-a5e3-ee3345de7c03"
    directory = tmp_path / "external-data"
    monkeypatch.setenv("VKS_EXPECTED_INSTANCE_ID", expected)
    with pytest.raises(DomainError) as missing:
        Service(directory)
    assert missing.value.code == "VKS_STORAGE_UNAVAILABLE"
    assert not directory.exists()
    directory.mkdir()
    (directory / "owner-id").write_text(expected, encoding="utf-8")
    service = Service(directory)
    try:
        # Windows prevents renaming a directory while pooled SQLite handles are open.
        service.engine.dispose()
        directory.rename(tmp_path / "disconnected-data")
        with pytest.raises(DomainError) as unavailable, service.db():
            pytest.fail("write transaction unexpectedly opened")
        assert unavailable.value.code == "VKS_STORAGE_UNAVAILABLE"
        assert not directory.exists()
    finally:
        service.engine.dispose()


@pytest.mark.parametrize(
    ("raw", "kind", "codec"),
    [
        ("原始文档\r\n".encode(), "inline", "raw"),
        (b"HTML prototype asset\n" * 32768, "file", "zstd"),
        (hashlib.shake_256(b"incompressible asset").digest(300000), "file", "raw"),
    ],
    ids=["inline", "zstd", "raw-file"],
)
def test_store_reads_exact_bytes_and_reuses_identity(instance, raw, kind, codec):
    store = instance.objects
    with store.prepare(io.BytesIO(raw)) as prepared, instance.db() as s:
        first = store.install(s, prepared)
    with instance.db() as s:
        second = store.put(s, raw)
        [row] = s.scalars(select(ObjectCatalog)).all()
        assert (row.location, row.codec) == (kind, codec)
        assert first.hash == second.hash == hashlib.sha256(raw).hexdigest()
        assert first.new_stored_bytes == row.stored_size
        assert second.new_stored_bytes == 0 and second.reused
        assert store.read_many(s, [first.hash, first.hash], limit=len(raw)) == {first.hash: raw}
        with pytest.raises(ObjectLimitExceeded):
            store.read(first.hash, session=s, limit=len(raw) - 1)


def test_large_read_keeps_input_order_budget_and_exact_checks(instance):
    from vks_api.reading import ReadingService

    store = instance.objects
    contents = [f"row {n}".encode() for n in range(505)]
    contents.extend([b"x" * 100_000, b"last"])
    with instance.db() as s:
        expected = {store.put(s, raw).hash: raw for raw in contents}
    keys = list(reversed(expected))
    size = sum(map(len, contents))
    with ReadingService(instance).db() as s:
        values = store.read_many(s, [*keys, *keys[:5]], limit=size)
        assert values == expected and list(values) == keys
        assert not any(isinstance(r, ObjectCatalog) for r in s.info["vks_retained_rows"])
        with pytest.raises(ObjectLimitExceeded):
            store.read_many(s, keys, limit=size - 1)
    with instance.db() as s:
        s.get(ObjectCatalog, keys[0]).inline_data = b"lost"
    with ReadingService(instance).db() as s, pytest.raises(CorruptObject):
        store.read_many(s, keys, limit=size)


def test_store_reuses_legacy_bytes_and_rejects_corruption(instance):
    store = instance.objects
    raw = b"existing file\r\n"
    key = instance._put_object(raw)
    with instance.db() as s:
        receipt = store.put(s, raw)
        assert receipt.reused and receipt.new_stored_bytes == 0
        assert s.get(ObjectCatalog, key).location == "legacy"
    assert store.read(key) == raw
    store.legacy_path(key).write_bytes(b"x" * len(raw))
    with instance.db() as s:
        with pytest.raises(CorruptObject):
            store.read(key, session=s)
        with pytest.raises(CorruptObject):
            store.put(s, raw)


@pytest.mark.parametrize("location", ["legacy", "file"])
def test_publishing_rechecks_bytes_even_if_the_file_stat_is_unchanged(instance, monkeypatch, location):
    store = instance.objects
    raw = b"Integrity sample" * (1 if location == "legacy" else 5000)
    key = instance._put_object(raw) if location == "legacy" else hashlib.sha256(raw).hexdigest()
    with instance.db() as s:
        store.put(s, raw)
        row = s.get(ObjectCatalog, key)
        path = store._catalogued_path(row)
        assert row.location == location

    original_stat = path.stat()
    cached_stat = SimpleNamespace(
        st_dev=original_stat.st_dev, st_ino=original_stat.st_ino, st_size=original_stat.st_size,
        st_mtime_ns=1_000_000_001, st_ctime_ns=1_000_000_001,
    )
    open_regular = object_store._open_regular

    @contextmanager
    def same_stat(candidate):
        with open_regular(candidate) as (stream, info):
            yield stream, cached_stat if candidate == path else info

    monkeypatch.setattr(object_store, "_open_regular", same_stat)
    with instance.db() as s:
        assert store.read(key, session=s) == raw
    path.write_bytes(b"x" * cached_stat.st_size)
    with instance.db() as s, pytest.raises(CorruptObject):
        store.put(s, raw)


def test_rollback_and_bad_encoding_do_not_return_new_content(instance):
    store = instance.objects
    raw = b"exact content\r\n" * 5000
    key = hashlib.sha256(raw).hexdigest()
    with pytest.raises(RuntimeError), instance.db() as s:
        store.put(s, raw)
        raise RuntimeError("injected failure before publish")
    with instance.db() as s:
        assert s.get(ObjectCatalog, key) is None
        with pytest.raises(ContentUnavailable):
            store.read(key, session=s)
        store.put(s, raw)
    with instance.db() as s:
        obj = s.get(ObjectCatalog, key)
        path = store.file_path(key, obj.codec, obj.storage_generation)
        assert path.is_file() and store.read(key, session=s) == raw
        path.write_bytes(path.read_bytes()[:-1])
        with pytest.raises(CorruptObject):
            store.read(key, session=s)


def test_audit_does_not_modify_database_and_does_not_double_count_inline(instance, tmp_path):
    store = instance.objects
    _, actor = instance.login(instance.bootstrap_token)
    instance.create_project(actor, {"key": "capacity", "name": "容量基线"}, "create")
    with instance.db() as s:
        store.put(s, b"inline")
    store.put_legacy(b"external")
    graph = instance.data_dir / "business-graphs"
    graph.mkdir()
    (graph / "captured.json").write_bytes(b"{}")
    external = tmp_path / "external-backups"
    external.mkdir()
    source = external / "retained"
    source.write_bytes(b"archive")
    os.link(source, external / "alias")

    def digest(path: Path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    database = instance.data_dir / "vks.db"
    before = digest(database)
    first = summarize(instance.data_dir, backups=[external])
    second = summarize(instance.data_dir, backups=[external])
    assert first == second
    assert digest(database) == before
    assert first["database"]["rows"]["project"] == 1
    assert first["database"]["catalog"]["inline"]["raw_bytes"] == 6
    assert first["categories"]["object_files"]["file_bytes"] == 8
    assert first["categories"]["graph_sidecars"]["file_bytes"] == 2
    assert first["categories"]["backups"]["file_bytes"] == 7
    assert first["skipped"]["hardlink_aliases"] == 1
