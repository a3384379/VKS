"""Version-level facts must survive restart without inheriting authorizations."""
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from vks_api.read_projections import Projections, generation
from vks_api.reading import ReadingService
from vks_api.service import DomainError

from tests.documents.test_reference_core import install
from tests.interactive import test_materials as cases

materials = cases.materials


def test_open_mounted_draft_needs_no_writer(materials, monkeypatch):
    _, service, owner, manager, ((pid, aid), _) = materials
    cases.install(service, owner, manager, pid, aid)
    expected = manager.open(owner, pid, aid)
    assert expected["editable"]
    monkeypatch.setattr(service, "db", lambda: pytest.fail("mounted draft took a write lock"))
    assert manager.open(owner, pid, aid) == expected
    with pytest.raises(DomainError):
        manager.open(replace(owner, scopes=frozenset()), pid, aid)


def test_search_reuses_mapped_content_but_not_changed_reference_rows(materials):
    _, service, owner, manager, ((pid, aid), _) = materials
    install((service, owner, pid, aid, manager), {
        "a.md": "# Alpha\n\nneedlechain [Next](b.md#Beta)\n",
        "b.md": "# Beta\n\n原文段落。\n",
    })
    reader = ReadingService(service)
    form = {"analysis_set_id": aid, "query": "needlechain", "kinds": ["section", "document"],
                "retrieval_mode": "keyword", "reference_depth": 2, "reference_direction": "both"}

    def search():
        return reader.search(owner, pid, form)

    expected = search()
    assert any(r["match_kind"] == "reference" for r in expected)
    assert search() == expected
    assert service.projections.stats["reference-page-v2", "hit"]
    with service.engine.begin() as conn:
        conn.execute(text("UPDATE analysis_set SET selection_version=selection_version+1 WHERE id=:a"), {"a": aid})
    service.projections = Projections(service)
    assert search() == expected
    assert service.projections.stats["corpus-version", "hit"] == 1
    with service.engine.connect() as conn:
        edit = text("""UPDATE document_reference_index
            SET payload=json_set(payload,'$.reference.excluded',json('true')) WHERE analysis_set_id=:a""")
        conn.execute(edit, {"a": aid})
        conn.rollback()
    assert search() == expected
    with service.engine.begin() as conn:
        conn.execute(edit, {"a": aid})
    assert all(r["match_kind"] != "reference" for r in search())
    with pytest.raises(DomainError):
        reader.search(replace(owner, scopes=frozenset()), pid, form)
    with service.engine.begin() as conn:
        conn.execute(text("UPDATE entity_revision SET name=name WHERE project_id=:p"), {"p": pid})
    service.projections = Projections(service)
    search()
    assert not service.projections.stats["corpus-version", "hit"]


def test_outcome_sources_track_titles_text_and_live_truncation():
    from vks_api.graph_outcomes import LIMIT, OutcomeSources

    doc = SimpleNamespace(name="资料", id="a")
    section = SimpleNamespace(name="第一节", id="b", content="保存订单" + "甲" * (LIMIT - 4))
    sources = {("a", "b"): (doc, section)}

    def inspect():
        return OutcomeSources(sources, {"保存订单", "删除订单"}, include_hints=False)

    original = inspect()
    section.content += "新增"
    extended = inspect()
    assert original.by_menu == extended.by_menu
    assert original.by_menu["保存订单"] == [(doc, section, section.content[:LIMIT])]
    assert not original.limited and extended.limited == {"保存订单"}
    section.name = "删除订单"
    section.content = "新正文"
    changed = inspect()
    assert changed.by_menu == {"删除订单": [(doc, section, "新正文")]}
    assert set(changed.by_menu) == {"删除订单"} and not changed.limited


def test_large_version_prefix_restart_delta_damage_and_shrink(materials, monkeypatch):
    from vks_api.versioning.storage import StorageService, _ClosureBase

    _, service, _, _, ((pid, _), _) = materials
    storage = StorageService(service)

    def compare(roots, *, restart=False):
        if restart:
            service.projections = Projections(service)
            service._retained_closure = None
        with ReadingService(service).db() as s:
            s.info["vks_packed_only"] = True
            s.info["retained_marker"] = tuple(s.execute(text(
                "SELECT seq,token FROM retained_change ORDER BY seq DESC LIMIT 1"
            )).one())
            totals = storage._retained_totals(s, pid, generation(s, pid)[1], roots)
            assert totals == storage._object_totals(s, roots)
            return service._retained_closure[3]

    def link(s, a, b):
        s.execute(text("INSERT INTO v5_object_link_set(parent_hash,child_hashes) VALUES (:a,:b)"),
                  {"a": a, "b": bytes.fromhex(b)})

    with service.db() as s:
        hashes = [service.objects.put(s, f"item-{i}".encode()).hash for i in range(70)]
        s.flush()
        link(s, hashes[0], hashes[1])
        link(s, hashes[1], hashes[0])
    roots = set(hashes[:64])
    base = compare(roots).base
    assert all(base.contains(bytes.fromhex(key)) for key in roots)
    with service.db() as s:
        link(s, hashes[64], hashes[0])
    expanded = roots | {hashes[64]}
    with monkeypatch.context() as patch:
        patch.setattr(_ClosureBase, "build", lambda *_: pytest.fail("unneeded full rebuild"))
        queue = compare(expanded, restart=True)
        assert queue.base.identity == base.identity
        assert len(queue.links) == 1
        assert compare(expanded, restart=True).base.identity == base.identity
    cache = service.projections
    path = cache.root / cache._slot("closure-base", [pid, base.identity])
    path.write_bytes(b"bad")
    assert compare(expanded, restart=True).base.identity != base.identity
    with service.db() as s:
        link(s, hashes[2], hashes[65])
    assert compare(expanded).contains(bytes.fromhex(hashes[65]))
    assert not compare(roots).contains(bytes.fromhex(hashes[64]))
    with pytest.raises(DomainError, match="对象缺失"):
        compare(expanded | {"0" * 64})


