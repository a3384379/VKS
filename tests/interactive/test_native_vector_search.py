"""Native shortlist must reproduce the original exact SQL ranking."""

import math
import random
from array import array
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from vks_api.vector_rag import VectorStore, normalize
from vks_api.vector_search import ExactVectorSearch, decode


def reference(store, revisions, query):
    def dot(blob):
        if not isinstance(blob, bytes) or len(blob) != 4 * len(query):
            return -2.0
        try:
            score = math.sumprod(decode(blob), query)
        except (ValueError, OverflowError):
            return -2.0
        return score if math.isfinite(score) and -1.001 <= score <= 1.001 else -2.0

    import json

    with store.db() as db:
        db.create_function("vks_dot", 1, dot)
        return db.execute(
            "SELECT id,revision,start,content,vks_dot(embedding) AS score FROM chunks "
            "WHERE project='p' AND space='s' AND revision IN (SELECT value FROM json_each(?)) "
            "ORDER BY score DESC LIMIT 36",
            (json.dumps(revisions),),
        ).fetchall()


@pytest.mark.parametrize("dimensions", [64, 512, 3072])
def test_exact_candidates_scores_ties_and_authorized_scope(tmp_path, dimensions):
    rng = random.Random(31)
    store, search = VectorStore(tmp_path), ExactVectorSearch()
    query = decode(normalize([rng.uniform(-1, 1) for _ in range(dimensions)], dimensions))
    random_vectors = [normalize([rng.uniform(-1, 1) for _ in range(dimensions)], dimensions) for _ in range(90)]
    vectors = random_vectors + [random_vectors[0]] * 40
    vectors += [array("f", query).tobytes()] * 3
    vectors += [b"invalid", None, array("f", [float("nan")] * dimensions).tobytes()]
    # Legacy nonnormalized vectors use exactly the original dot semantics.
    vectors += [array("f", [2.0] + [0.0] * (dimensions - 1)).tobytes()]
    with store.db() as db:
        db.executemany(
            "INSERT INTO chunks VALUES ('p','s',?,?,0,'text',?)",
            [(str(i), "r" + str(i % 3), blob) for i, blob in enumerate(vectors)],
        )
    for revisions in [["r0", "r1", "r2"], ["r1"], [], ["missing"]]:
        expected = reference(store, revisions, query)
        assert search.nearest(store, "p", "s", revisions, query) == expected
        # Cached and concurrent reads preserve exact order, including ties.
        with ThreadPoolExecutor(max_workers=8) as pool:
            assert all(
                value == expected
                for value in pool.map(
                    lambda _, revisions=revisions: search.nearest(store, "p", "s", revisions, query), range(16)
                )
            )


def test_rebuild_and_other_store_writes_invalidate_snapshot(tmp_path):
    store, search = VectorStore(tmp_path), ExactVectorSearch()
    blob = normalize([1.0] + [0.0] * 63, 64)
    with store.db() as db:
        db.execute("INSERT INTO chunks VALUES ('p','s','one','r',0,'first',?)", (blob,))
    query = decode(blob)
    assert search.nearest(store, "p", "s", ["r"], query)[0][3] == "first"
    other = VectorStore(tmp_path)
    with other.db() as db:
        db.execute("UPDATE chunks SET content='second' WHERE id='one'")
    assert search.nearest(store, "p", "s", ["r"], query)[0][3] == "second"
    with other.db() as db:
        db.execute("DELETE FROM chunks")
    assert search.nearest(store, "p", "s", ["r"], query) == []


def test_memory_bound_does_not_change_results(tmp_path):
    store, search = VectorStore(tmp_path), ExactVectorSearch(max_bytes=1)
    blob = normalize([1.0] + [0.0] * 63, 64)
    with store.db() as db:
        db.execute("INSERT INTO chunks VALUES ('p','s','one','r',0,'first',?)", (blob,))
    assert search.nearest(store, "p", "s", ["r"], decode(blob)) == reference(store, ["r"], decode(blob))
    assert not search.cache
    for missing in ("empty-a", "empty-b"):
        assert search.nearest(store, "p", "s", [missing], decode(blob)) == []
    assert not search.cache


def test_cold_matrix_builds_coalesce_without_blocking_another_scope(tmp_path, monkeypatch):
    store, search = VectorStore(tmp_path), ExactVectorSearch()
    blob = normalize([1.0] + [0.0] * 63, 64)
    with store.db() as db:
        db.executemany("INSERT INTO chunks VALUES (?, 's', 'one', 'r', 0, 'data', ?)",
                       [(pid, blob) for pid in ("a", "b")])
    warm = search.snapshot(store, "b", "s", ["r"], 64)
    entered, proceed = Event(), Event()
    builds = []
    original = search._read_matrix

    def gated(db, store, pid, *args):
        builds.append(pid)
        entered.set()
        assert proceed.wait(10)
        return original(db, store, pid, *args)

    monkeypatch.setattr(search, "_read_matrix", gated)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(search.snapshot, store, "a", "s", ["r"], 64)
        try:
            assert entered.wait(5)
            same = pool.submit(search.snapshot, store, "a", "s", ["r"], 64)
            other = pool.submit(search.snapshot, store, "b", "s", ["r"], 64)
            assert other.result(timeout=5) is warm
        finally:
            proceed.set()
        assert first.result(timeout=5) is same.result(timeout=5)
    assert builds == ["a"]


def test_other_projects_and_spaces_keep_the_cached_matrix(tmp_path):
    store, search = VectorStore(tmp_path), ExactVectorSearch()
    first = normalize([1.0] + [0.0] * 63, 64)
    changed = normalize([0.0, 1.0] + [0.0] * 62, 64)
    scope = {"expected": {"shared": ("r", 0, "shared")}, "content_hashes": {"shared": "digest"}}
    with store.db() as db:
        store.save_content_vectors(db, "p", "s", {"digest": first})
    snapshot = search.snapshot(store, "p", "s", ["r"], 64, **scope)
    other = VectorStore(tmp_path)
    with other.db() as db:
        other.save_content_vectors(db, "other-project", "s", {"digest": changed})
        other.save_content_vectors(db, "p", "other-space", {"digest": changed})
    assert search.snapshot(store, "p", "s", ["r"], 64, **scope) is snapshot
    with other.db() as db:
        other.save_content_vectors(db, "p", "s", {"digest": changed})
    updated = search.snapshot(store, "p", "s", ["r"], 64, **scope)
    assert updated is not snapshot and updated[0][0][4] == changed
    with other.db() as db:
        db.execute("DELETE FROM content_embeddings WHERE project='p' AND space='s'")
    assert not search.snapshot(store, "p", "s", ["r"], 64, **scope)[0]
