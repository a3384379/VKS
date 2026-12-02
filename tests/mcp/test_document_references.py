"""Online MCP reference queries, repair and retrieval through the real SDK."""

import json
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

import pytest
from vks_api.interactive import InteractiveKnowledgeService
from vks_api.models import Artifact, Revision
from vks_api.service import Service

from packages.analyzers.vks_ingest import BundleError, canonical_json, parse_bundle, source_digest
from tests.interactive import test_materials
from tests.interactive.test_document_navigation import zip_docs
from tests.mcp.test_requirements_readonly import connect
from tests.prototype.test_v3_workflow import _upload
from tests.ui.test_frontend_browser import live_api

materials = test_materials.materials
SAMPLE = Path(__file__).resolve().parents[2] / "fixtures/document-references-v4"


def by_name(service, owner, pid, aid):
    catalog = InteractiveKnowledgeService(service).catalog(owner, pid, aid)
    return {row["name"]: row for row in catalog["documents"]}, catalog["selection_version"]


def mount_pair(materials, suffix=b""):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    raw = zip_docs(
        (name, (SAMPLE / name).read_bytes() + (suffix if name == "request.md" else b""))
        for name in ("request.md", "rules.md")
    )
    row = test_materials.stage(service, owner, manager, pid, aid, "documents", raw, filename="references.zip")
    test_materials.activate(service, owner, manager, pid, aid, [row])
    return web, service, owner, manager, pid, aid


@pytest.fixture
def paired(materials):
    return mount_pair(materials)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_readonly_reference_tools_and_one_hop_budget(paired, transport):
    web, service, owner, manager, pid, aid = paired
    docs, _ = by_name(service, owner, pid, aid)
    source = docs["Batch request"]
    release = manager.checkpoint(owner, pid, aid, "References", str(uuid4()))
    token = service.create_token(owner, pid, {"name": "references reader", "scopes": ["knowledge:read"]})["token"]
    scope = {"project_id": pid, "release_id": release["id"]}
    args = {**scope, "document_id": source["id"], "revision_id": source["revision_id"], "direction": "outgoing"}
    with live_api(web.app) as url:
        async with connect(transport, url, token) as sdk:
            await sdk.initialize()

            async def call(name, payload):
                result = await sdk.call_tool(name, payload)
                assert not result.isError, result.structuredContent
                return result.structuredContent

            context = (await call("get_project_context", scope))["data"]
            assert "document_references" in context["capabilities"]
            page = (await call("get_document_references", {**args, "limit": 1}))["data"]
            assert page["index_state"] == "ready" and page["next_cursor"] and len(page["items"]) == 1
            next_page = (
                await call(
                    "get_document_references",
                    {
                        **args,
                        "limit": 1,
                        "cursor": page["next_cursor"],
                    },
                )
            )["data"]
            assert next_page["items"][0]["reference_id"] != page["items"][0]["reference_id"]
            stale = await sdk.call_tool(
                "get_document_references",
                {
                    **args,
                    "limit": 1,
                    "direction": "incoming",
                    "cursor": page["next_cursor"],
                },
            )
            assert stale.isError and stale.structuredContent["error"]["code"] == "VKS_REFERENCE_CURSOR_STALE"
            checked = (await call("check_document_references", scope))["data"]
            assert checked["summary"] == {
                "checked_reference_count": 4,
                "unresolved_reference_count": 2,
                "changed_reference_count": 0,
                "excluded_reference_count": 0,
            }
            search = {**scope, "query": "retrywindow", "retrieval_mode": "keyword", "limit": 8}
            direct = await call("search_knowledge", search)
            assert direct["data"] and all(hit["match_kind"] != "reference" for hit in direct["data"])
            expanded = await call("search_knowledge", {**search, "include_references": True, "max_total_chars": 75})
            related = [hit for hit in expanded["data"] if hit["match_kind"] == "reference"]
            assert expanded["retrieval"]["reference_result_count"] == 2, expanded
            assert {hit["target_kind"] for hit in related} == {"document", "section"}
            assert sum(len(hit["excerpt"]) for hit in expanded["data"]) <= 75
            assert all(hit["reference_path"]["depth"] == 1 for hit in related)
            document = next(hit for hit in related if hit["target_kind"] == "document")
            assert document["target_section_revision_id"] is None and "locator" not in document
            single = await call("search_knowledge", {**search, "include_references": True, "limit": 1})
            assert single["retrieval"]["reference_result_count"] == 0
            with service.db() as session:
                target = session.get(Revision, docs["Retry rules"]["revision_id"])
                session.get(Artifact, target.artifact_id).sensitivity = "confidential"
            hidden = (await call("get_document_references", args))["data"]["items"]
            assert not any(item.get("target_document_title") for item in hidden)
            private = await call("search_knowledge", {**search, "include_references": True})
            assert private["retrieval"]["reference_result_count"] == 0


