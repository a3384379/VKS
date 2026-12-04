"""Exercise offline 4.1 conversion, exact rollback data, and old-reader compatibility."""

import hashlib
import sqlite3

import pytest
from sqlalchemy import select
from vks_api.materials import MaterialService
from vks_api.models import Artifact, Evidence, Relation, Release, Revision, uid
from vks_api.reading import ReadingService
from vks_api.service import DomainError, Service
from vks_api.versioning import legacy_projection
from vks_api.versioning.migrate import migrate, verify_directory
from vks_api.versioning.models import LegacyReleaseRoot, ProjectHead, RetentionRoot, RevisionPayload
from vks_api.versioning.service import VersionService
from vks_api.versioning.state_tree import StateTree
from vks_api.versioning.storage import _protected

from tests.interactive import test_business_graphs, test_materials

materials = test_materials.materials
pilot = test_business_graphs.pilot


def test_migration_keeps_exact_legacy_data_when_restarted_after_one_root(tmp_path, monkeypatch):
    source, destination = tmp_path / "legacy", tmp_path / "转换结果 5.0"
    body = "只在正文的可检索词 unique-body-expression。\n" * 4000
    visible = "# 公开规则\n\n" + body
    hidden = "# 私有规则\n\n" + "禁止外泄 hidden-body-expression。\n" * 4000
    legacy = Service(source)
    legacy.catalogue_writes = False
    _, owner = legacy.login(legacy.bootstrap_token)
    pid = legacy.create_project(owner, {"key": "legacy-audit", "name": "旧历史"}, "project")["id"]
    manager = MaterialService(legacy)
    aid = manager.open(owner, pid)["analysis_set_id"]
    packages = [
        test_materials.stage(legacy, owner, manager, pid, aid, "documents", content, filename=path)
        for content, path in [(visible, "public.md"), (hidden, "private.md")]
    ]
    test_materials.activate(legacy, owner, manager, pid, aid, packages)
    docs = {row["path"]: row for row in test_materials.selected(legacy, owner, pid, aid)["documents"]}
    public, private = docs["public.md"], docs["private.md"]
    with legacy.db() as session:
        public_row, private_row = [session.get(Revision, doc["revision_id"]) for doc in (public, private)]
        session.get(Artifact, private_row.artifact_id).sensitivity = "confidential"
        proof = Evidence(
            id=uid(), project_id=pid, analysis_set_id=aid, artifact_id=public_row.artifact_id,
            stable_key="legacy-proof", evidence_kind="declared", content_sha256="0" * 64,
            excerpt=body, claim=body, locator={"line_start": 1},
        )
        session.add(proof)
        session.flush()
        session.add(Relation(
            project_id=pid, analysis_set_id=aid,
            from_revision_id=public_row.id, to_revision_id=private_row.id,
            relation_type="related_to", excluded=True, manual_lock=True,
            evidence_ids=[proof.id], reason="维持原来的排除决定", metadata_json={"legacy_flag": 1},
        ))
        session.add(Relation(
            project_id=pid, analysis_set_id=aid,
            from_revision_id=private_row.id, to_revision_id=public_row.id,
            relation_type="related_to", evidence_ids=[proof.id], reason="原始公开清单关系",
        ))
    first = manager.checkpoint(owner, pid, aid, "最早保存版", "one")
    second = manager.checkpoint(owner, pid, aid, "第二个保存版", "two")
    legacy.engine.dispose()
    source_data = (source / "vks.db").read_bytes()
    assert first["id"] != second["id"]
    assert len(first["manifest"]["relations"]) == 1
    dry_run = migrate(source, destination, dry_run=True)
    assert dry_run["external_payload_candidates"]["entity_revision.content"]["rows"] == 4
    assert dry_run["external_payload_candidates"]["evidence.excerpt"]["rows"] == 3
    assert not destination.exists()
    real_build = legacy_projection.build_legacy_root
    attempted = []

    def interrupt(service, session, release, graph_directory):
        attempted.append(release.id)
        if len(attempted) == 2:
            raise RuntimeError("simulated interruption")
        real_build(service, session, release, graph_directory)

    monkeypatch.setattr(legacy_projection, "build_legacy_root", interrupt)
    with pytest.raises(RuntimeError, match="simulated interruption"):
        migrate(source, destination, dry_run=False)
    assert not destination.exists()
    assert (source / "vks.db").read_bytes() == source_data
    receipt = migrate(source, destination, dry_run=False)
    assert attempted.count(attempted[0]) == 1
    assert receipt["verification"] == verify_directory(destination)
    mapped = {row["id"]: row for row in receipt["verification"]["legacy_release_roots"]}
    assert set(mapped) == {first["id"], second["id"]}
    assert mapped[first["id"]]["graph_coverage"] == "original-state-unrecorded"
    assert (source / "vks.db").read_bytes() == source_data
    with sqlite3.connect(destination / "vks.db") as db:
        assert not db.execute("SELECT 1 FROM entity_revision WHERE length(CAST(content AS BLOB)) > 65536").fetchone()
        assert not db.execute("SELECT 1 FROM evidence WHERE length(CAST(excerpt AS BLOB)) > 65536").fetchone()
    target = Service(destination)
    _, administrator = target.login(target.bootstrap_token)
    versions = VersionService(target)
    try:
        with target.db() as session:
            release = session.get(Release, first["id"])
            assert release.manifest_sha256 == first["manifest_sha256"] and release.manifest_json == first["manifest"]
            mapping = session.get(LegacyReleaseRoot, release.id)
            assert session.get(ProjectHead, pid) is None
            assert session.get(RetentionRoot, ("legacy", release.id)).root_hash == mapping.root_hash
            tree = StateTree(target.objects, session)
            assert tree.record(tree.find(pid, mapping.root_hash, "entities", public["id"]))["id"] == public["revision_id"]
            evidence = dict(tree.records(pid, mapping.root_hash, "evidence"))
            assert next(iter(evidence.values()))["claim"] == body
            frozen_relations = dict(tree.records(pid, mapping.root_hash, "relations"))
            assert len(frozen_relations) == 2
            relation = next(row for row in frozen_relations.values() if row["excluded"])
            assert relation["excluded"] and relation["manual_lock"] and relation["metadata_json"]["legacy_flag"] == 1
            assert set(relation["evidence_ids"]) <= evidence.keys()
            release_proof = session.scalar(select(Evidence).where(Evidence.analysis_set_id == release.analysis_set_id))
            body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
            assert release_proof.external_excerpt_hash == release_proof.external_claim_hash == body_hash
            assert release_proof.excerpt == release_proof.claim == body
            assert body_hash in _protected(target, session)
            assert session.get(RevisionPayload, public["revision_id"]).payload_hash == hashlib.sha256(
                visible.encode("utf-8")
            ).hexdigest()
        assert versions.document(administrator, pid, public["id"], release_id=first["id"])["markdown"] == visible
        token = target.create_token(administrator, pid, {"name": "restricted", "scopes": ["knowledge:read"]})
        reader = target.authenticate(token["token"], "token")
        results = ReadingService(target).search(
            reader, pid, {"release_id": first["id"], "query": "unique-body-expression", "kinds": ["section"]}
        )
        assert results
        denied = ReadingService(target).search(
            reader, pid, {"release_id": first["id"], "query": "hidden-body-expression", "kinds": ["section"]}
        )
        assert not denied
        with pytest.raises(DomainError, match="未找到"):
            versions.document(reader, pid, private["id"], release_id=first["id"])
        saved = versions.save_named(administrator, pid, {"name": "迁移后第一次命名保存"}, 0, "first-v5")
        assert versions.document(administrator, pid, public["id"], release_id=saved["release_id"])["markdown"] == visible
        with target.db() as session:
            relation = session.get(Relation, first["manifest"]["relations"][0]["id"])
            relation.reason = "被修改的旧关系"
        with pytest.raises(DomainError, match="历史数据与状态根不一致"):
            verify_directory(destination)
    finally:
        target.engine.dispose()


