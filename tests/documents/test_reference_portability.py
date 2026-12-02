"""Exact source spelling and unavailable bindings survive portable exchange."""

import json
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

import pytest
from sqlalchemy import select
from vks_api.document_references import DocumentReferenceService, signature
from vks_api.documents import DocumentService
from vks_api.models import Artifact, Entity, Revision, Selection
from vks_api.project_tools import DocumentWrite, ProjectTools
from vks_api.service import Service

from packages.analyzers.document_references import declarations_for_links, extract
from packages.analyzers.reference_bundle import attach_reference_manifest
from packages.analyzers.vks_ingest import BundleError, canonical_json
from tests.interactive import test_materials
from tests.interactive.test_document_navigation import zip_docs
from tests.interactive.test_materials import activate, stage
from tests.mcp.test_document_references import by_name
from tests.prototype.test_v3_workflow import _upload

materials = test_materials.materials


def test_static_containers_and_spelling_in_inline_and_reference_link_destinations():
    markdown = (
        "# Source 🐈\r\n\r\n"
        '<div id="container">\r\n'
        '<nav><a title="href=bogus.md" HREF = "A&amp;B.md#two-parts">🪶 detail</a></nav>\r\n'
        '<code><a id="fake" href="literal.md">sample</a></code>\r\n'
        '<pre><a href="pre.md">pre</a></pre>\r\n'
        "</div>\r\n\r\n"
        'text <code>[literal](no.md) <a href="ignore.md">ignore</a></code> '
        r"[use](A\&B.md#two-parts) [first][ref] [ref][] [ref]"
        "\r\n\r\n"
        '[ref]:\r\n  <A&#38;B.md#two-parts> "title"\r\n'
    )
    rows, anchors = extract(markdown, "source.md")
    assert anchors == {"container": [3]}
    assert [row["raw_href"] for row in rows] == [
        "A&amp;B.md#two-parts",
        r"A\&B.md#two-parts",
        *(["A&#38;B.md#two-parts"] * 3),
    ]
    assert {row["href"] for row in rows} == {"A&B.md#two-parts"}
    assert [row["role"] for row in rows] == ["navigation", *(["content"] * 4)]
    spans = [markdown[row["source_range"]["start_offset"] : row["source_range"]["end_offset"]] for row in rows]
    assert spans[0] == '<a title="href=bogus.md" HREF = "A&amp;B.md#two-parts">🪶 detail</a>'
    assert spans[2:] == ["[first][ref]", "[ref][]", "[ref]"]
    for row in rows[2:]:
        definition = row["definition_range"]
        assert markdown[definition["start_offset"] : definition["end_offset"]].startswith("[ref]:\r\n  <A&#38;B.md")


def test_old_sidecars_migrate_verified_occurrences_only():
    source = (
        '# Source\n\n<div><a href="A&amp;B.md">new</a></div>\n\n'
        'text <code><a href="no.md">sample</a></code> [kept](A&amp;B.md)\n'
    )
    digest = sha256(source.encode()).hexdigest()
    rows = declarations_for_links(extract(source, "src.md", legacy=True)[0], "source", lambda _: None)
    assert [r["href"] for r in rows] == ["no.md", "A&B.md"]
    rows[1].update(excluded=True)
    sidecar = {"version": 1, "artifact_sha256": digest, "markdown_sha256": digest, "declarations": rows}
    document = {
        "type": "document",
        "stable_key": "source",
        "artifact_path": "src.md",
        "content": source,
        "metadata": {},
    }
    manifest = {"documents": [{"documentKey": "source", "artifactPath": "src.md", "sidecar": sidecar}]}
    artifacts = {"src.md": {"sha256": digest}}

    attach_reference_manifest(manifest, artifacts, [document])
    upgraded = document["metadata"]["reference_sidecar"]
    assert upgraded["parser_version"] == 3
    new, kept = upgraded["declarations"]
    assert [new["raw_href"], kept["raw_href"]] == ["A&amp;B.md"] * 2
    assert new["binding"] is None and new["link_text"] == "new"
    assert kept["id"] == rows[1]["id"] and kept["excluded"]
    assert all(r["id"] != rows[0]["id"] for r in upgraded["declarations"])
    assert document["metadata"]["reference_sidecar_sha256"] == sha256(canonical_json(upgraded)).hexdigest()
    rows[1]["source_range"]["end_offset"] -= 1
    with pytest.raises(BundleError, match="文档引用声明"):
        attach_reference_manifest(manifest, artifacts, [document])