def test_http_repair_requires_exact_identity_and_idempotently_preserves_markdown(paired):
    web, service, owner, _, pid, aid = paired
    docs, version = by_name(service, owner, pid, aid)
    source, target = docs["Batch request"], docs["Retry rules"]
    token = service.create_token(
        owner, pid, {"name": "references editor", "scopes": ["knowledge:read", "knowledge:edit"]}
    )
    headers = {"Authorization": "Bearer " + token["token"]}
    check = web.post(
        f"/api/v4/projects/{pid}/document-references/check", json={"analysis_set_id": aid}, headers=headers
    )
    assert check.status_code == 200, check.text
    reference = next(item for item in check.json()["data"]["items"] if item["resolution_status"] == "missing_section")
    original = service.get_document(owner, source["id"], source["revision_id"])
    content = service.get_document(owner, target["id"], target["revision_id"])
    section = next(row for row in content["sections"] if row["name"] == "Limits")
    body = {
        "analysis_set_id": aid,
        "document_id": source["id"],
        "base_revision_id": source["revision_id"],
        "row_version": original["row_version"],
        "markdown": original["markdown"],
        "expected_selection_version": version,
        "reference_patches": [
            {
                "op": "bind",
                "reference_id": reference["reference_id"],
                "expected_source_declaration_sha256": reference["source_declaration_sha256"],
                "target": {
                    "document_revision_id": target["revision_id"],
                    "section_revision_id": section["entity_revision_id"],
                },
            }
        ],
    }
    path = f"/api/v3/projects/{pid}/interactive/tools/document/save"
    missing = {key: value for key, value in body.items() if key != "expected_selection_version"}
    assert web.post(path, json=missing, headers={**headers, "Idempotency-Key": "invalid"}).status_code == 422
    write_headers = {**headers, "Idempotency-Key": "repair-one"}
    first = web.post(path, json=body, headers=write_headers)
    assert first.status_code == 200, first.text
    replay = web.post(path, json=body, headers=write_headers)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"] == first.json()["data"]
    changed = first.json()["data"]
    assert changed["entity_revision_id"] != source["revision_id"]
    assert changed["markdown"] == original["markdown"] and changed["sections"] == original["sections"]
    with service.db() as session:
        assert (
            session.get(Revision, source["revision_id"]).artifact_id
            == session.get(
                Revision,
                changed["entity_revision_id"],
            ).artifact_id
        )


