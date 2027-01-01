"""Read accelerators must be disposable and scoped to an authorized transaction."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from sqlalchemy import text
from vks_api.read_projections import generation
from vks_api.reading import ReadingService
from vks_api.service import DomainError

from tests.interactive import test_materials as cases

materials = cases.materials


def test_studio_idle_gc_batches_reads_without_blocking_active_requests(materials, monkeypatch):
    from types import SimpleNamespace

    from vks_api import read_projections
    from vks_api.read_metrics import ReadMetrics

    _, service, *_ = materials
    cache = service.projections
    metrics = ReadMetrics(service)
    totals = [0, 0, 0]
    calls = []
    thresholds = [(700, 10, 10)]
    enabled = True

    def collect(generation):
        assert not cache.lock.locked()
        totals[generation] += 1
        calls.append(generation)
        return 23

    monkeypatch.setattr(read_projections, "gc", SimpleNamespace(
        get_threshold=lambda: thresholds[-1], set_threshold=lambda *values: thresholds.append(values),
        get_stats=lambda: [{"collections": x} for x in totals], get_count=lambda: (10, 2, 1),
        isenabled=lambda: enabled, collect=collect,
    ))
    monkeypatch.setattr(cache, "_schedule", lambda: None)
    monkeypatch.setenv("VKS_TASK_MODE", "local")
    monkeypatch.setenv("VKS_STUDIO_IDLE_GC", "1")
    monkeypatch.delenv("VKS_LAUNCHER_INSTANCE", raising=False)
    with cache.studio_gc():
        assert len(thresholds) == 1
    monkeypatch.setenv("VKS_LAUNCHER_INSTANCE", "fixture")

    def finish(name="read_review", status=200):
        request = SimpleNamespace(scope={"route": SimpleNamespace(name=name, path="/test")})
        metrics.end(request, metrics.begin(), SimpleNamespace(status_code=status, headers={}))

    with cache.studio_gc():
        assert thresholds[-1] == (8400, 10, 10)
        finish()
        finish("business_graph_gap_overview")
        cache.idle()  # inside the quiet period
        cache.last_request -= 4
        outer = metrics.begin()
        cache.idle()  # the outer MCP request is still serializing
        metrics.end(SimpleNamespace(scope={}), outer, None)
        assert not calls
        cache.last_request -= 4
        cache.idle()
        cache.idle()
        assert calls == [2] and cache.stats["idle_gc", "collected"] == 23
        finish("other")
        finish(status=403)
        cache.last_request -= 4
        cache.idle()
        finish()
        totals[2] += 1  # automatic collection already covered the pending work
        cache.last_request -= 4
        cache.idle()
        finish()
        enabled = False
        cache.last_request -= 4
        cache.idle()
        assert calls == [2]
    assert thresholds[-1] == thresholds[0] and not cache._idle_gc
    thresholds.append((1000, 8, 8))
    enabled = True
    with cache.studio_gc():
        assert thresholds[-1] == (1000, 8, 8)


def test_projection_rebuild_and_coalescing(materials):
    _, service, *_ = materials
    cache = service.projections
    calls = []

    def compute():
        calls.append(1)
        return {"items": [1]}

    with ThreadPoolExecutor(4) as pool:
        rows = list(pool.map(lambda _: cache.read("example", [1], compute), range(8)))
    assert rows == [{"items": [1]}] * 8
    assert len(calls) == 1
    rows[0]["items"].clear()
    assert cache.get("example", [1]) == {"items": [1]}
    cache.hot.clear()
    (cache.root / cache._slot("example", [1])).write_bytes(b"broken")
    assert cache.read("example", [1], compute) == {"items": [1]}
    assert len(calls) == 2
    cache.enabled = False
    assert cache.get("example", [1]) is None


def test_idle_followup_reads_precede_only_their_own_retained_walk(materials, monkeypatch):
    _, service, _, _, ((pid, aid), (other, second)) = materials
    cache = service.projections
    events = []
    monkeypatch.setattr(cache, "_schedule", lambda: None)
    monkeypatch.setattr(cache, "_prepare", lambda *args: events.append(args))
    cache.pending.clear()
    cache._enqueue("retained", pid, aid)
    cache._enqueue("retained", other, second)
    cache._enqueue("comparison", pid, aid)
    cache._enqueue("document-statuses", pid, aid)
    cache._enqueue("document-statuses", pid, aid)
    cache.last_request = 0
    for _ in range(4):
        cache.idle()
    assert events == [
        ("retained", other, second), ("comparison", pid, aid),
        ("document-statuses", pid, aid), ("retained", pid, aid),
    ]


def test_idle_refresh_rechecks_scope_and_generation(materials):
    _, service, actor, manager, ((pid, aid), _) = materials
    cases.install(service, actor, manager, pid, aid)
    expected = cases.selected(service, actor, pid, aid)
    cache = service.projections
    cache.watch(actor, pid, aid)
    cache._schedule()
    assert len(cache.pending) == 5
    for action in list(cache.pending.values()):
        action()
    assert cases.selected(service, actor, pid, aid) == expected
    assert cache.stats["catalog", "hit"]
    with pytest.raises(DomainError):
        cases.selected(service, replace(actor, scopes=frozenset()), pid, aid)

    def stamp():
        with ReadingService(service).db() as session:
            return generation(session, pid)

    before = stamp()
    update = text("UPDATE analysis_set SET selection_version=selection_version+1 WHERE id=:aid")
    with service.engine.connect() as conn:
        conn.execute(update, {"aid": aid})
        conn.rollback()
    assert stamp() == before
    with service.engine.begin() as conn:
        conn.execute(update, {"aid": aid})
    assert stamp() != before
    assert cases.selected(service, actor, pid, aid)["selection_version"] == expected["selection_version"] + 1


def test_retained_closure_only_extends_same_epoch(materials):
    from vks_api.versioning.storage import StorageService

    _, service, _, _, ((pid, _), _) = materials
    storage = StorageService(service)
    with service.db() as s:
        a, b, c = [service.objects.put(s, x).hash for x in (b"alpha", b"beta", b"gamma")]
        s.flush()
        s.execute(text("INSERT INTO v5_object_edge(parent_hash,child_hash) VALUES(:p,:c)"),
                  [{"p": a, "c": c}, {"p": b, "c": c}])
    with ReadingService(service).db() as s:
        epoch = generation(s, pid)[1]
        for roots in ({a}, {a, b}, {a, b, c}, {b}):
            assert storage._retained_totals(s, pid, epoch, roots) == storage._object_totals(s, roots)
            assert service._retained_closure[2] == roots
    with service.db() as s:
        s.execute(text("DELETE FROM v5_object_edge WHERE parent_hash=:p"), {"p": b})
    with ReadingService(service).db() as s:
        current = generation(s, pid)[1]
        assert current != epoch
        assert storage._retained_totals(s, pid, current, {b})["objects"] == 1


def test_restart_resumes_only_after_idle(materials):
    from vks_api.read_projections import Projections

    _, service, owner, _, ((pid, aid), _) = materials
    service.projections.watch(owner, pid, aid)
    cold = Projections(service)
    cold.running = 1
    cold.last_request = 0
    cold.idle()
    assert not cold.pending and not cold.watched
    cold.running = 0
    cold._schedule()
    assert list(cold.watched) == [(pid, aid)]
    assert list(cold.pending)[-1] == "disk"


def test_committed_material_event_wakes_indexer_and_rollback_does_not(materials):
    from vks_api.knowledge_maintenance_events import record_document_change
    from vks_api.models import Analysis
    from vks_api.read_projections import Projections

    _, service, actor, manager, ((pid, aid), _) = materials
    cache = service.projections
    with pytest.raises(RuntimeError), service.db() as s:
        record_document_change(service, s, actor, s.get(Analysis, aid), revision_ids=[],
                               package_changes=["sample"], kind="source_imported")
        assert not cache.watched
        raise RuntimeError("rollback")
    assert not cache.watched
    cases.install(service, actor, manager, pid, aid)
    restarted = Projections(service)
    restarted._schedule()
    assert ("keywords", pid, aid) in restarted.pending
    restarted.next_check = 0
    restarted._schedule()
    assert len(restarted.pending) == 5


def test_incremental_postings_keep_full_corpus_scores(materials):
    from vks_api.interactive_ai import ChapterIndex, tokens
    from vks_api.knowledge_search import _segmented_index
    from vks_api.read_projections import Projections

    _, service, *_ = materials
    chapters = [{"revision_id": str(i), "document_name": "手册", "name": str(i),
                 "content": "退款办理 " * (i + 1)} for i in range(64)]
    _segmented_index(service.projections, lambda: None, chapters=chapters)
    chapters[0] = dict(chapters[0], content="退款支付 " * 30)
    cold = Projections(service)
    delta = _segmented_index(cold, lambda: None, chapters=chapters)
    assert cold.stats["bm25-v4", "miss"] == 1
    assert cold.stats["bm25-v4", "hit"] == len(delta.segment_keys) - 1
    expected = ChapterIndex(chapters, retain_content=False)
    for query in ["退款", "办理", "支付", "不存在"]:
        assert delta.rank(tokens(query)) == expected.rank(tokens(query))


def test_binary_literal_blocks_preserve_cross_block_matches(materials):
    from vks_api.knowledge_search import (
        KeywordLiterals, SearchRow, _restore_keyword, _save_keyword, _segmented_index,
    )

    _, service, *_ = materials
    literals = KeywordLiterals()
    for i in range(260):
        rid = str(i)
        literals.rows[rid] = SearchRow({"entity_id": rid}, "", None)
        literals.add(rid, ("标题", "key", "path", "收费" if i % 128 == 0 else "other", "meta"))
    index = _segmented_index(service.projections, lambda: None, chapters=[])
    stored, _ = _restore_keyword(service.projections, memoryview(_save_keyword(literals, index)), lambda: None)
    hits = stored.candidates("收费", {"259"}, lambda: None)
    assert set(hits) == {"0", "128", "256", "259"}
    assert hits["259"].direct is None
    assert hits["256"].direct == "fulltext"


def test_unrelated_new_objects_keep_material_reads_and_replace_invalidates(materials):
    _, service, _, _, ((pid, _), _) = materials

    def stamps():
        with ReadingService(service).db() as session:
            return generation(session, pid, material=True), generation(session, pid)[1]

    initial, storage = stamps()
    with service.db() as s:
        key = service.objects.put(s, b"unrelated append").hash
    assert stamps()[0] == initial and stamps()[1] != storage
    replace_object = text("INSERT OR REPLACE INTO v5_object_catalog SELECT * FROM v5_object_catalog WHERE hash=:key")
    with service.engine.connect() as connection:
        connection.execute(replace_object, {"key": key})
        connection.rollback()
    assert stamps()[0] == initial
    with service.engine.begin() as connection:
        connection.execute(replace_object, {"key": key})
    assert stamps()[0] != initial


def test_draft_search_combines_selection_and_visibility_without_losing_scope(materials):
    from vks_api.models import Analysis

    _, service, owner, manager, ((pid, aid), _) = materials
    cases.install(service, owner, manager, pid, aid)
    reader = ReadingService(service)
    with reader.db() as s:
        analysis = s.get(Analysis, aid)
        expected, _ = reader.selections(s, analysis, None)
        assert expected
        allowed = reader.visible_ids(s, owner, pid, expected)
        choices, index, visible = reader._selected_visibility(s, owner, pid, analysis, None)
        assert (choices, index, visible) == (expected, None, allowed)
        visible.clear()
        assert choices == reader.selections(s, analysis, None)[0] == expected

    # A valid revision attached to a different entity must not become a search endpoint.
    first, second = list(expected)[:2]
    with service.engine.begin() as conn:
        conn.execute(text("""UPDATE analysis_set_entity SET entity_revision_id=:rid
                           WHERE analysis_set_id=:aid AND entity_id=:eid"""),
                     {"rid": expected[second], "aid": aid, "eid": first})
    with reader.db() as s:
        choices, _, visible = reader._selected_visibility(s, owner, pid, s.get(Analysis, aid), None)
        assert choices[first] == expected[second]
        assert first not in visible
        assert visible == reader.visible_ids(s, owner, pid, choices)


def test_reference_document_checks_exact_membership_before_using_body(materials, monkeypatch):
    from vks_api.documents import DocumentService
    from vks_api.knowledge_search import _visible_document_contents
    from vks_api.models import Revision

    _, service, owner, manager, ((pid, aid), _) = materials
    cases.install(service, owner, manager, pid, aid)
    rid = cases.selected(service, owner, pid, aid)["documents"][0]["revision_id"]
    reader = ReadingService(service)
    with reader.db() as s:
        doc = s.get(Revision, rid)
        eid = doc.entity_id
        ids = doc.metadata_json["section_revision_ids"]
        assert len(ids) == 2
        with monkeypatch.context() as m:
            m.setattr(DocumentService, "_sections", lambda *a: pytest.fail("hydrated all chapter bodies"))
            assert _visible_document_contents(s, rid, eid, set(ids)) == doc.content
        assert _visible_document_contents(s, rid, eid, {ids[0]}) == s.get(Revision, ids[0]).content
        assert _visible_document_contents(s, rid, eid, set()) == ""
    with service.db() as s:
        row = s.get(Revision, ids[0])
        row.metadata_json = {**row.metadata_json, "document_key": "wrong-owner"}
    with reader.db() as s:
        assert _visible_document_contents(s, rid, eid, set(ids)) == ""


def test_catalog_hit_checks_access_without_expanding_selections(materials, monkeypatch):
    _, service, actor, manager, ((pid, aid), _) = materials
    cases.install(service, actor, manager, pid, aid)
    expected = cases.selected(service, actor, pid, aid)
    monkeypatch.setattr(ReadingService, "selections", lambda *a: pytest.fail("expanded cached catalog"))
    assert cases.selected(service, actor, pid, aid) == expected
    with pytest.raises(DomainError):
        cases.selected(service, replace(actor, scopes=frozenset()), pid, aid)


def test_digest_queue_checks_all_bytes_and_isolates_extensions():
    from array import array

    from vks_api.versioning.storage import _DigestQueue

    queue = _DigestQueue()
    queue.heads = array("I", [0])  # Force every digest into one collision chain.
    a, b, c = (bytes(31) + bytes([x]) for x in range(3))
    for item in (a, b, a, b):
        queue.add(item)
    extended = _DigestQueue(queue)
    for item in (b, c, a):
        extended.add(item)
    assert queue.data == a + b
    assert extended.data == a + b + c


def test_packed_partitions_preserve_case_sensitive_source_and_unicode(materials):
    from vks_api.interactive_ai import ChapterIndex, tokens
    from vks_api.knowledge_search import KeywordLiterals, _PackedChapter, _segmented_index

    _, service, *_ = materials
    chapters = [{"revision_id": str(i), "document_name": "收费", "name": "手册", "content": body}
                for i, body in enumerate(("金额 退款", "Straße 和 STRASSE", "İ ß Σ"))]
    fields = KeywordLiterals()
    packed = []
    for row in chapters:
        key = row["revision_id"]
        fields.add(key, ("", "", "", row["content"]))
        packed.append(dict(row, content=_PackedChapter.pack(row["content"], fields.fields[key])))
    segmented = _segmented_index(service.projections, lambda: None, chapters=iter(packed))
    direct = ChapterIndex(chapters, retain_content=False)
    for word in ("金额", "退款", "straße", "İ", "ß", "Σ"):
        assert segmented.rank(tokens(word)) == direct.rank(tokens(word))
    assert segmented.segment_keys == _segmented_index(service.projections, lambda: None, chapters=chapters).segment_keys


def test_preparation_yields_and_resumes_on_current_generation(materials, monkeypatch):
    from vks_api import knowledge_search

    _, service, actor, manager, ((pid, aid), _) = materials
    cases.install(service, actor, manager, pid, aid)
    cache = service.projections
    cache.watch(actor, pid, aid)
    key = "keywords", pid, aid
    prepare = knowledge_search.prepare_keyword_index

    def busy(*args):
        cache.running = 1
        try:
            prepare(*args)
        finally:
            cache.running = 0

    monkeypatch.setattr(knowledge_search, "prepare_keyword_index", busy)
    cache._prepare(*key)
    assert cache.stats["keywords", "yielded"] == 1
    monkeypatch.setattr(knowledge_search, "prepare_keyword_index", prepare)
    cache.pending.pop(key)()
    assert key not in cache.pending
    assert cache.stats["keywords", "unavailable"] == 0


def test_backup_preference_preserves_legacy_responses(materials):
    web, service, *_ = materials
    assert web.post("/api/v1/auth/session", json={"bootstrap_token": service.bootstrap_token}).is_success
    path = "/api/v5/backups"
    records = web.get(path).json()["data"]
    schedule = web.get(path + "/schedule").json()["data"]
    assert "schedule" not in records
    assert web.get(path, headers={"Prefer": "include-schedule"}).json()["data"] == dict(records, schedule=schedule)


def test_bounded_literal_window_discards_unverified_rows_and_keeps_matches(materials):
    from vks_api.knowledge_search import (
        KeywordLiterals, SearchRow, _literal_blocks, _restore_keyword, _save_keyword, _segmented_index,
    )

    _, service, *_ = materials
    index = _segmented_index(service.projections, lambda: None, chapters=[])
    literals = KeywordLiterals()
    hits = {}
    for i in range(270):
        rid = str(i)
        literals.rows[rid] = SearchRow({"entity_id": rid}, "", None)
        match = literals.add(rid, ("标题", "key", "path", "StRaßE" if i % 127 == 0 else "无", "元数据"), "strasse")
        if match:
            hits[rid] = match
        if len(literals.fields) == 128:
            literals.flush_fields()
    del literals.rows["127"]
    blocks = _literal_blocks(literals, consume=True)
    assert not (literals.batches or literals.rows or literals.fields)
    saved = memoryview(_save_keyword(literals, index, blocks))
    stored, _ = _restore_keyword(service.projections, saved, lambda: None, index)
    actual = stored.candidates("strasse", {"269", "127"}, lambda: None)
    assert set(actual) == {"0", "254", "269"}
    assert stored.candidates("strasse", {"269", "127"}, lambda: None, initial=hits) == actual


def test_landing_module_uses_stable_menu_order():
    from types import SimpleNamespace
    from vks_api.read_projections import landing_module

    def module(group, order, menu, available=True):
        return SimpleNamespace(menu_group=SimpleNamespace(key=group, order=order) if group else None,
                               menu_order=menu, has_graph=available)

    rows = [module(None, None, None), module("absent", 0, 0, False), module("later", 2, 0),
            module("first", 1, None), module("first", 1, 1), module("first", 1, 1)]
    assert landing_module(rows) is rows[4]
    assert landing_module(rows[:1]) is rows[0]
    assert landing_module(rows[1:2]) is None


def test_graph_memory_relief_only_drops_recoverable_index(materials):
    from threading import Lock
    from types import SimpleNamespace

    from vks_api.knowledge_search import StoredLiterals, release_large_keyword_index

    _, service, *_ = materials
    cache = service.projections
    key = "large"
    entry = StoredLiterals([bytes(4 * 1024 * 1024)], []), SimpleNamespace(segment_keys=["shard"])
    service._search_assistant = SimpleNamespace(lock=Lock(), keyword_indexes={key: entry})
    from vks_api.knowledge_search import KEYWORD_ARCHIVE

    cache.put(KEYWORD_ARCHIVE, key, b"header")
    release_large_keyword_index(service)
    assert service._search_assistant.keyword_indexes[key] is entry
    cache.put("bm25-v4", "shard", b"index")
    release_large_keyword_index(service)
    assert not service._search_assistant.keyword_indexes
    assert len(entry[0].blocks[0]) == 4 * 1024 * 1024
    assert bytes(cache.get("bm25-v4", "shard", binary=True)) == b"index"


def test_audit_snapshot_legacy_and_grouped_counts():
    import sqlite3
    from contextlib import closing
    from vks_api.storage_audit import sqlite_snapshot

    with closing(sqlite3.connect(":memory:")) as db:
        old, states = sqlite_snapshot(db.execute)
        assert not states and not old["rows"] and "catalog" not in old
        db.executescript("""
            CREATE TABLE artifact(object_key TEXT, size_bytes INTEGER);
            INSERT INTO artifact VALUES ('a',10),('a',10),('b',15);
            CREATE TABLE v5_object_catalog(state TEXT, location TEXT, raw_size INTEGER, stored_size INTEGER);
            INSERT INTO v5_object_catalog VALUES ('available','file',20,12),('available','inline',35,13),
                ('deleting','file',20,9), ('available','file',10,2);
        """)
        calls = []
        facts, states = sqlite_snapshot(lambda sql: calls.append(sql) or db.execute(sql))
        assert len(calls) == 2
        assert facts["artifact_references"] == {
            "logical_bytes_per_row": 35, "unique_hashes": 2, "logical_bytes_by_unique_hash": 25,
        }
        assert facts["catalog"]["file"] == {"objects": 2, "raw_bytes": 30, "encoded_bytes": 14}
        assert states == {"available": {"objects": 3, "encoded_bytes": 27},
                          "deleting": {"objects": 1, "encoded_bytes": 9}}


def test_speculative_build_does_not_wait_on_another_reader(materials):
    _, service, *_ = materials
    cache = service.projections

    def attempt():
        with cache.building("canvas", "same", wait=False) as acquired:
            return acquired

    with ThreadPoolExecutor(1) as pool:
        with cache.building("canvas", "same"):
            assert pool.submit(attempt).result(timeout=2) is False
        assert pool.submit(attempt).result(timeout=2) is True


def test_retained_append_resume_and_changed_parent(materials):
    from vks_api.versioning.storage import StorageService

    _, service, _, _, ((pid, _), _) = materials
    storage = StorageService(service)

    def compare(roots):
        with ReadingService(service).db() as s:
            epoch = generation(s, pid)[1]
            s.info["retained_marker"] = tuple(s.execute(text(
                "SELECT seq,token FROM retained_change ORDER BY seq DESC LIMIT 1"
            )).one())
            assert storage._retained_totals(s, pid, epoch, roots) == storage._object_totals(s, roots)
            return service._retained_closure[3]

    def link(s, parent, child):
        s.execute(text("INSERT INTO v5_object_link_set(parent_hash,child_hashes) VALUES(:p,:c)"),
                  {"p": parent, "c": bytes.fromhex(child)})

    with service.db() as s:
        a, b, c = [service.objects.put(s, data).hash for data in (b"one", b"two", b"three")]
        s.flush()
        link(s, a, b)
    first = compare({a})
    with service.db() as s:
        d = service.objects.put(s, b"four").hash
        s.flush()
        link(s, d, a)
    assert compare({a, d}) is first
    service._retained_closure = None
    restored = compare({a, d, b})
    assert restored.data == first.data
    with service.db() as s:
        link(s, b, c)
    changed = compare({a, d, b})
    assert changed is not restored and len(changed.links) == 4
    with service.db() as s:
        s.execute(text("DELETE FROM v5_object_link_set WHERE parent_hash=:p"), {"p": b})
    assert compare({a, d, b}) is not changed
    assert len(compare({b}).links) == 1
    service._retained_closure = None
    path = service.projections.root / service.projections._slot("closure", ["v1", pid])
    path.write_bytes(b"truncated")
    assert len(compare({a}).links) == 2


def test_corpus_reuse_is_once_and_revalidates_mapping(materials):
    from vks_api import read_corpus
    from vks_api.models import Analysis, Revision

    _, service, owner, manager, ((pid, aid), _) = materials
    cases.install(service, owner, manager, pid, aid)
    rid = cases.selected(service, owner, pid, aid)["documents"][0]["revision_id"]
    reader = ReadingService(service)
    with reader.db() as s:
        analysis = s.get(Analysis, aid)
        key = reader._selection_key(s, analysis)
        choices, _, visible = reader._selected_visibility(s, owner, pid, analysis, None)
        assert choices == visible
        read_corpus.collect(s, key, choices)
        list(reader._search_rows(s, pid, visible, {"kinds": ["document", "section"]}))
        read_corpus.finish(s, service.projections)
        expected = reader.inspection_rows(s, owner, pid, choices)
        def snapshot(pairs):
            return [(e.id, r.id, r.metadata_json, r.content if e.type == "section" else "") for e, r in pairs]
        full = snapshot(expected)
        section = s.get(Revision, rid).metadata_json["section_revision_ids"][0]
    with reader.db() as s:
        read_corpus.reuse(s, service.projections, key, choices)
        assert "vks_corpus_rows" in s.info
        assert snapshot(reader.inspection_rows(s, owner, pid, choices)) == full
        assert reader.inspection_rows(s, replace(owner, scopes=frozenset()), pid, choices) is None
    with reader.db() as s:
        read_corpus.reuse(s, service.projections, key, choices)
        assert "vks_corpus_rows" not in s.info
    with service.db() as s:
        row = s.get(Revision, section)
        row.metadata_json = {**row.metadata_json, "document_key": "changed"}
    with reader.db() as s:
        current = s.get(Analysis, aid)
        assert reader._selection_key(s, current) != key
        assert reader._draft_selection(s, owner, current) is None


def test_streamed_totals_deduplicate_cycles_and_fail_closed(materials):
    from vks_api.versioning.storage import _DigestQueue

    _, service, *_ = materials
    with service.db() as s:
        a, b, c = [service.objects.put(s, data).hash for data in (b"root1", b"root2", b"shared")]
        s.flush()
        for parent, children in ((a, b + c), (b, c), (c, a)):
            s.execute(text("INSERT INTO v5_object_link_set(parent_hash,child_hashes) VALUES(:p,:c)"),
                      {"p": parent, "c": bytes.fromhex(children)})
    with ReadingService(service).db() as s:
        s.info["vks_packed_only"] = True
        queue = _DigestQueue()
        result = queue.extend_roots(s, {a, b}, sizes=True, stream=True)
        assert result["objects"] == 3
        assert result == _DigestQueue().extend_roots(s, {a, b}, sizes=True)
        assert queue.extend_roots(s, {c}, sizes=True, stream=True)["objects"] == 0
        with pytest.raises(DomainError) as error:
            _DigestQueue().extend_roots(s, {"e" * 64}, sizes=True, stream=True)
        assert error.value.code == "VKS_OBJECT_CORRUPT"
        assert s.scalar(text("SELECT vks_next_digest(NULL)")) is None


def test_authenticated_snapshot_pins_one_read_and_rechecks_next_request(materials):
    from vks_api.identity import UserIdentity
    from vks_api.integration_requests import REQUEST, RequestContext
    from vks_api.models import Credential, Member
    from vks_api.owner_snapshot import OwnerSnapshot

    web, service, owner, _, ((pid, aid), _) = materials
    secret, actor = service.login(service.bootstrap_token)
    web.cookies.set("vks_session", secret)
    path = f"/api/v3/projects/{pid}/interactive/catalog?analysis_set_id={aid}"
    assert web.get(path).status_code == 200
    context = RequestContext("snapshot-test")
    snapshot = OwnerSnapshot(service, pid, aid)
    token = REQUEST.set(context)
    try:
        assert snapshot.authenticate(secret) == actor
        context.read_snapshot = snapshot
        # Another connection commits after authentication. The first reader
        # must see a single consistent snapshot, including uncached SQL.
        with service.Session.begin() as writer:
            writer.get(Member, (pid, owner.id)).status = "inactive"
        query = text("SELECT status FROM project_member WHERE project_id=:pid AND user_id=:actor")
        args = {"pid": pid, "actor": owner.id}
        with ReadingService(service).db() as s:
            assert s.scalar(query, args) == "active"
            assert context.read_snapshot is None
        assert snapshot.session is None
        with ReadingService(service).db() as s:
            assert s.scalar(query, args) == "inactive"
    finally:
        snapshot.close()
        REQUEST.reset(token)
    assert web.get(path).status_code in (403, 404)
    with service.Session.begin() as writer:
        writer.get(Member, (pid, owner.id)).status = "active"
        writer.get(UserIdentity, owner.id).status = "disabled"
    assert web.get(path).status_code == 401
    with service.Session.begin() as writer:
        writer.get(UserIdentity, owner.id).status = "active"
        writer.get(Credential, actor.credential_id).revoked = True
    assert web.get(path).status_code == 401
    assert service.engine.pool.checkedout() == 0


def test_owner_read_does_not_hold_session_after_invalid_parameters(materials):
    web, service, _, _, ((pid, _), _) = materials
    secret, _ = service.login(service.bootstrap_token)
    web.cookies.set("vks_session", secret)
    for _ in range(6):
        assert web.get(f"/api/v5/projects/{pid}/tasks?limit=0").status_code == 422
        assert service.engine.pool.checkedout() == 0
    assert web.get(f"/api/v5/projects/{pid}/tasks").status_code == 200


def test_busy_snapshot_pool_uses_live_grants_and_releases_slots(materials):
    from contextlib import ExitStack
    from vks_api.models import Member
    from vks_api.owner_snapshot import OwnerSnapshot

    web, service, owner, _, ((pid, _), _) = materials
    secret, actor = service.login(service.bootstrap_token)
    web.cookies.set("vks_session", secret)
    path = f"/api/v5/projects/{pid}/tasks"
    with ExitStack() as leases:
        for _ in range(4):
            snapshot = OwnerSnapshot(service, pid)
            leases.callback(snapshot.close)
            assert snapshot.authenticate(secret) == actor
        assert OwnerSnapshot(service, pid).authenticate(secret) is None
        assert web.get(path).status_code == 200
        with service.Session.begin() as writer:
            writer.get(Member, (pid, owner.id)).status = "inactive"
        assert web.get(path).status_code in (403, 404)
    assert service.engine.pool.checkedout() == 0
    assert web.get(path).status_code in (403, 404)


def test_inspection_text_reuse_is_bounded_and_snapshot_local(materials, monkeypatch):
    from vks_api.models import external_text
    from vks_api.object_store import CorruptObject

    _, service, *_ = materials
    reader = ReadingService(service)
    calls = []

    def read(key, *, session):
        calls.append(key)
        if key == "bad":
            raise CorruptObject("bad")
        return b"x" * (600000 if key == "large" else 1)

    monkeypatch.setattr(service.objects, "read", read)
    with reader.db() as s:
        s.info["vks_inspection_batch"] = True
        for _ in range(2):
            assert external_text(s, "small") == "x"
            assert len(external_text(s, "large")) == 600000
            with pytest.raises(CorruptObject):
                external_text(s, "bad")
        assert calls.count("small") == 1
        assert calls.count("bad") == calls.count("large") == 2
        for i in range(128):
            external_text(s, str(i))
        assert "small" not in s.info["vks_inspection_texts"]
        external_text(s, "small")
    with reader.db() as s:
        s.info["vks_inspection_batch"] = True
        external_text(s, "small")
    with service.db() as s:
        s.info["vks_inspection_batch"] = True
        external_text(s, "small")
        external_text(s, "small")
    assert calls.count("small") == 5


def test_inspection_history_checks_project_and_uses_policy_fallback(materials, monkeypatch):
    _, service, owner, manager, ((pid, aid), _) = materials
    cases.install(service, owner, manager, pid, aid)
    rid = cases.selected(service, owner, pid, aid)["documents"][0]["revision_id"]
    reader = ReadingService(service)
    with reader.db() as s:
        s.info["vks_inspection_batch"] = True
        assert [r.id for r in reader.inspection_history(s, owner, pid, {rid})] == [rid]
        monkeypatch.setattr(reader, "permissions", lambda *args: (True, True))
        assert not reader.inspection_history(s, owner, "other", {rid})
        monkeypatch.setattr(reader, "permissions", lambda *args: (True, False))
        fallback = object()
        monkeypatch.setattr(reader, "revision_rows", lambda *args: fallback)
        assert reader.inspection_history(s, manager, pid, {rid}) is fallback


def test_packed_dependency_validation_is_shared():
    from vks_api.object_store import CorruptObject
    from vks_api.versioning.object_links import decode_children

    raw = bytes(range(64))
    assert list(decode_children(raw)) == [raw[:32].hex(), raw[32:].hex()]
    assert list(decode_children(memoryview(raw), binary=True)) == [raw[:32], raw[32:]]
    for invalid in (b"", raw[:-1], raw + b"x"):
        with pytest.raises(CorruptObject):
            list(decode_children(invalid, binary=True))


def test_read_stage_samples_are_opt_in_and_do_not_capture_inputs():
    from collections import Counter

    from vks_api.read_metrics import current, stage

    @stage("probe")
    def fail(secret):
        raise ValueError(secret)

    sample = Counter()
    token = current.set(sample)
    try:
        with pytest.raises(ValueError):
            fail("private")
    finally:
        current.reset(token)
    assert sample["probe_ms"] >= 0 and "probe_thread_ms" in sample
    assert set(sample) <= {"probe_ms", "probe_thread_ms", "probe_process_peak_kib"}
    previous = sample.copy()
    with pytest.raises(ValueError):
        fail("private")
    assert previous == sample


def test_storage_rollup_uses_compact_covering_index(materials):
    _, service, *_ = materials
    with service.engine.connect() as conn:
        plan = [row[-1] for row in conn.exec_driver_sql(
            "EXPLAIN QUERY PLAN SELECT state, location, count(*), sum(raw_size), sum(stored_size) "
            "FROM v5_object_catalog GROUP BY state, location"
        )]
    assert any("COVERING INDEX ix_vks_storage_rollup" in step for step in plan)
    assert not any("TEMP B-TREE" in step for step in plan)


def test_corpus_stream_releases_full_windows_and_never_publishes_partial_data(monkeypatch):
    from types import SimpleNamespace

    from vks_api import read_corpus

    session = SimpleNamespace(info={})
    choices = {str(i): str(i) for i in range(65)}
    read_corpus.collect(session, ("project", "analysis"), choices)
    pending = session.info["vks_collect_corpus"]
    for key in choices:
        read_corpus.observe(session, (key, key, "section", key, key, None, {}, {}, "正文" + key, None))
    assert len(pending.window) == 1 and len(pending.blocks) == 1
    assert all(row[-2:] == (None, None) for row in pending.rows)
    monkeypatch.setattr(pending.encoder, "compress", lambda _: b"x" * (8 * 1024 * 1024))
    pending.flush()
    assert not pending.blocks and not pending.window


def test_large_index_buffers_survive_eviction_and_mapping_failure(materials, monkeypatch):
    import mmap
    from collections import deque

    from vks_api.read_blocks import assemble

    _, service, *_ = materials
    pieces = [b"a" * 200000, b"b" * 100000]
    data = assemble(deque(pieces))
    expected = b"".join(pieces)
    cache = service.projections
    cache.put("bm25-v4", "large", data)
    assert bytes(cache.get("bm25-v4", "large", binary=True)) == expected
    active = memoryview(data)[199999:200001]
    del data
    (cache.root / cache._slot("bm25-v4", "large")).unlink()
    assert bytes(active) == b"ab"

    def unavailable(*args):
        raise OSError("anonymous mappings unavailable")

    monkeypatch.setattr(mmap, "mmap", unavailable)
    assert assemble(deque(pieces)) == expected


def test_persistent_selection_requires_same_snapshot_and_full_owner(materials, monkeypatch):
    from vks_api.models import Analysis
    from vks_api.read_projections import Projections

    _, service, actor, manager, ((pid, aid), _) = materials
    cases.install(service, actor, manager, pid, aid)
    reader = ReadingService(service)

    def read():
        with reader.db() as session:
            analysis = session.get(Analysis, aid)
            pair = reader._selected_visibility(session, actor, pid, analysis, None)
            return pair, reader._selection_key(session, analysis)

    expected, key = read()
    assert expected[0] and expected[0] == expected[2]
    cache = service.projections = Projections(service)
    assert read() == (expected, key)
    assert cache.stats["owned-selection-v2", "hit"] == 1
    with reader.db() as session:
        analysis = session.get(Analysis, aid)
        assert reader._draft_selection(session, replace(actor, credential_id="oauth:limited"), analysis) is None
        assert reader._draft_selection(session, replace(actor, id="someone-else"), analysis) is None
    with monkeypatch.context() as patch:
        patch.setattr(reader, "permissions", lambda *args: (True, False))
        patch.setattr(reader, "_draft_selection", lambda *args: pytest.fail("restricted selection reuse"))
        read()
    # A damaged file is disposable; it must not change the set of visible IDs.
    (cache.root / cache._slot("owned-selection-v2", key)).write_bytes(b"truncated")
    service.projections = Projections(service)
    assert read() == (expected, key)
    first, second = list(expected[0])[:2]
    with service.engine.begin() as conn:
        conn.execute(text("UPDATE analysis_set_entity SET entity_revision_id=:revision "
                          "WHERE analysis_set_id=:aid AND entity_id=:entity"),
                     {"aid": aid, "entity": first, "revision": expected[0][second]})
    service.projections = Projections(service)
    changed, other = read()
    assert key != other and first not in changed[2]
    assert service.projections.get("owned-selection-v2", other) is None


def test_embed_lookup_plan_and_missing_index_fallback(materials):
    from vks_api.knowledge_reference_traversal import _embed_query

    _, service, actor, manager, ((pid, aid), _) = materials
    cases.install(service, actor, manager, pid, aid)
    with ReadingService(service).db() as session:
        statement = _embed_query(session, pid, aid)
        query = statement.compile(session.bind, compile_kwargs={"literal_binds": True})
        plan = session.connection().exec_driver_sql("EXPLAIN QUERY PLAN " + str(query))
        assert any("ix_vks_embed_candidates" in row[-1] for row in plan.all())
        expected = list(session.execute(statement))
    with service.engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_vks_embed_candidates")
    with ReadingService(service).db() as session:
        assert list(session.execute(_embed_query(session, pid, aid))) == expected


def test_literal_frames_preserve_unicode_boundaries_and_match_priority(materials):
    from vks_api.knowledge_search import (
        KeywordLiterals, SearchRow, _restore_keyword, _save_keyword, _segmented_index,
    )

    _, service, *_ = materials
    literals = KeywordLiterals()
    for i in range(261):
        rid = str(i)
        literals.rows[rid] = SearchRow({"entity_id": rid}, "", None)
        literals.add(rid, ("A\x00ß", "中", "文", "Straße 首行\n末行", "左", "右", "x\x00y"))
    index = _segmented_index(service.projections, lambda: None, chapters=[])
    saved = memoryview(_save_keyword(literals, index))
    restored, _ = _restore_keyword(service.projections, saved, lambda: None)
    for query in ["中文", "左 右", "左右", "文左", "ss", "strasse", "\x00", "行\n末", "x\x00y"]:
        expected = literals.matches(query, lambda: None)
        got = restored.candidates(query, {"0", "260"}, lambda: None)
        assert set(got) == set(expected) | {"0", "260"}
        assert {key: row.direct for key, row in got.items() if row.direct} == expected


def test_retained_sql_rollup_is_authorized_exact_and_disposable(materials, monkeypatch, tmp_path):
    from vks_api.read_projections import Projections
    from vks_api.versioning.storage import StorageService

    _, service, actor, manager, ((pid, aid), _) = materials
    cases.install(service, actor, manager, pid, aid)
    storage = StorageService(service)
    expected = storage.version_summary(actor, pid, _prepare=True)

    def cold(name):
        service.projections = Projections(service)
        service.projections.root = tmp_path / name
        service._storage_projection = None
        service._retained_closure = None

    cold("fresh")
    with monkeypatch.context() as patch:
        patch.setattr(storage, "_walk_retained", lambda *args: pytest.fail("unneeded full walk"))
        assert storage.version_summary(actor, pid) == expected
        with pytest.raises(DomainError):
            storage.version_summary(replace(actor, scopes=frozenset()), pid)
    previous, totals = service._storage_projection
    with service.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE retained_project_total SET totals='{}'")
    cold("damaged")
    assert storage.version_summary(actor, pid, _prepare=True) == expected
    assert service._retained_closure
    with service.db() as session:
        service.objects.put(session, b"new-object-outside-closure")
    cold("changed")
    storage._publish_totals(previous, totals)
    assert storage.version_summary(actor, pid) == expected
    assert service._retained_closure
    assert service._storage_projection[0] != previous


def test_project_graph_generation_is_local_and_transactional(materials):
    from vks_api.graph_read_facts import read_facts

    _, service, actor, _, ((pid, aid), (other, second)) = materials

    def stamp(project, draft):
        with ReadingService(service).db() as s, read_facts(s, project, actor=actor, aid=draft) as facts:
            return facts.stamp

    first, before = stamp(pid, aid), stamp(other, second)
    sql = text("UPDATE analysis_set SET name=name WHERE id=:draft")
    with service.engine.connect() as conn:
        conn.execute(sql, {"draft": aid})
        conn.rollback()
    assert stamp(pid, aid) == first
    with service.engine.begin() as conn:
        conn.execute(sql, {"draft": second})
    assert stamp(pid, aid) == first
    assert stamp(other, second) != before


def test_preparing_dashboard_exact_key_cleanup(materials):
    _, service, *_ = materials
    cache = service.projections
    key = ["project", "draft", "version"]
    with pytest.raises(RuntimeError), cache.preparing_dashboard(key) as signal:
        assert not signal.is_set()
        assert cache.dashboard_waiter(key) is signal
        assert cache.dashboard_waiter([*key, "other"]) is None
        raise RuntimeError("cancelled inspection")
    assert signal.is_set()
    assert cache.dashboard_waiter(key) is None


def test_idle_graph_refresh_tracks_external_coverage(materials):
    _, service, actor, _, ((pid, aid), _) = materials
    cache = service.projections
    cache.watch(actor, pid, aid)
    cache._schedule()
    cache.pending.clear()
    path = service.data_dir / "business-graphs" / "supplement-coverage" / pid
    path.mkdir(parents=True, exist_ok=True)
    (path / "new.json").write_text("{}")
    cache.next_check = 0
    cache._schedule()
    assert list(cache.pending) == [("inspection", pid, aid)]


def test_foreground_storage_miss_queues_idle_rollup(materials):
    from vks_api.versioning.storage import StorageService

    _, service, actor, manager, ((pid, aid), _) = materials
    cases.install(service, actor, manager, pid, aid)
    cache = service.projections
    cache.running = 1
    expected = StorageService(service).version_summary(actor, pid)
    cache.running = 0
    cache.pending.pop(("rollup", pid))()
    with ReadingService(service).db() as s:
        import json

        persisted = s.scalar(text("SELECT totals FROM retained_project_total WHERE project=:p"), {"p": pid})
        assert json.loads(persisted) == {k: v for k, v in expected.items() if k not in ("commit_id", "release_id")}
