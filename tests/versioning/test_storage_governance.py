import sys

import pytest
from sqlalchemy import select
from vks_api.models import Analysis
from vks_api.object_store import ObjectCatalog
from vks_api.service import DomainError, Service
from vks_api.versioning.commits import publish
from vks_api.versioning.models import ObjectEdge
from vks_api.versioning.state_tree import StateTree
from vks_api.versioning.storage import StorageService, protected_read, reachable


def test_leases_roots_and_physical_generations_fence_collection(tmp_path):
    service = Service(tmp_path)
    _, actor = service.login(service.bootstrap_token)
    pid = service.create_project(actor, {"key": "storage", "name": "容量回收"}, "project")["id"]
    aid = service.create_analysis(actor, pid, {"name": "Draft"}, "draft")["id"]
    storage = StorageService(service)
    with service.db() as s:
        tree = StateTree(service.objects, s)
        normal_payload = tree.put_record("retained bytes")
        before = publish(
            s,
            service.objects,
            actor.id,
            s.get(Analysis, aid),
            {"documents": {"doc": normal_payload}},
            kind="import",
            expected=0,
        )
        removable = service.objects.put(s, b"x" * 160000)
        reuse = service.objects.put(s, b"y" * 150000)
        for row in s.scalars(select(ObjectCatalog)):
            row.created_at = "2000-01-01T00:00:00Z"
    with protected_read(service, kind="backup"):
        assert storage.prepare_gc(actor)["objects"] == 0
    plan = storage.prepare_gc(actor)
    assert plan["objects"] == 2
    # A confirmed commit published since mark makes the old plan stale.
    with service.db() as s:
        tree = StateTree(service.objects, s)
        linked = tree.put_record("uses candidate", dependencies=[reuse.hash])
        after = publish(
            s,
            service.objects,
            actor.id,
            s.get(Analysis, aid),
            {"documents": {"doc": linked}},
            kind="edit",
            expected=1,
        )
    with pytest.raises(DomainError) as rejection:
        storage.quarantine(actor, plan["plan_id"], plan["fingerprint"])
    assert rejection.value.code == "VKS_STORAGE_PLAN_EXPIRED"
    next_plan = storage.prepare_gc(actor)
    assert next_plan["objects"] == 1
    assert storage.quarantine(actor, next_plan["plan_id"], next_plan["fingerprint"])["objects"] == 1
    assert storage.sweep(actor)["objects"] == 0
    with service.db() as s:
        row = s.get(ObjectCatalog, removable.hash)
        old_path = service.objects.file_path(row.hash, row.codec, row.storage_generation)
        assert old_path.is_file()
        assert service.objects.put(s, b"x" * 160000).reused
        assert row.state == "available"
    final = storage.prepare_gc(actor)
    storage.quarantine(actor, final["plan_id"], final["fingerprint"])
    with service.db() as s:
        s.get(ObjectCatalog, removable.hash).quarantined_at = "2000-01-01T00:00:00Z"
    count = storage.sweep(actor)
    assert count["objects"] == 1 and not old_path.exists()
    with service.db() as s:
        assert s.get(ObjectCatalog, removable.hash) is None
        assert service.objects.put(s, b"x" * 160000).reused is False
        row = s.get(ObjectCatalog, removable.hash)
        assert service.objects.file_path(row.hash, row.codec, row.storage_generation) != old_path
        tree = StateTree(service.objects, s)
        assert tree.record(tree.find(pid, before["root_hash"], "documents", "doc")) == "retained bytes"
        assert tree.record(tree.find(pid, after["root_hash"], "documents", "doc")) == "uses candidate"
    service.engine.dispose()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows file sharing semantics")