@pytest.mark.parametrize(("expected", "missing_basis"), [("out_of_scope", False), ("out_of_scope", True), ("unavailable", False)])
def test_bundle_roundtrip_unavailable_explicit_section_ignores_original_selector(materials, tmp_path, expected, missing_basis):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    public = stage(
        service,
        owner,
        manager,
        pid,
        aid,
        "documents",
        zip_docs([("source.md", b"# Source\n\n[public target](B.md)"), ("B.md", b"# Public B")]),
        filename="public.zip",
    )
    hidden = stage(service, owner, manager, pid, aid, "documents", "# Private C\n\n## Secret target", filename="C.md")
    activate(service, owner, manager, pid, aid, [public, hidden])
    docs, selection = by_name(service, owner, pid, aid)
    source, target = docs["Source"], docs["Private C"]
    detail = service.get_document(owner, source["id"], source["revision_id"])
    target_section = service.get_document(owner, target["id"], target["revision_id"])["sections"][1]
    api = DocumentReferenceService(service)
    query = {"analysis_set_id": aid, "document_id": source["id"], "revision_id": source["revision_id"]}
    [original] = api.query(owner, pid, query)["items"]
    assert original["target_document_id"] == docs["Public B"]["id"]
    changed = ProjectTools(service).save_document(
        owner,
        pid,
        DocumentWrite(
            analysis_set_id=aid,
            document_id=source["id"],
            base_revision_id=source["revision_id"],
            row_version=detail["row_version"],
            markdown=detail["markdown"],
            expected_selection_version=selection,
            reference_patches=[
                {
                    "op": "bind",
                    "reference_id": original["reference_id"],
                    "expected_source_declaration_sha256": original["source_declaration_sha256"],
                    "target": {
                        "document_revision_id": target["revision_id"],
                        "section_revision_id": target_section["entity_revision_id"],
                    },
                }
            ],
        ),
        "override",
    )

    # Synthesize an additional legal sidecar-only declaration through an immutable
    # revision. Its label, selector and target keys must not identify C after export.
    with service.db() as session:
        prior = session.get(Revision, changed["entity_revision_id"])
        meta = deepcopy(prior.metadata_json)
        sidecar = meta["reference_sidecar"]
        [overridden] = sidecar["declarations"]
        synthetic = dict(
            overridden,
            id="sidecar-only",
            occurrence_key="sidecar-occurrence",
            source_range=None,
            origin="explicit_binding",
            href="vks:document/" + overridden["binding"]["document_key"],
            raw_href="Private C / Secret target",
            link_text="Secret target",
        )
        if missing_basis:
            synthetic["basis_target_content_sha256"] = None
        sidecar["declarations"].append(synthetic)
        meta["reference_sidecar_sha256"] = signature(sidecar)
        revised = DocumentService(service)._revision(
            session,
            session.get(Entity, source["id"]),
            session.get(Artifact, prior.artifact_id),
            prior.name,
            prior.content,
            prior.locator,
            meta,
        )
        choice = session.scalar(
            select(Selection).where(Selection.analysis_set_id == aid, Selection.entity_id == source["id"])
        )
        choice.entity_revision_id = revised.id
        hidden_keys = set(overridden["binding"].values())
    if expected == "out_of_scope":
        activate(service, owner, manager, pid, aid, remove=[hidden["package_id"]])
    else:
        with service.db() as session:
            revision = session.get(Revision, target["revision_id"])
            snapshot = session.get(Artifact, revision.artifact_id).snapshot_id
            for art in session.scalars(select(Artifact).where(Artifact.snapshot_id == snapshot)):
                art.sensitivity = "confidential"
    source = by_name(service, owner, pid, aid)[0]["Source"]
    release = manager.checkpoint(owner, pid, aid, "Removed target", "freeze")
    refs = api.query(
        owner, pid, {"release_id": release["id"], "document_id": source["id"], "revision_id": source["revision_id"]}
    )["items"]
    visible_states = {expected, "missing_document"} if missing_basis else {expected}
    assert {r["resolution_status"] for r in refs} == ({"resolved"} if expected == "unavailable" else visible_states)
    assert {r["target_kind"] for r in refs} == {"section"}

    token = service.create_token(owner, pid, {"name": "portable", "scopes": ["knowledge:read", "knowledge:export"]})[
        "token"
    ]
    headers = {"Authorization": "Bearer " + token}
    scope = {"release_id": release["id"]}
    query = {**scope, "document_id": source["id"], "revision_id": source["revision_id"]}
    for action, body in (("query", query), ("check", scope)):
        visible = web.post(f"/api/v4/projects/{pid}/document-references/{action}", json=body, headers=headers)
        assert visible.status_code == 200, visible.text
        items = visible.json()["data"]["items"]
        assert {row["resolution_status"] for row in items} == visible_states
        sidecar_item = next(row for row in items if row["source_range"] is None)
        assert sidecar_item["link_text"] == "" and sidecar_item["raw_href"] == "(unavailable)"
        assert not any(key in visible.text for key in hidden_keys | {"Private C", "Secret target"})
        assert any(row["source_range"] and row["raw_href"] == overridden["raw_href"] for row in items)

    from vks_api.document_references import reference_extension
    from vks_api.models import Release

    principal = service.authenticate(token)
    with service.db() as session:
        extension = reference_extension(service, session, principal, session.get(Release, release["id"]))
        assert not any(key in json.dumps(extension) for key in hidden_keys | {"Private C", "Secret target"})
    export = web.post(
        f"/api/v3/projects/{pid}/interactive/tools/export",
        json={"release_id": release["id"], "format": "vksbundle"},
        headers={**headers, "Idempotency-Key": "portable"},
    )
    assert export.status_code == 202, export.text
    job_id = export.json()["data"]["id"]
    service.process_job(job_id)
    result = service.get_job(owner, job_id)
    assert result["state"] == "succeeded", result
    response = web.get(result["result"]["download_url"], headers=headers)
    assert response.status_code == 200, response.text
    with ZipFile(BytesIO(response.content)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        portable = archive.read(manifest["documentReferencesManifest"]["path"]).decode()
        assert not any(key in portable for key in hidden_keys | {"Private C", "Secret target"})
        [doc] = json.loads(portable)["documents"]
        assert all(
            row["binding"] == {"status": expected, "target_kind": "section"}
            and row["basis_target_content_sha256"] is None
            for row in doc["sidecar"]["declarations"]
        )

    restored = Service(tmp_path / "recipient")
    try:
        _, principal = restored.login(restored.bootstrap_token)
        dest = restored.create_project(principal, {"key": "material-0", "name": "copy"}, "create")["id"]
        uploaded = _upload(restored, principal, dest, response.content, "copy.vksbundle.zip")
        job_id = restored.import_bundle(principal, dest, {"kind": "bundle", "artifact_ids": [uploaded]}, "restore")[
            "id"
        ]
        restored.process_job(job_id)
        result = restored.get_job(principal, job_id)
        assert result["state"] == "succeeded", result
        scope = {"analysis_set_id": result["result"]["analysis_set_id"]}
        restored_docs, _ = by_name(restored, principal, dest, scope["analysis_set_id"])
        read = DocumentReferenceService(restored)

        def references(title, direction):
            doc = restored_docs[title]
            return read.query(
                principal, dest, dict(scope, document_id=doc["id"], revision_id=doc["revision_id"], direction=direction)
            )["items"]

        rows = references("Source", "outgoing")
        assert {r["reference_id"] for r in rows} == {"sidecar-only", original["reference_id"]}
        assert all(
            r["resolution_status"] == expected
            and r["target_kind"] == "section"
            and r["binding_origin"] == "explicit"
            and r["target_document_id"] is None
            for r in rows
        )
        assert references("Public B", "incoming") == []
    finally:
        restored.engine.dispose()


def test_previous_dollar_syntax_migrates_edits_by_occurrence_even_when_rows_are_reordered():
    from packages.analyzers.reference_bundle import _verified_sidecar

    href = "vks:document/规则"
    source = f"🪶 $[literal](r.md)$，准确 [real](r.md) 以及 <{href}> 与 <{href}>。"

    def section_at(_):
        return None

    rows = declarations_for_links(extract(source, "src.md", previous_syntax=True)[0], "source", section_at)
    assert len(rows) == 4 and all(row["source_range"] is None for row in rows[-2:])
    rows[2]["excluded"] = True
    old = {"parser_version": 2, "declarations": list(reversed(rows))}
    migrated = _verified_sidecar(old, source, "src.md", "source", section_at)
    assert migrated["parser_version"] == 3
    real, first, second = migrated["declarations"]
    assert real["id"] == rows[1]["id"]
    assert first["id"] == rows[2]["id"] and first["excluded"]
    assert second["id"] == rows[3]["id"] and not second["excluded"]
    assert first["source_range"]["start_offset"] == source.index(f"<{href}>")
    assert second["source_range"]["start_offset"] == source.rindex(f"<{href}>")
    with pytest.raises(BundleError):
        _verified_sidecar(dict(old, parser_version=3), source, "src.md", "source", section_at)
    rows[2]["id"] = "ref-made-up"
    with pytest.raises(BundleError):
        _verified_sidecar(old, source, "src.md", "source", section_at)
