from collections import defaultdict

import pytest
from sqlalchemy import select
from vks_api.models import Analysis
from vks_api.object_store import CorruptObject, ObjectCatalog
from vks_api.service import DomainError, Service
from vks_api.versioning import state_tree
from vks_api.versioning.commits import publish
from vks_api.versioning.models import CommitChange, ProjectCommit, ProjectHead
from vks_api.versioning.object_links import children_of, dependency_edges
from vks_api.versioning.state_tree import Change, StateTree, _prefix


@pytest.fixture
def project(tmp_path):
    service = Service(tmp_path / "版本实验")
    _, actor = service.login(service.bootstrap_token)
    pid = service.create_project(actor, {"key": "versions", "name": "统一版本"}, "new")["id"]
    aid = service.create_analysis(actor, pid, {"name": "Draft"}, "draft")["id"]
    try:
        yield service, actor, pid, aid
    finally:
        service.engine.dispose()


def test_single_commit_updates_only_its_bucket_and_reuses_remaining_entries(project):
    service, actor, pid, aid = project
    original = {"文档甲": "A", "文档乙": "B"}
    with service.db() as s:
        tree = StateTree(service.objects, s)
        rows = {stable_id: tree.put_record(body) for stable_id, body in original.items()}
        first = publish(
            s, service.objects, actor.id, s.get(Analysis, aid), {"documents": rows}, expected=0, kind="import"
        )
    with service.db() as s:
        tree = StateTree(service.objects, s)
        updated = tree.put_record("A 第二版")
        second = publish(
            s,
            service.objects,
            actor.id,
            s.get(Analysis, aid),
            {"documents": {"文档甲": updated, "文档乙": rows["文档乙"]}},
            expected=1,
            kind="edit",
        )
        assert second["parent_id"] == first["commit_id"]
    with service.db() as s:
        tree = StateTree(service.objects, s)
        assert tree.record(tree.find(pid, first["root_hash"], "documents", "文档甲")) == "A"
        assert tree.record(tree.find(pid, second["root_hash"], "documents", "文档甲")) == "A 第二版"
        old, new = (tree._collections(pid, commit["root_hash"])["documents"] for commit in (first, second))
        _, old_mapping = tree._node(old, 0)
        _, new_mapping = tree._node(new, 0)
        assert _prefix("文档甲", 0) != _prefix("文档乙", 0)
        assert old_mapping[_prefix("文档乙", 0)] == new_mapping[_prefix("文档乙", 0)]
        assert list(tree.compare(pid, first["root_hash"], second["root_hash"])) == [
            Change("documents", "文档甲", rows["文档甲"], updated)
        ]
        no_op = publish(
            s,
            service.objects,
            actor.id,
            s.get(Analysis, aid),
            {"documents": {"文档甲": updated}},
            expected=2,
            kind="edit",
        )
        assert no_op["no_op"] and no_op["new_stored_bytes"] == 0 and no_op["commit_id"] == second["commit_id"]
        assert len(s.scalars(select(CommitChange)).all()) == 3
        assert s.get(ProjectHead, pid).projection_generation == 2


def test_split_and_collapse_are_stable_across_batch_order(project, monkeypatch):
    service, _actor, pid, _aid = project
    monkeypatch.setattr(state_tree, "BUCKET_LIMIT", 250)
    same_bucket = defaultdict(list)
    for i in range(4096):
        sid = f"identity-{i}"
        same_bucket[_prefix(sid, 0)].append(sid)
    members = next(group[:9] for group in same_bucket.values() if len(group) >= 9)
    with service.db() as s:
        tree = StateTree(service.objects, s)
        updates = {sid: tree.put_record(sid) for sid in members}
        from_scratch = tree.update(pid, None, {"documents": updates})
        base = tree.update(pid, None, {"documents": {sid: updates[sid] for sid in members[:2]}})
        next_root = base
        for sid in reversed(members[2:]):
            next_root = tree.update(pid, next_root, {"documents": {sid: updates[sid]}})
        assert next_root == from_scratch
        assert dict(tree.items(pid, next_root, "documents")) == updates
        deleted = tree.update(pid, next_root, {"documents": dict.fromkeys(members[2:])})
        assert deleted == base
        assert list(children_of(s, [base]))


