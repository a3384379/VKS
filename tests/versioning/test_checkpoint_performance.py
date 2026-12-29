"""The optimized save must have the same immutable state as a locked full projection."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import select, text
from vks_api.models import Analysis, Idempotency, Release
from vks_api.reading import ReadingService
from vks_api.service import Actor, DomainError
from vks_api.versioning import checkpoint, graphs
from vks_api.versioning.models import ProjectHead
from vks_api.versioning.projection import WorkspaceProjection
from vks_api.versioning.state_tree import StateTree

from tests.versioning import test_graph_auto_evolution as fixture

materials, pilot, auto = fixture.materials, fixture.pilot, fixture.auto
pytestmark = pytest.mark.parametrize("auto", ["gap"], indirect=True)


def watch(monkeypatch):
    calls = []
    original = graphs.review_graph_gap_statuses

    def review(service, s, *args):
        calls.append(bool(s.info.get("vks_read_only")))
        return original(service, s, *args)

    monkeypatch.setattr(graphs, "review_graph_gap_statuses", review)
    return calls


def test_checkpoint_reviews_outside_lock_and_replay_skips_all_preparation(auto, monkeypatch):
    case, pid, aid, _, _, versions, prior = auto
    service, actor = case["service"], case["owner"]
    form = {"name": "repeat", "analysis_set_id": aid, "expected_documents": []}
    calls = watch(monkeypatch)
    projections = []
    original = WorkspaceProjection.changes

    def observe(self, **kwargs):
        projections.append(self.checking)
        return original(self, **kwargs)

    monkeypatch.setattr(WorkspaceProjection, "changes", observe)
    saved = versions.save_workspace(actor, pid, form, "repeat")
    assert saved["root_hash"] == prior["root_hash"]
    assert versions.save_workspace(actor, pid, form, "repeat") == saved
    assert calls == [True]
    assert projections == [True]
    with service.db() as s:
        control = versions.save_workspace(actor, pid, form, "locked", session=s)
    assert calls == [True, False]
    assert projections == [True, False]
    assert saved["commit_id"] == control["commit_id"]


@pytest.mark.parametrize("change", ["commit", "rollback", "other_project"])
def test_concurrent_editor_yields_only_the_speculative_projection(auto, monkeypatch, change):
    from vks_api.versioning.tracking import track_document

    case, pid, aid, _, _, versions, prior = auto
    service, actor = case["service"], case["owner"]
    with service.Session() as s:
        current = s.get(Analysis, aid).selection_version
    form = {"name": "interrupt", "analysis_set_id": aid, "expected_selection_version": current}
    monkeypatch.setattr(service, "_v5_checked_projection", None, raising=False)
    revisions = WorkspaceProjection._revisions
    review = graphs.review_graph_gap_statuses
    scans = []

    def edit():
        if change == "other_project":
            checkpoint.note_document_edit(service, "unrelated")
            return
        with service.db() as s:
            track_document(service, s, pid, aid)
            s.execute(text("UPDATE analysis_set SET selection_version=selection_version+1 WHERE id=:aid"), {"aid": aid})
            if change == "rollback":
                raise RuntimeError("cancel edit")

    def interrupt(service, s, *args):
        result = review(service, s, *args)
        if s.info.get("vks_read_only"):
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(edit)
                if change == "rollback":
                    with pytest.raises(RuntimeError, match="cancel edit"):
                        future.result(timeout=5)
                else:
                    future.result(timeout=5)
        return result

    def scan(self):
        scans.append(self.checking)
        return revisions(self)

    monkeypatch.setattr(graphs, "review_graph_gap_statuses", interrupt)
    monkeypatch.setattr(WorkspaceProjection, "_revisions", scan)
    if change == "commit":
        with pytest.raises(DomainError) as exc:
            versions.save_workspace(actor, pid, form, "interrupt")
        assert exc.value.status == 412 and not scans
        with service.Session() as s:
            assert not s.scalar(select(Release).filter_by(project_id=pid, change_note="interrupt"))
        return
    saved = versions.save_workspace(actor, pid, form, "interrupt")
    assert saved["root_hash"] == prior["root_hash"]
    assert scans == [change == "other_project"]


@pytest.mark.parametrize("change", ["raw", "sidecar", "selection"])
def test_checkpoint_discards_raced_review_and_rechecks_barriers(auto, monkeypatch, change):
    case, pid, aid, _, _, versions, prior = auto
    service, actor = case["service"], case["owner"]
    with service.Session() as s:
        current = s.get(Analysis, aid).selection_version
    form = {"name": "race", "analysis_set_id": aid, "expected_selection_version": current}
    calls = watch(monkeypatch)
    original = checkpoint._prepare
    files = []
    monkeypatch.setattr(checkpoint, "sidecar_stamp", lambda *_: tuple(files))

    def advance():
        if change == "sidecar":
            files.append("new")
        else:
            # Commit from another connection without moving the workspace head.
            field = "selection_version=selection_version+1" if change == "selection" else "ruleset_version='raced'"
            with service.db() as s:
                s.execute(text(f"UPDATE analysis_set SET {field} WHERE id=:aid"), {"aid": aid})

    def prepare(*args):
        result = original(*args)
        assert result
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(advance).result(timeout=5)
        return result

    monkeypatch.setattr(checkpoint, "_prepare", prepare)
    if change == "selection":
        with pytest.raises(DomainError) as exc:
            versions.save_workspace(actor, pid, form, "race")
        assert exc.value.status == 412
        with service.Session() as s:
            assert not s.scalar(select(Idempotency).filter_by(project_id=pid, key="race"))
        return
    saved = versions.save_workspace(actor, pid, form, "race")
    assert calls == [True, False]
    assert (saved["root_hash"] != prior["root_hash"]) == (change == "raw")
    if change == "raw":
        with ReadingService(service).db() as s:
            tree = StateTree.for_read(service.objects, s)
            assert tree.record(tree.find(pid, saved["root_hash"], "workspace", "settings"))["ruleset_version"] == "raced"


def test_checkpoint_detects_uncaptured_changes_and_forbids_partial_scope(auto, monkeypatch):
    case, pid, aid, _, _, versions, prior = auto
    service, actor = case["service"], case["owner"]
    form = {"name": "uncaptured", "analysis_set_id": aid, "expected_documents": []}
    with service.engine.begin() as connection:
        connection.execute(text("UPDATE analysis_set SET ruleset_version='new' WHERE id=:aid"), {"aid": aid})
    calls = watch(monkeypatch)
    limited = Actor(actor.id, frozenset({"knowledge:read", "knowledge:edit"}), True)
    with pytest.raises(DomainError):
        versions.save_workspace(limited, pid, form, "uncaptured")
    assert not calls
    saved = versions.save_workspace(actor, pid, form, "uncaptured")
    assert saved["root_hash"] != prior["root_hash"]
    assert calls == [True]
    with service.db() as s:
        assert WorkspaceProjection(service, s, s.get(Analysis, aid), s.get(ProjectHead, pid)).changes() == {}


def test_stale_document_pin_fails_before_graph_projection(auto, monkeypatch):
    from vks_api.models import Entity, Selection, uid

    case, pid, aid, _, _, versions, _ = auto
    with case["service"].Session() as s:
        document = s.scalar(select(Entity.id).join(Selection, Selection.entity_id == Entity.id).where(
            Selection.analysis_set_id == aid, Entity.type == "document",
        ))
    assert document
    calls = watch(monkeypatch)
    form = {"name": "stale", "analysis_set_id": aid,
            "expected_documents": [{"document_id": document, "revision_id": uid()}]}
    with pytest.raises(DomainError) as exc:
        versions.save_workspace(case["owner"], pid, form, "stale")
    assert exc.value.status == 412 and not calls


def test_revoke_during_read_phase_prevents_save_and_receipt(auto, monkeypatch):
    case, pid, aid, _, _, versions, _ = auto
    service, owner = case["service"], case["owner"]
    credential = service.create_token(owner, pid, {
        "name": "snapshot", "scopes": ["knowledge:read", "knowledge:edit", "trace:read", "source:read"],
    })
    actor = service.authenticate(credential["token"], "token")
    original = checkpoint._prepare

    def prepare(*args):
        result = original(*args)
        assert result
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(service.revoke_token, owner, pid, credential["id"]).result(timeout=5)
        return result

    monkeypatch.setattr(checkpoint, "_prepare", prepare)
    form = {"name": "revoked", "analysis_set_id": aid, "expected_documents": []}
    with pytest.raises(DomainError) as exc:
        versions.save_workspace(actor, pid, form, "revoked")
    assert exc.value.status == 401
    with service.Session() as s:
        assert not s.scalar(select(Release).filter_by(project_id=pid, change_note="revoked"))
        assert not s.scalar(select(Idempotency).filter_by(project_id=pid, key="revoked"))


def test_concurrent_names_and_retry_keep_one_root_and_two_receipts(auto, monkeypatch):
    case, pid, aid, _, _, versions, prior = auto
    actor, barrier = case["owner"], Barrier(3, timeout=10)
    calls = watch(monkeypatch)

    def save(key):
        barrier.wait()
        form = {"name": key, "analysis_set_id": aid, "expected_documents": []}
        return versions.save_workspace(actor, pid, form, key)

    with ThreadPoolExecutor(max_workers=3) as executor:
        left, right, retry = executor.map(save, ("left", "right", "left"))
    assert retry == left
    assert left["release_id"] != right["release_id"]
    assert left["root_hash"] == right["root_hash"] == prior["root_hash"]
    assert calls == [True, True]
    with case["service"].Session() as s:
        assert len(s.scalars(select(Idempotency).where(
            Idempotency.project_id == pid, Idempotency.key.in_(["left", "right"]),
        )).all()) == 2


def test_origin_key_lookup_is_scoped_and_iteration_checks_every_member(auto, monkeypatch):
    case, pid, _, _, _, _, prior = auto
    service, actor = case["service"], case["owner"]
    reader = ReadingService(service)
    with reader.db() as s:
        analysis, saved = reader.baseline(s, actor, pid, release_id=prior["release_id"], graph=True)
        expected, _ = reader.selections(s, analysis, saved)
    observed = []
    original = StateTree.records

    def records(self, project, root, collection):
        observed.append(collection)
        yield from original(self, project, root, collection)

    monkeypatch.setattr(StateTree, "records", records)
    with reader.db() as s:
        _, saved = reader.baseline(s, actor, pid, release_id=prior["release_id"], graph=True)
        scoped = saved.origin_selections
        key = next(iter(expected))
        assert scoped.get(key) == expected[key] and scoped.get("absent") is None
        assert "entities" not in observed and "selections" not in vars(saved)
        assert dict(scoped) == expected


def test_checkpoint_reuse_rechecks_raw_changes_and_files(auto, monkeypatch):
    from vks_api.models import Evidence, Revision, Selection, uid

    case, pid, aid, _, _, versions, _ = auto
    service, actor = case["service"], case["owner"]
    proof = uid()
    with service.db() as s:
        revision = s.scalar(select(Revision).join(Selection, Selection.entity_revision_id == Revision.id)
                            .where(Selection.analysis_set_id == aid, Revision.artifact_id.is_not(None)))
        source = service.objects.put(s, b"a" * 100000).hash
        s.add(Evidence(id=proof, project_id=pid, analysis_set_id=aid, artifact_id=revision.artifact_id,
                       stable_key=proof, evidence_kind="manual", content_sha256=source,
                       external_excerpt_hash=source, claim="original"))

    calls, reads = [], []
    original, read = WorkspaceProjection._revisions, service.objects.read

    def check(self):
        calls.append(self.checking)
        return original(self)

    def observed(key, **kwargs):
        if key == source:
            reads.append(key)
        return read(key, **kwargs)

    monkeypatch.setattr(WorkspaceProjection, "_revisions", check)
    monkeypatch.setattr(service.objects, "read", observed)

    def save(key):
        return versions.save_workspace(actor, pid, {"name": key, "analysis_set_id": aid, "expected_documents": []}, key)

    before = save("first")
    assert calls == [True] and reads
    reads.clear()
    assert save("second")["root_hash"] == before["root_hash"]
    assert calls == [True] and reads

    # A raw update does not change selection, head, row counts or artifact.
    with service.engine.begin() as connection:
        connection.execute(text("UPDATE evidence SET claim='changed' WHERE id=:proof"), {"proof": proof})
    after = save("third")
    assert calls == [True, True, False]
    assert after["root_hash"] != before["root_hash"]
    with ReadingService(service).db() as s:
        tree = StateTree.for_read(service.objects, s)
        for result, claim in ((before, "original"), (after, "changed")):
            value = tree.record(tree.find(pid, result["root_hash"], "evidence", proof))
            assert value["claim"] == claim and value["excerpt"] == "a" * 100000


def test_source_preload_resolves_payloads_in_one_query_without_skipping_unavailable_sources(auto):
    from sqlalchemy import event
    from vks_api.models import Artifact, uid
    from vks_api.object_store import ContentUnavailable, CorruptObject, ObjectCatalog
    from vks_api.versioning.projection import _NeedsWrite

    case, pid, aid, *_ = auto
    service = case["service"]
    with service.Session() as s:
        available = service.objects.put(s, b"available-source").hash
        quarantined = service.objects.put(s, b"quarantined-source").hash
        s.get(ObjectCatalog, quarantined).state = "quarantined"
        missing = "f" * 64
        sources = {}
        for index, key in enumerate((available, available, quarantined, missing)):
            row = Artifact(id=uid(), snapshot_id=uid(), project_id=pid, relative_path=f"doc-{index}.md",
                           kind="markdown", object_key=key, sha256=key, size_bytes=16)
            s.add(row)
            sources[row.id] = key
        s.flush()
        analysis, head = s.get(Analysis, aid), s.get(ProjectHead, pid)
        projection = WorkspaceProjection(service, s, analysis, head, checking=True)
        queries = []
        connection = s.connection()

        def record(conn, cursor, sql, params, context, many):
            queries.append(sql)

        event.listen(connection, "before_cursor_execute", record)
        try:
            projection._preload_artifacts(sources)
        finally:
            event.remove(connection, "before_cursor_execute", record)
        assert len(queries) == 1
        assert projection.artifact_rows.keys() == sources.keys()
        assert projection.available_payloads == {available}
        for identity, key in sources.items():
            if key != available:
                with pytest.raises(_NeedsWrite):
                    projection._artifact(identity)
        with pytest.raises(CorruptObject):
            projection._preload_artifacts([uid()])
        full = WorkspaceProjection(service, s, analysis, head)
        full._preload_artifacts(sources)
        with pytest.raises(ContentUnavailable):
            full._artifact(next(k for k, value in sources.items() if value == quarantined))