def test_windows_sweep_retries_when_an_object_is_held_open(tmp_path):
    import win32con
    import win32file

    service = Service(tmp_path / "对象回收")
    _, actor = service.login(service.bootstrap_token)
    storage = StorageService(service)
    try:
        with service.db() as s:
            receipt = service.objects.put(s, b"recoverable Windows object" * 8000)
            row = s.get(ObjectCatalog, receipt.hash)
            row.created_at = "2000-01-01T00:00:00Z"
            generation = row.storage_generation
            path = service.objects.file_path(row.hash, row.codec, generation)
        plan = storage.prepare_gc(actor)
        storage.quarantine(actor, plan["plan_id"], plan["fingerprint"])
        with service.db() as s:
            s.get(ObjectCatalog, receipt.hash).quarantined_at = "2000-01-01T00:00:00Z"

        handle = win32file.CreateFile(
            str(path),
            win32con.GENERIC_READ,
            win32con.FILE_SHARE_READ,
            None,
            win32con.OPEN_EXISTING,
            win32con.FILE_ATTRIBUTE_NORMAL,
            None,
        )
        try:
            assert storage.sweep(actor) == {"objects": 0, "encoded_bytes_removed": 0, "retries_pending": 1}
            assert path.is_file()
            with service.db() as s:
                row = s.get(ObjectCatalog, receipt.hash)
                assert row.state == "deleting" and row.storage_generation == generation
        finally:
            handle.Close()
        assert storage.sweep(actor)["objects"] == 1
        assert not path.exists()
        with service.db() as s:
            assert s.get(ObjectCatalog, receipt.hash) is None
    finally:
        service.engine.dispose()


def test_project_storage_deduplicates_history_and_schedule_dispatches_one_job(tmp_path, monkeypatch):
    from vks_api.models import Job
    from vks_api.versioning import schedule
    from vks_api.versioning.models import BackupSchedule

    service = Service(tmp_path)
    _, actor = service.login(service.bootstrap_token)
    pid = service.create_project(actor, {"key": "backup", "name": "灾备计划"}, "project")["id"]
    aid = service.create_analysis(actor, pid, {"name": "Draft"}, "draft")["id"]
    with service.db() as s:
        tree = StateTree(service.objects, s)
        shared = tree.put_record("stored once")
        first = publish(
            s, service.objects, actor.id, s.get(Analysis, aid), {"docs": {"a": shared}}, kind="test", expected=0
        )
        second = publish(
            s, service.objects, actor.id, s.get(Analysis, aid), {"docs": {"b": shared}}, kind="test", expected=1
        )
    storage = StorageService(service)
    project = storage.version_summary(actor, pid)
    cached = service._storage_projection
    assert storage.version_summary(actor, pid) == project
    assert service._storage_projection is cached
    with service.db() as s:
        StateTree(service.objects, s).put_record("unrelated object")
    assert storage.version_summary(actor, pid) == project
    assert service._storage_projection[0] != cached[0]
    version_a = storage.version_summary(actor, pid, commit_id=first["commit_id"])
    version_b = storage.version_summary(actor, pid, commit_id=second["commit_id"])
    assert project["root_count"] == 2
    assert version_b["objects"] <= project["objects"] < version_a["objects"] + version_b["objects"]
    assert not schedule.read(service, actor)["enabled"]
    monkeypatch.delenv("VKS_RESTIC_REPOSITORY", raising=False)
    with pytest.raises(DomainError, match="配置 restic"):
        schedule.configure(service, actor, pid, True, 4)
    monkeypatch.setenv("VKS_RESTIC_REPOSITORY", str(tmp_path / "isolated-test-repository"))
    assert schedule.configure(service, actor, pid, True, 4)["interval_hours"] == 4
    with service.db() as s:
        s.get(BackupSchedule, 1).next_run_at = "2000-01-01T00:00:00Z"
    schedule.enqueue_due(service)
    schedule.enqueue_due(service)
    with service.db() as s:
        assert [job.project_id for job in s.scalars(select(Job).where(Job.kind == "instance_backup"))] == [pid]
    assert not schedule.configure(service, actor, pid, False, 4)["enabled"]
    retention = storage.prepare_retention(actor, pid, [first["commit_id"]])
    storage.apply_retention(actor, pid, retention["plan_id"], retention["fingerprint"])
    from vks_api.versioning.service import VersionService

    versions = VersionService(service)
    summaries = versions.compare(actor, pid, None, second["commit_id"], parent=True)
    history_a = versions.object_history(actor, pid, "a")
    history_b = versions.object_history(actor, pid, "b")
    assert [(row["commit_id"], row["retained"]) for row in history_a["items"]] == [(first["commit_id"], False)]
    assert [(row["commit_id"], row["retained"]) for row in history_b["items"]] == [(second["commit_id"], True)]
    assert summaries["from"]["retained"] is False
    assert [(row["stable_id"], row["change_kind"]) for row in summaries["items"]] == [("b", "added")]
    service.engine.dispose()