@pytest.mark.parametrize("href_size", [0, 128, 4096, 4097], ids=["base", "long-label", "long-href", "unindexed-href"])
def test_vksbundle_reimport_preserves_reference_keys_and_resolves_new_revision_ids(materials, tmp_path, href_size):
    from vks_api.document_references import DocumentReferenceService

    suffix = b""
    if href_size:
        label = "中文链接" + "x" * 699
        remainder = "".join(sha256(str(i).encode()).hexdigest() for i in range(70))
        href = ("rules.md?opaque=" + remainder)[:href_size]
        suffix = f"\n[{label}]({href})\n".encode()
    web, service, owner, manager, pid, aid = mount_pair(materials, suffix)
    docs, _ = by_name(service, owner, pid, aid)
    source = docs["Batch request"]
    release = manager.checkpoint(owner, pid, aid, "References", str(uuid4()))
    tool = DocumentReferenceService(service)
    reference_page = tool.query(
        owner,
        pid,
        {
            "release_id": release["id"],
            "document_id": source["id"],
            "revision_id": source["revision_id"],
        },
    )
    expected_state = "partial" if href_size > 4096 else "ready"
    assert reference_page["index_state"] == expected_state
    old_refs = reference_page["items"]
    token = service.create_token(
        owner,
        pid,
        {
            "name": "transfer",
            "scopes": ["knowledge:read", "knowledge:export"],
        },
    )["token"]
    headers = {"Authorization": "Bearer " + token}
    export = web.post(
        f"/api/v3/projects/{pid}/interactive/tools/export",
        json={"release_id": release["id"], "format": "vksbundle"},
        headers={**headers, "Idempotency-Key": "export"},
    )
    assert export.status_code == 202, export.text
    job_id = export.json()["data"]["id"]
    service.process_job(job_id)
    job = service.get_job(owner, job_id)
    assert job["state"] == "succeeded", job.get("error")
    downloaded = web.get(job["result"]["download_url"], headers=headers)
    assert downloaded.status_code == 200
    with ZipFile(BytesIO(downloaded.content)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        sidecar = json.loads(archive.read(manifest["documentReferencesManifest"]["path"]))
        assert len(sidecar["documents"]) == 1
        assert all(
            p["binding"] is None or "document_key" in p["binding"]
            for p in sidecar["documents"][0]["sidecar"]["declarations"]
        )
        if href_size:
            [document] = sidecar["documents"]
            [occurrence] = [row for row in document["sidecar"]["declarations"] if row["raw_href"] == href]
            assert occurrence["link_text"] == label and occurrence["href"] == href
            assert archive.read(document["artifactPath"]) == (SAMPLE / "request.md").read_bytes() + suffix
            if href_size == 4096:
                tampered = {name: archive.read(name) for name in archive.namelist()}
                occurrence["link_text"] = label[:-1]
                descriptor = manifest["documentReferencesManifest"]
                contents = tampered[descriptor["path"]] = canonical_json(sidecar)
                descriptor["sha256"] = sha256(contents).hexdigest()
                record = next(row for row in manifest["artifacts"] if row["path"] == descriptor["path"])
                record.update(sha256=descriptor["sha256"], size_bytes=len(contents))
                member = next(row for row in manifest["sources"] if row["source_id"] == record["source_id"])
                member["content_sha256"] = source_digest(
                    [row for row in manifest["artifacts"] if row["source_id"] == record["source_id"]]
                )
                tampered["manifest.json"] = canonical_json(manifest)
                with pytest.raises(BundleError) as inconsistent:
                    parse_bundle(zip_docs(tampered.items()), manifest["project_key"])
                assert inconsistent.value.code == "VKS_REFERENCE_INDEX_INVALID"

    restored = Service(tmp_path / "cross-instance")
    try:
        _, principal = restored.login(restored.bootstrap_token)
        project = restored.create_project(principal, {"key": "material-0", "name": "portable copy"}, "new-project")
        target_pid = project["id"]
        uploaded = _upload(restored, principal, target_pid, downloaded.content, "copy.vksbundle.zip")
        imported = restored.import_bundle(
            principal,
            target_pid,
            {"kind": "bundle", "artifact_ids": [uploaded]},
            "copy",
        )
        restored.process_job(imported["id"])
        result = restored.get_job(principal, imported["id"])
        assert result["state"] == "succeeded", result.get("error")
        restored_aid = result["result"]["analysis_set_id"]
        restored_docs, _ = by_name(restored, principal, target_pid, restored_aid)
        document = restored_docs["Batch request"]
        restored_page = DocumentReferenceService(restored).query(
            principal,
            target_pid,
            {
                "analysis_set_id": restored_aid,
                "document_id": document["id"],
                "revision_id": document["revision_id"],
            },
        )
        assert restored_page["index_state"] == expected_state
        current_refs = restored_page["items"]
        assert len(current_refs) == len(old_refs) == (5 if 0 < href_size <= 4096 else 4)
        assert {item["reference_id"]: item["resolution_status"] for item in current_refs} == {
            item["reference_id"]: item["resolution_status"] for item in old_refs
        }
        old_target = next(item for item in old_refs if item["target_section_revision_id"])
        new_target = next(item for item in current_refs if item["target_section_revision_id"])
        assert old_target["target_section_stable_key"] == new_target["target_section_stable_key"]
        assert old_target["target_section_revision_id"] != new_target["target_section_revision_id"]
    finally:
        restored.engine.dispose()


@pytest.mark.asyncio
async def test_changed_reference_compares_only_verified_historical_target(paired):
    web, service, owner, manager, pid, aid = paired
    docs, _ = by_name(service, owner, pid, aid)
    source, target = docs["Batch request"], docs["Retry rules"]
    old = manager.checkpoint(owner, pid, aid, "Basis", str(uuid4()))
    previous = service.get_document(owner, target["id"], target["revision_id"])
    updated = service.save_document(
        owner,
        target["id"],
        {
            "analysis_set_id": aid,
            "base_revision_id": target["revision_id"],
            "markdown": previous["markdown"].replace("Confirm the exact amount.", "Verify the new approved amount."),
        },
        previous["row_version"],
    )
    # The only saved version with the verified original text is older than the latest 24.
    for ordinal in range(24):
        manager.checkpoint(owner, pid, aid, f"Intervening {ordinal}", str(uuid4()))
    now = manager.checkpoint(owner, pid, aid, "Changed", str(uuid4()))
    assert now["id"] != old["id"]
    token = service.create_token(owner, pid, {"name": "comparison reader", "scopes": ["knowledge:read"]})["token"]
    scope = {"project_id": pid, "release_id": now["id"]}
    document = {"document_id": source["id"], "revision_id": source["revision_id"], "direction": "outgoing"}
    with live_api(web.app) as endpoint:
        async with connect("stdio", endpoint, token) as sdk:
            await sdk.initialize()
            changed = await sdk.call_tool(
                "get_document_references",
                {
                    **scope,
                    **document,
                    "content_status": ["changed"],
                },
            )
            assert not changed.isError, changed.structuredContent
            edge = next(
                item for item in changed.structuredContent["data"]["items"] if item["target_section_revision_id"]
            )
            result = await sdk.call_tool(
                "get_document_references",
                {
                    **scope,
                    **document,
                    "reference_id": edge["reference_id"],
                    "include_comparison": True,
                },
            )
            assert not result.isError, result.structuredContent
            comparison = result.structuredContent["data"]["comparison"]
            assert "Confirm the exact amount." in comparison["before"]["content"]
            assert "Verify the new approved amount." in comparison["after"]["content"]
            assert comparison["before"]["content_sha256"] == edge["basis_target_content_sha256"]
            assert comparison["after"]["revision_id"] in {row["entity_revision_id"] for row in updated["sections"]}
            filtered = await sdk.call_tool(
                "get_document_references",
                {
                    **scope,
                    **document,
                    "reference_id": edge["reference_id"],
                    "include_comparison": True,
                    "content_status": ["unchanged"],
                },
            )
            assert not filtered.isError, filtered.structuredContent
            assert filtered.structuredContent["data"]["items"] == []
            assert "comparison" not in filtered.structuredContent["data"]
