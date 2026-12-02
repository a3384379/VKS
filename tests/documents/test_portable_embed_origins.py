"""An exported pin keeps its exact isolated source scope in a fresh project instance."""

import json
from io import BytesIO
from uuid import uuid4

import pytest
from PIL import Image
from vks_api.attachments import resolve
from vks_api.document_embeds import document_embeds
from vks_api.interactive import InteractiveKnowledgeService
from vks_api.models import Analysis, Artifact, Release, Revision
from vks_api.reading import ReadingService
from vks_api.service import DomainError, Service

from packages.analyzers.portable_embed_origins import commitment, verified_origin_documents
from packages.analyzers.vks_ingest import BundleError, parse_bundle
from tests.interactive import test_materials
from tests.interactive.test_document_navigation import zip_docs
from tests.interactive.test_materials import activate, stage
from tests.mcp.test_document_references import by_name
from tests.prototype.test_v3_workflow import _upload

materials = test_materials.materials


def test_vksbundle_recovers_pinned_history_and_nested_follow_scope_in_fresh_instance(materials, tmp_path):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    bitmap = BytesIO()
    Image.new("RGB", (10, 10), "#297265").save(bitmap, "PNG")
    artwork = bitmap.getvalue()
    package = zip_docs(
        [
            ("host.md", "# Host\n\n![[Rules#Clause]]"),
            (
                "rules.md",
                "# Rules\n\n## Clause\n\nHistorical rule text.\n\n![[Leaf#Detail]]\n\n![Rule diagram](media/rules.png)",
            ),
            ("media/rules.png", artwork),
            ("leaf.md", "# Leaf\n\n## Detail\n\nHistorical nested text."),
        ]
    )
    activate(
        service,
        owner,
        manager,
        pid,
        aid,
        [
            stage(service, owner, manager, pid, aid, "documents", package, filename="embeds.zip"),
        ],
    )
    docs, version = by_name(service, owner, pid, aid)
    interactive = InteractiveKnowledgeService(service)
    host = interactive.document(owner, pid, docs["Host"]["revision_id"], aid)
    original = manager.checkpoint(owner, pid, aid, "Historical rules", str(uuid4()))
    with ReadingService(service).db() as s:
        [initial] = document_embeds(service, s, owner, s.get(Analysis, aid), None, host["revision_id"])["items"]
    target = initial["target"]
    service.save_document(
        owner,
        docs["Host"]["id"],
        {
            "analysis_set_id": aid,
            "base_revision_id": host["revision_id"],
            "markdown": host["content"],
            "expected_selection_version": version,
            "embed_patches": [
                {
                    "op": "set",
                    "mode": "pinned",
                    "embed_id": initial["embed_id"],
                    "reference_id": initial["reference_id"],
                    "target": {
                        **{
                            key: target[key]
                            for key in (
                                "document_key",
                                "section_key",
                                "document_revision_id",
                                "section_revision_id",
                            )
                        },
                        "release_id": original["id"],
                    },
                }
            ],
        },
        str(host["row_version"]),
    )
    for name in ("Rules", "Leaf"):
        doc = interactive.document(owner, pid, docs[name]["revision_id"], aid)
        service.save_document(
            owner,
            docs[name]["id"],
            {
                "analysis_set_id": aid,
                "base_revision_id": doc["revision_id"],
                "markdown": doc["content"].replace("Historical", "Current"),
            },
            str(doc["row_version"]),
        )

    with service.db() as s:
        historical = s.get(Revision, target["document_revision_id"])
        s.get(Artifact, historical.artifact_id).sensitivity = "confidential"
    frozen = manager.checkpoint(owner, pid, aid, "Host export", str(uuid4()))
    job = service.export(
        owner, pid, {"release_id": frozen["id"], "format": "vksbundle", "include_source": True}, str(uuid4())
    )
    service.process_job(job["id"])
    completed = service.get_job(owner, job["id"])
    assert completed["state"] == "succeeded", completed.get("error")
    raw, _ = service.download_export(owner, pid, job["id"])
    parsed = parse_bundle(raw, "material-0")
    assert parsed.manifest["documentEmbedsManifest"]
    sidecar_path = parsed.manifest["documentEmbedsManifest"]["path"]
    manifest = json.loads(next(row for row in parsed.artifacts if row["path"] == sidecar_path)["content"])
    [portable_origin] = manifest["origins"]
    changed = next(row for row in portable_origin["documents"] if row["title"] == "Rules")
    changed["assets"][0]["base64"] = "Y2hhbmdlZA=="
    portable_origin["archive_sha256"] = commitment(portable_origin)
    with pytest.raises(BundleError, match="源的正文、位置或依赖摘要"):
        verified_origin_documents(manifest["origins"])

    destination = Service(tmp_path / "independent-instance")
    try:
        _, principal = destination.login(destination.bootstrap_token)
        dest = destination.create_project(principal, {"key": "material-0", "name": "Fresh instance"}, "project")["id"]
        uploaded = _upload(destination, principal, dest, raw, "source.vksbundle.zip")
        restore = destination.import_bundle(principal, dest, {"kind": "bundle", "artifact_ids": [uploaded]}, "restore")
        destination.process_job(restore["id"])
        restored = destination.get_job(principal, restore["id"])
        assert restored["state"] == "succeeded", restored.get("error")
        dst_aid = restored["result"]["analysis_set_id"]
        dst_interactive = InteractiveKnowledgeService(destination)
        active = dst_interactive.catalog(principal, dest, dst_aid)
        by_title = {row["name"]: row for row in active["documents"]}
        dst_host = by_title["Host"]
        doc = dst_interactive.document(principal, dest, by_title["Rules"]["revision_id"], dst_aid)
        assert "Current rule text." in doc["content"]
        assert destination.releases(principal, dest) == []
        work = destination.workspace(principal, dest)
        assert work["selected_analysis_set"]["id"] == dst_aid
        assert [row["id"] for row in work["analysis_sets"]] == [dst_aid]
        assert not destination.get_project(principal, dest).get("current_release_id")

        with ReadingService(destination).db() as s:
            analysis = s.get(Analysis, dst_aid)
            [pinned] = document_embeds(destination, s, principal, analysis, None, dst_host["revision_id"])["items"]
            origin = s.get(Release, pinned["target"]["source_scope"]["release_id"])
            assert origin.manifest_json["portable_embed_origin"]["manifest_sha256"] == original["manifest_sha256"]
        assert pinned["resolution_status"] == "resolved"
        assert pinned["target"]["document_revision_id"] != target["document_revision_id"]
        assert pinned["target"]["section_revision_id"] != target["section_revision_id"]
        assert "Historical rule text." in pinned["markdown"]
        [nested] = pinned["dependencies"]
        assert nested["mode"] == "follow_scope"
        assert "Historical nested text." in nested["markdown"]
        assert nested["target"]["source_scope"]["release_id"] == origin.id
        source = dst_interactive.document(
            principal, dest, pinned["target"]["document_revision_id"], release_id=origin.id
        )
        assert source["sections"][1]["revision_id"] == pinned["target"]["section_revision_id"]
        assert "Historical rule text." in source["content"]
        origin_catalog = dst_interactive.catalog(principal, dest, release_id=origin.id)
        assert {entry["name"] for entry in origin_catalog["documents"]} == {"Rules", "Leaf"}
        assets, mime, _, _ = resolve(
            destination,
            principal,
            pinned["target"]["document_id"],
            pinned["target"]["document_revision_id"],
            "media/rules.png",
            release_id=origin.id,
        )
        assert assets == artwork and mime == "image/png"

        durable = destination.save_snapshot(principal, dest, {"analysis_set_id": dst_aid}, "static")
        assert durable["release_no"] == "v1"
        assert [row["id"] for row in destination.releases(principal, dest)] == [durable["id"]]
        reader = destination.authenticate(
            destination.create_token(
                principal,
                dest,
                {
                    "name": "reader",
                    "scopes": ["knowledge:read"],
                },
            )["token"],
            "token",
        )
        with pytest.raises(DomainError, match="未找到"):
            dst_interactive.document(reader, dest, pinned["target"]["document_revision_id"], release_id=origin.id)
        with destination.db() as s:
            restored = s.get(Revision, pinned["target"]["document_revision_id"])
            assert s.get(Artifact, restored.artifact_id).sensitivity == "confidential"
    finally:
        destination.engine.dispose()
