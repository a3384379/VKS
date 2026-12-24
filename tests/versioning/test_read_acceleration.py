"""Read-side speedups must be equivalent to unindexed, authorized reads."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from tests.interactive import test_materials as cases
from vks_api.models import Analysis, Artifact, Evidence, Relation
from vks_api.read_projections import Projections
from vks_api.reading import ReadingService
from vks_api.service import DomainError

materials = cases.materials


def test_compact_rank_uses_exact_overlaps_and_word_boundaries(materials):
    from vks_api.interactive_ai import ChapterIndex, tokens
    from vks_api.knowledge_search import _segmented_index

    _, service, *_ = materials
    bodies = ("a aa aaa aa aa", "中中中中", "中\n文\x00文", "中文中文", "ＡＡ KK foo_1 foo_2",
              "Straße STRASSE İ \u3400\u3400\u3400", "甲乙丙丁戊己庚辛壬癸 123_45", "", "第1节")
    # A shared partition key forces multiple windows, including a short tail.
    chapters = [{"entity_id": "group", "revision_id": str(i), "name": str(i),
                 "document_name": "手册", "content": bodies[i % len(bodies)]} for i in range(265)]
    direct = ChapterIndex(chapters, retain_content=False)
    first = _segmented_index(service.projections, lambda: None, chapters=chapters)
    restored = _segmented_index(Projections(service), lambda: None, keys=first.segment_keys)
    assert first.lengths == restored.lengths == direct.lengths
    queries = ["aa", "a", "中中", "中文", "strasse", "foo", "Foo_2", "KK", "\u3400\u3400",
               " ".join(bodies), "aa aa aa aa 中中中", "1", "9", "24", "未出现"]
    queries.append(" ".join(f"item_{i}" for i in range(60)) + " 中中 aa")
    assert len(tokens(queries[-1])) > 48

    def compare(query):
        terms = tokens(query)
        options = {"label": query, "preferred": {"6", "202"}}
        expected = direct.rank(terms, **options)
        assert first.rank(terms, **options) == restored.rank(terms, **options) == expected

    with ThreadPoolExecutor(max_workers=3) as workers:
        list(workers.map(compare, queries))
    assert not restored.postings
    assert restored._recent and all(len(key) == 64 for key in restored._recent)
    assert restored._bytes <= 2 * 1024 * 1024
    # Repetition may reuse postings but still needs to check cancellation.

    def cancel():
        raise RuntimeError("cancelled")

    with pytest.raises(RuntimeError, match="cancelled"):
        restored.rank(tokens("中文"), check=cancel)


def test_menu_candidates_preserve_overlaps_aliases_and_truncation():
    from vks_api.graph_outcomes import LIMIT, OutcomeSources, aliases

    labels = {"甲乙", "乙丙", "甲乙丙", "甲乙丙管理页面", "甲乙丙业务管理", "甲乙丁", "丙丁",
              "a-", "[]", "^$", "xx", "xy", "xyy", "xzz", "x\\", "a.", "金额", "A1", "A2", "a", ""}
    doc = SimpleNamespace(id="doc", name="document")
    sections = [SimpleNamespace(id=str(i), name="标题甲乙", content=body) for i, body in
                enumerate(("甲乙丙甲乙丙", "a-[]^$ xx x\\ a. A1", "x" * LIMIT + "丙丁", "金额", "xyy"))]
    for scope in (labels, {"甲乙", "甲乙丙管理页面"}):
        corpus = OutcomeSources({("doc", row.id): (doc, row) for row in sections}, scope, include_hints=False)
        expected = {label: [row for row in sections if any(
            alias in row.name + "\n" + row.content[:LIMIT] for alias in aliases(label)
        )] for label in scope if len(label) >= 2}
        assert {k: [s for _, s, _ in values] for k, values in corpus.by_menu.items()} == {
            k: rows for k, rows in expected.items() if rows
        }
        assert corpus.limited == {k for k, rows in expected.items() if any(len(r.content) > LIMIT for r in rows)}


def test_endpoint_projection_is_scoped_and_disposable(materials):
    from vks_api.document_references import RESOLVER_VERSION
    from vks_api.knowledge_search import prepare_keyword_index

    _, service, owner, manager, ((pid, aid), _) = materials
    cases.install(service, owner, manager, pid, aid)
    reader = ReadingService(service)
    prepare_keyword_index(reader, owner, pid, aid)
    cache = service.projections
    key, fingerprint, plain = cache.reference_inputs
    assert plain
    slot = cache.root / cache._slot("reference-endpoints", [RESOLVER_VERSION, key])
    assert slot.exists()

    def restart(actor):
        service.projections = Projections(service)
        with reader.db() as s:
            reader._selected_visibility(s, actor, pid, s.get(Analysis, aid), None)
            return s.info.get("vks_reference_inputs")

    assert restart(owner) == (aid, fingerprint, plain)
    assert restart(replace(owner, credential_id="oauth:test")) is None
    before = slot.read_bytes()
    slot.write_bytes(before[:-1])
    assert restart(owner) is None
    slot.write_bytes(before)
    with service.engine.begin() as conn:
        conn.execute(text("UPDATE analysis_set SET selection_version=selection_version+1 WHERE id=:a"), {"a": aid})
    assert restart(owner) is None
    with pytest.raises(DomainError):
        reader.search(replace(owner, scopes=frozenset()), pid, {"analysis_set_id": aid, "query": "删除"})


def test_projection_resolves_both_ends_but_only_visible_evidence(materials):
    _, service, owner, manager, ((pid, aid), (other, other_aid)) = materials
    cases.install(service, owner, manager, pid, aid)
    cases.install(service, owner, manager, other, other_aid)
    reader = ReadingService(service)
    with service.db() as s:
        choices, _ = reader.selections(s, s.get(Analysis, aid), None)
        a, b, c = list(choices.values())[:3]
        def add_proof(project, scope):
            artifact = s.scalar(select(Artifact).where(Artifact.project_id == project))
            row = Evidence(project_id=project, analysis_set_id=scope, artifact_id=artifact.id,
                           stable_key="proof", evidence_kind="section", content_sha256="b" * 64)
            s.add(row)
            s.flush()
            return row.id

        evidence, foreign = add_proof(pid, aid), add_proof(other, other_aid)
        for left, right in ((a, b), (c, a), (c, b)):
            s.add(Relation(project_id=pid, analysis_set_id=aid, from_revision_id=left,
                           to_revision_id=right, relation_type="test", evidence_ids=[evidence, foreign]))
    with reader.db() as s:
        analysis = s.get(Analysis, aid)
        for hits, allowed in [([a], {a, c}), ([b], {b, c}), ([a, b], {a, b}), ([a], {a})]:
            out = reader._search_references(s, owner, pid, analysis, None, choices, None, allowed,
                                            [(rid, {}) for rid in hits])
            expected = [evidence] if len(allowed) > 1 else []
            assert all(hit["evidence_ids"] == expected for hit in out)


def test_streamed_sizes_deduplicate_cycles_and_reject_corrupt_edges(materials, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    from vks_api.versioning import object_links
    from vks_api.object_store import CorruptObject
    from vks_api.versioning.storage import _DigestQueue

    _, service, *_ = materials
    with service.db() as s:
        a, b, c, d = [service.objects.put(s, value).hash for value in (b"A", b"B", b"C", b"D")]
        s.flush()
        for key, children in ((a, [b, c]), (b, [a, c, d]), (c, [d] * 4097)):
            s.execute(text("INSERT INTO v5_object_link_set(parent_hash,child_hashes) VALUES(:k,:v)"),
                      {"k": key, "v": bytes.fromhex("".join(children))})

    def sizes(stream):
        with ReadingService(service).db() as s:
            s.info["vks_packed_only"] = True
            return _DigestQueue().extend_roots(s, {a, b}, sizes=True, stream=stream)

    assert sizes(True) == sizes(False)
    assert sizes(True)["objects"] == 4
    with pytest.raises(IntegrityError, match="ck_v5_link_hashes"), service.engine.begin() as conn:
        conn.execute(text("UPDATE v5_object_link_set SET child_hashes=:v WHERE parent_hash=:k"), {"k": c, "v": b"bad"})

    # SQLite already rejects this write. Simulate corruption on read as well.
    decode = object_links.decode_children
    monkeypatch.setattr(object_links, "decode_children", lambda data, **kw: decode(data[:-1], **kw))
    with pytest.raises(CorruptObject):
        sizes(True)


def test_count_indexes_reopen_and_repair_missing_endpoint_index(materials):
    import warnings

    from sqlalchemy.exc import SAWarning
    from vks_api.query_indexes import ensure_sqlite_query_indexes, install_endpoint_indexes

    _, service, *_ = materials
    with service.engine.begin() as conn, warnings.catch_warnings():
        warnings.simplefilter("error", SAWarning)
        conn.exec_driver_sql("DROP INDEX ix_evidence_scope_id")
        for _ in range(2):
            ensure_sqlite_query_indexes(conn)
            install_endpoint_indexes(conn)
        names = {row[1] for row in conn.exec_driver_sql("PRAGMA index_list(evidence)")}
        assert {"ix_vks_evidence_count", "ix_evidence_scope_id"} <= names