def test_gc_follows_both_legacy_and_packed_dependencies(tmp_path):
    service = Service(tmp_path)
    _, actor = service.login(service.bootstrap_token)
    storage = StorageService(service)
    past = "2000-01-01T00:00:00Z"
    try:
        with service.db() as s:
            tree = StateTree(service.objects, s)
            child = tree.put_record("文件")
            middle = tree.put_record("紧凑依赖", dependencies=[child])
            parent = tree.put_record("旧格式父记录")
            s.add(ObjectEdge(parent_hash=parent, child_hash=middle))
            for key in (middle, child):
                row = s.get(ObjectCatalog, key)
                row.state = "quarantined"
                row.quarantined_at = past
        assert storage.sweep(actor)["objects"] == 0
        with service.db() as s:
            assert {parent, middle, child} == reachable(s, [parent])
            root = s.get(ObjectCatalog, parent)
            root.state = "quarantined"
            root.quarantined_at = past
        assert storage.sweep(actor)["objects"] == 3
        with service.db() as s:
            assert all(s.get(ObjectCatalog, key) is None for key in (parent, middle, child))
    finally:
        service.engine.dispose()


def test_storage_projection_mixed_edges_budget_and_invalidation(tmp_path):
    from sqlalchemy import event, text
    from vks_api.reading import ReadingService, cached_read
    from vks_api.versioning.storage import _summary_objects

    service = Service(tmp_path)
    reader = ReadingService(service)
    with service.db() as s:
        keys = [service.objects.put(s, str(i).encode()).hash for i in range(1100)]
        s.flush()
        s.execute(text("INSERT INTO v5_object_edge(parent_hash,child_hash) VALUES(:p,:c)"),
                  [{"p": keys[0], "c": keys[1]}, {"p": keys[1], "c": keys[0]}, {"p": keys[0], "c": keys[2]}])
        s.execute(text("INSERT INTO v5_object_link_set(parent_hash,child_hashes) VALUES(:p,:c)"),
                  [{"p": k, "c": bytes.fromhex("".join(keys[2:]))} for k in keys[:2]])
    roots = set(keys[:2])
    with reader.db() as s:
        assert reachable(s, roots) == set(keys)
        queries = []

        def observe(*args):
            queries.append(args[2])

        event.listen(service.engine, "before_cursor_execute", observe)
        try:
            assert _summary_objects(s, roots) == set(keys)
            result = StorageService._object_totals(s, roots)
            assert result["objects"] == len(keys)
            assert result["raw_bytes"] == sum(len(str(i)) for i in range(len(keys)))
            assert len(queries) <= 4
            compact = _summary_objects(s, roots, compact=True)
            assert compact == set(map(bytes.fromhex, keys))
            assert StorageService._sizes(s, b"".join(sorted(compact)), packed=True) == {
                k: v for k, v in result.items() if k != "root_count"
            }
        finally:
            event.remove(service.engine, "before_cursor_execute", observe)
        assert cached_read(s, "test", 1, lambda: result) == result
        assert cached_read(s, "test", 1, lambda: pytest.fail("missed cache")) == result
    with service.db() as s:
        s.get(ObjectCatalog, keys[-1]).state = "quarantined"
    with reader.db() as s, pytest.raises(DomainError, match="版本统计发现对象缺失"):
        cached_read(s, "test", 1, lambda: StorageService._object_totals(s, roots))