def test_idle_membership_repair_after_rollup_hit_keeps_foreground_fast(materials, tmp_path, monkeypatch):
    from vks_api.models import Analysis
    from vks_api.versioning.commits import publish
    from vks_api.versioning.state_tree import StateTree
    from vks_api.versioning.storage import StorageService, _ClosureBase

    _, service, owner, _, ((pid, aid), _) = materials
    storage = StorageService(service)

    def append(numbers):
        with service.db() as s:
            analysis = s.get(Analysis, aid)
            tree = StateTree(service.objects, s)
            for n in numbers:
                changes = {"workspace": {"settings": tree.put_record({"ruleset_version": str(n)})}}
                publish(s, service.objects, owner.id, analysis, changes, expected=None, kind="test", tree=tree)

    append(range(64))
    expected = storage.version_summary(owner, pid, _prepare=True)
    assert expected["root_count"] >= 64
    service.projections = Projections(service)
    service.projections.root = tmp_path / "blank"
    service._retained_closure = service._storage_projection = None
    assert storage.version_summary(owner, pid) == expected
    assert service._retained_closure is None
    assert storage.version_summary(owner, pid, _prepare=True) == expected
    assert service._retained_closure[3].base and service.projections.on_disk("closure", ["v2", pid])
    service._retained_closure = None
    append([64])
    monkeypatch.setattr(_ClosureBase, "build", lambda *_: pytest.fail("unneeded rebuild after edit"))
    extended = storage.version_summary(owner, pid)
    assert extended["root_count"] == expected["root_count"] + 1
    assert extended["objects"] > expected["objects"]


def test_retained_wide_frontier_restart_and_disk_only_extension(materials, monkeypatch):
    from vks_api.versioning import storage

    _, service, _, _, ((pid, _), _) = materials
    totals = storage.StorageService(service)
    monkeypatch.setattr(storage, "FRONTIER_WINDOW", 3)
    monkeypatch.setattr(storage, "RETAINED_MEMORY_OBJECTS", 80)
    monkeypatch.setattr(storage, "RETAINED_DISK_OBJECTS", 84)
    with service.db() as s:
        keys = [service.objects.put(s, f"frontier-{i}".encode()).hash for i in range(86)]
        s.flush()
        # Overlapping windows, one shared child and a cycle through the roots.
        for i in range(16):
            children = sorted({keys[0], keys[64], keys[64 + i]})
            s.execute(text("INSERT INTO v5_object_link_set(parent_hash,child_hashes) VALUES(:p,:c)"),
                      {"p": keys[i], "c": bytes.fromhex("".join(children))})

    def compare(roots, *, interrupt=False):
        service.projections = Projections(service)
        service._retained_closure = None
        with ReadingService(service).db() as s:
            s.info["vks_packed_only"] = True
            s.info["retained_marker"] = tuple(s.execute(text(
                "SELECT seq,token FROM retained_change ORDER BY seq DESC LIMIT 1"
            )).one())
            if interrupt:
                s.info["vks_idle_interrupted"] = lambda: True
            actual = totals._retained_totals(s, pid, generation(s, pid)[1], roots)
            assert actual == totals._object_totals(s, roots)
            return actual["objects"]

    roots = set(keys[:64])
    with pytest.raises(DomainError) as exc:
        compare(roots, interrupt=True)
    assert exc.value.code == "VKS_CANCELLED" and not service._retained_closure
    assert compare(roots) == 80
    assert service._retained_closure[3].base
    with monkeypatch.context() as patch:
        patch.setattr(storage._ClosureBase, "build", lambda *_: pytest.fail("unneeded rebuild"))
        for end in (81, 81, 84, 85):
            assert compare(roots | set(keys[80:end])) == end
            assert service._retained_closure is None
    # Beyond the disk bound only the last bounded prefix may be reused.
    assert compare(roots | {keys[80]}) == 81
    assert service._retained_closure is None


def test_mapped_corpus_append_replace_and_rollback(materials):
    from vks_api.models import Entity, uid

    _, service, _, _, ((pid, _), _) = materials
    stamp = text("SELECT token FROM read_generation WHERE project='@mapped-corpus'")
    project = {"pid": pid}
    with service.engine.begin() as c:
        before = c.scalar(stamp)
        assert before
        c.execute(Entity.__table__.insert(), {"project_id": pid, "id": uid(), "stable_key": "unique", "type": "document"})
        assert c.scalar(stamp) == before
    replace_key = text("""INSERT OR REPLACE INTO entity(id,project_id,type,stable_key,created_at)
        SELECT :id,project_id,type,stable_key,created_at FROM entity WHERE project_id=:pid AND stable_key='unique'""")
    with service.engine.connect() as c:
        c.execute(replace_key, {**project, "id": uid()})
        assert c.scalar(stamp) != before
        c.rollback()
        assert c.scalar(stamp) == before
    with service.engine.begin() as c:
        c.execute(text("INSERT OR REPLACE INTO entity SELECT * FROM entity WHERE project_id=:pid AND stable_key='unique'"),
                  project)
        assert c.scalar(stamp) != before