def test_conflict_and_rollback_keep_published_pointer_and_closure(project):
    service, actor, pid, aid = project
    with service.db() as s:
        tree = StateTree(service.objects, s)
        initial = tree.put_record({"body": "first"})
        committed = publish(
            s,
            service.objects,
            actor.id,
            s.get(Analysis, aid),
            {"documents": {"doc": initial}},
            expected=0,
            kind="edit",
        )
    with pytest.raises(DomainError, match="工作区版本已变化"), service.db() as s:
        publish(s, service.objects, actor.id, s.get(Analysis, aid), {}, expected=0, kind="edit")
    with pytest.raises(RuntimeError, match="simulated process failure"), service.db() as s:
        tree = StateTree(service.objects, s)
        transient = tree.put_record({"body": "second"})
        publish(
            s,
            service.objects,
            actor.id,
            s.get(Analysis, aid),
            {"documents": {"doc": transient}},
            expected=1,
            kind="edit",
        )
        raise RuntimeError("simulated process failure")
    with service.db() as s:
        head = s.get(ProjectHead, pid)
        assert head.head_commit_id == committed["commit_id"]
        assert len(s.scalars(select(ProjectCommit)).all()) == 1
        assert s.get(ObjectCatalog, transient) is None
        assert all(child != transient for _, child in dependency_edges(s))
        tree = StateTree(service.objects, s)
        assert tree.record(tree.find(pid, committed["root_hash"], "documents", "doc")) == {"body": "first"}


def test_v1_roots_remain_readable_and_compare_to_new_layout(project, monkeypatch):
    service, _actor, pid, _aid = project
    with service.db() as s:
        tree = StateTree(service.objects, s)
        entries = {f"relation-{i}": tree.put_record(i) for i in range(500)}
        with monkeypatch.context() as older:
            older.setattr(state_tree, "FORMAT", state_tree.LEGACY_FORMAT)
            old = tree.update(pid, None, {"relations": entries})
        new = tree.update(pid, None, {"relations": entries})
        assert new != old
        assert dict(tree.items(pid, old, "relations")) == dict(tree.items(pid, new, "relations")) == entries
        assert list(tree.compare(pid, old, new)) == []
        modified = tree.put_record("edited")
        updated = tree.update(pid, old, {"relations": {"relation-0": modified, "relation-1": None}})
        assert tree._root(pid, updated)[0] == state_tree.LEGACY_FORMAT
        assert tree.find_many(pid, updated, "relations", ["relation-0", "relation-1", "absent"]) == {
            "relation-0": modified,
            "relation-1": None,
            "absent": None,
        }
        ids = ["relation-0", "relation-1", "absent", "relation-222"]
        requests = {root: ids for root in (old, new, updated)}
        assert StateTree(service.objects, s).first_items(pid, requests, "relations") == {
            root: next(tree.items(pid, root, "relations")) for root in requests
        }
        assert tree.first_items(pid, requests, "graphs") == {}
        assert StateTree(service.objects, s).find_across(pid, "relations", requests) == {
            root: {key: tree.find(pid, root, "relations", key) for key in ids} for root in requests
        }
        assert list(tree.compare(pid, updated, new)) == [
            Change("relations", "relation-0", modified, entries["relation-0"]),
            Change("relations", "relation-1", None, entries["relation-1"]),
        ]