def test_migration_maps_only_graphs_anchored_to_each_release(pilot, tmp_path, monkeypatch):
    service = pilot["service"]
    destination = tmp_path.with_name(f"{tmp_path.name}-converted")
    monkeypatch.setenv("VKS_BUSINESS_GRAPH_DIR", str(tmp_path / "unrelated"))
    report = migrate(service.data_dir, destination, dry_run=False, graph_dir=pilot["path"].parent)
    mapped = {row["id"]: row for row in report["verification"]["legacy_release_roots"]}
    original_id, other_id = pilot["scope"]["release_id"], pilot["other_release"]["id"]
    assert mapped[original_id]["graph_coverage"] == "recorded-release-sidecars"
    assert mapped[other_id]["graph_coverage"] == "original-state-unrecorded"
    target = Service(destination)
    try:
        with target.db() as session:
            tree = StateTree(target.objects, session)
            pid = pilot["raw"]["project_id"]
            graphs = dict(tree.records(pid, mapped[original_id]["root_hash"], "graphs"))
            assert list(graphs) == [f"{original_id}/{pilot['raw']['graph_key']}"]
            assert not list(tree.records(pid, mapped[other_id]["root_hash"], "graphs"))
    finally:
        target.engine.dispose()


@pytest.mark.parametrize("marker", [None, "missing", "wrong", "owner"])
def test_verified_migration_can_publish_with_no_room_for_initial_copy(tmp_path, monkeypatch, marker):
    from collections import namedtuple
    from importlib import import_module

    migration = import_module("vks_api.versioning.migrate")
    source, target, scratch = (tmp_path / key for key in ("legacy", "target", "temporary"))
    scratch.mkdir()
    staging = tmp_path / "staging"
    legacy = Service(source)
    legacy.catalogue_writes = False
    _, owner = legacy.login(legacy.bootstrap_token)
    pid = legacy.create_project(owner, {"key": "budget", "name": "Budget test"}, "project")["id"]
    materials = MaterialService(legacy)
    aid = materials.open(owner, pid)["analysis_set_id"]
    package = test_materials.stage(legacy, owner, materials, pid, aid, "documents", "# Budget test\n\nKeep these bytes.")
    test_materials.activate(legacy, owner, materials, pid, aid, [package])
    saved = materials.checkpoint(owner, pid, aid, "Legacy", "saved")
    legacy.engine.dispose()
    original_install = migration._install_directory

    def interrupt(*_args):
        raise RuntimeError("interrupted after verification")

    options = {"snapshot_dir": scratch, "staging_dir": staging}
    with monkeypatch.context() as patch:
        patch.setattr(migration, "_install_directory", interrupt)
        with pytest.raises(RuntimeError, match="interrupted after verification"):
            migrate(source, target, dry_run=False, **options)
    assert not target.exists() and staging.is_dir()
    format_file = staging / "object-storage-format"
    if marker == "missing":
        format_file.unlink()
        with pytest.raises(DomainError, match="格式标记"):
            verify_directory(staging)
    elif marker == "wrong":
        format_file.write_text("wrong-format", encoding="utf-8")
        with pytest.raises(DomainError, match="格式标记"):
            migrate(source, target, dry_run=False, **options)
        assert not target.exists()
        return
    elif marker == "owner":
        (staging / "owner-id").write_text("wrong-instance", encoding="utf-8")
        with pytest.raises(DomainError, match="实例身份"):
            migrate(source, target, dry_run=False, **options)
        assert not target.exists()
        return

    usage = migration.shutil.disk_usage
    usage_result = namedtuple("Usage", "total used free")

    def limited(path):
        if path == tmp_path:
            return usage_result(1024, 1023, 1)
        return usage(path)

    monkeypatch.setattr(migration.shutil, "disk_usage", limited)
    dry_run = migrate(source, target, dry_run=True, **options)
    budget = dry_run["storage_budget"]
    assert budget["target_free_bytes"] == 1 and budget["remaining_target_bytes"] == 0
    assert budget["target_can_continue"] and budget["staged_bytes"] > 0
    assert migration._install_directory is original_install
    result = migrate(source, target, dry_run=False, **options)
    assert result["verification"] == verify_directory(target)
    compact = Service(target)
    try:
        assert compact.catalogue_writes
        from vks_api.versioning.storage import StorageService

        _, owner = compact.login(compact.bootstrap_token)
        storage = StorageService(compact)
        project = storage.version_summary(owner, pid)
        per_release = storage.version_summary(owner, pid, release_id=saved["id"])
        assert project["objects"] == per_release["objects"] > 0
        assert project["raw_bytes"] == per_release["raw_bytes"] > 0
        manager = MaterialService(compact)
        activated = test_materials.stage(compact, owner, manager, pid, aid, "documents", "# 迁移后更新\n\n新内容", filename="after.md")
        outcome = test_materials.activate(compact, owner, manager, pid, aid, [activated])
        assert VersionService(compact).context(owner, pid)["commit_id"] == outcome["storage_write"]["commit_id"]
    finally:
        compact.engine.dispose()