def test_relation_evidence_chunks_are_shared_and_restore_exact_order(project):
    service, _actor, pid, _aid = project
    with service.db() as s:
        tree = StateTree(service.objects, s)
        proofs = {f"proof-{i:03}": tree.put_record({"excerpt": f"evidence {i}"}) for i in range(81)}
        ids = list(reversed(list(proofs)[:80]))
        before = {"id": "relation-a", "manual_lock": True, "evidence_ids": ids}
        legacy = tree.put_record(before, dependencies=(proofs[key] for key in ids))
        assert tree.put_relation(before, proofs, [], legacy) == legacy

        left = tree.put_relation(before, proofs, [], None)
        right_value = {**before, "id": "relation-b", "evidence_ids": [*ids, "proof-080"]}
        right = tree.put_relation(right_value, proofs, [], None)
        first_parts = tree._load(left)["evidence_parts"]
        second_parts = tree._load(right)["evidence_parts"]
        assert first_parts[:-1] == second_parts[:-1]
        assert first_parts[-1] != second_parts[-1]
        assert proofs[ids[0]] in children_of(s, [first_parts[0]])
        assert proofs["proof-080"] in children_of(s, [second_parts[-1]])
        root = tree.update(pid, None, {"relations": {"a": left, "b": right}})
        assert dict(tree.records(pid, root, "relations")) == {"a": before, "b": right_value}
        assert tree.record(legacy) == before


def test_evidence_text_is_shared_without_merging_its_sources(project):
    service, _actor, pid, _aid = project
    with service.db() as s:
        tree = StateTree(service.objects, s)
        original = "复用的原文摘录。\n" * 1200
        payload = service.objects.put(s, original.encode("utf-8"))
        source = [tree.put_record({"artifact": name}) for name in ("原文甲", "原文乙")]
        left = {"id": "a", "locator": {"line": 3}, "excerpt": original, "claim": "手工证据"}
        right = {**left, "id": "b", "locator": {"line": 17}}
        legacy = tree.put_record(left, dependencies=[source[0]])
        assert tree.put_evidence(left, source[0], legacy) == legacy
        with tree.batch():
            first = tree.put_evidence(left, source[0], None)
            second = tree.put_evidence(right, source[1], None)
        assert first != second
        assert tree._load(first)["text"] == tree._load(second)["text"]
        assert tree._load(first)["text"]["excerpt"] == payload.hash
        assert source[0] in children_of(s, [first])
        assert source[1] in children_of(s, [second])
        root = tree.update(pid, None, {"evidence": {"a": first, "b": second}})
        assert dict(tree.records(pid, root, "evidence")) == {"a": left, "b": right}
        assert tree.record(legacy) == left


def test_packed_dependencies_are_idempotent_and_require_registered_children(project):
    service, _, _, _ = project
    with service.db() as s:
        tree = StateTree(service.objects, s)
        child = tree.put_record("引用原文")
        first = tree.put_record("引用", dependencies=[child])
    with service.db() as s:
        tree = StateTree(service.objects, s)
        assert tree.put_record("引用", dependencies=[child]) == first
        assert list(children_of(s, [first])) == [child]
    with pytest.raises(CorruptObject, match="dependencies are missing"), service.db() as s:
        StateTree(service.objects, s).put_record("无原文", dependencies=["a" * 64])
    with service.db() as s:
        assert set(dependency_edges(s)) == {(first, child)}


def test_read_snapshot_batches_trie_levels_in_original_order(project, monkeypatch):
    from sqlalchemy import event
    from vks_api.reading import ReadingService

    service, _, pid, _ = project
    monkeypatch.setattr(state_tree, "BUCKET_LIMIT", 320)
    with service.db() as session:
        tree = StateTree(service.objects, session)
        entries = {str(i): tree.put_record({"ordinal": i}) for i in range(400)}
        root = tree.update(pid, None, {"entities": entries})
        expected = list(tree.records(pid, root, "entities"))

    with ReadingService(service).db() as session:
        statements = []
        event.listen(session.connection(), "before_cursor_execute", lambda *args: statements.append(args[2]))
        actual = list(StateTree(service.objects, session).records(pid, root, "entities"))
        assert actual == expected
        assert len(actual) == 400
        assert len(statements) < 12
