"""Install exact historical embed reads in a separate immutable project scope."""

from base64 import b64decode

from sqlalchemy import select

from packages.analyzers.portable_embed_origins import archive_error, verified_origin_documents
from packages.analyzers.vks_ingest import _json

from .document_references import body_hash
from .documents import DocumentService
from .models import Analysis, Artifact, Entity, Project, Release, Revision, Selection, uid
from .reading import ReadingService
from .service import DomainError, canonical, sha

ANALYSIS_PREFIX = "embed-dependency."
RELEASE_PREFIX = "embed-dependency-"


def normal_analysis():
    return ~Analysis.key.startswith(ANALYSIS_PREFIX)


def normal_release():
    return (Release.storage_format == "legacy_manifest") & ~Release.release_no.startswith(RELEASE_PREFIX)


def original_source(release):
    if release and release.release_no.startswith(RELEASE_PREFIX):
        return release.manifest_json.get("portable_embed_origin")
    return None


def _entity(s, pid, kind, key):
    existing = s.scalar(select(Entity).where(Entity.project_id == pid, Entity.type == kind, Entity.stable_key == key))
    if existing is not None:
        return existing
    entity = Entity(id=uid(), project_id=pid, type=kind, stable_key=key)
    s.add(entity)
    s.flush()
    return entity


def _revision_dto(doc, section_map, release):
    return {
        "release_id": release.id,
        "manifest_sha256": release.manifest_sha256,
        "document_revision_id": doc,
        "sections": section_map,
    }


def _reused(service, s, release, origin, *, exact):
    index = ReadingService(service).index(s, release)
    if exact:
        chosen = set(index.selections.values())
        needed = {
            rid
            for item in origin["documents"]
            for rid in [item["revision_id"], *(chapter["revision_id"] for chapter in item["sections"])]
        }
        if not needed <= chosen:
            raise archive_error()
        for doc in origin["documents"]:
            for item in (doc, *doc["sections"]):
                row = s.get(Revision, item["revision_id"])
                if (
                    not row
                    or s.get(Entity, row.entity_id).stable_key != item["key"]
                    or body_hash(row) != item["content_sha256"]
                ):
                    raise archive_error()
        return {
            item["revision_id"]: _revision_dto(
                item["revision_id"],
                {chapter["revision_id"]: chapter["revision_id"] for chapter in item["sections"]},
                release,
            )
            for item in origin["documents"]
        }
    marker = original_source(release)
    if not marker or marker["archive_sha256"] != origin["archive_sha256"]:
        raise archive_error()
    by_source = {
        row.metadata_json["portable_origin_revision_id"]: row.id
        for row in ReadingService(service).revision_rows(s, index.selections.values())
    }
    if any(item["revision_id"] not in by_source for item in origin["documents"]):
        raise archive_error()
    return {
        item["revision_id"]: _revision_dto(
            by_source[item["revision_id"]],
            {c["revision_id"]: by_source[c["revision_id"]] for c in item["sections"]},
            release,
        )
        for item in origin["documents"]
    }


def _import_origin(service, s, pid, owner_id, origin, imported, *, require_source_read):
    origin_key = (origin["release_id"], origin["manifest_sha256"])
    dependencies = {}
    for item in origin["documents"]:
        for edge in item["edges"]:
            if target := edge["target"]:
                key = target["release_id"], target["origin_manifest_sha256"]
                if key != origin_key:
                    location = imported[key][target["document_revision_id"]]
                    dependencies[location["release_id"]] = location["manifest_sha256"]
    binding_sha = sha(canonical([origin["archive_sha256"], require_source_read, dependencies]))
    analysis_key = ANALYSIS_PREFIX + binding_sha
    analysis = s.scalar(select(Analysis).where(Analysis.project_id == pid, Analysis.key == analysis_key))
    if analysis:
        release = s.scalar(select(Release).where(Release.analysis_set_id == analysis.id))
        if release is None:
            raise archive_error()
        return _reused(service, s, release, origin, exact=False)
    origin_id = origin["release_id"]
    origin_sha = origin["manifest_sha256"]
    existing = s.get(Release, origin_id)
    if existing and existing.project_id == pid and existing.manifest_sha256 == origin_sha:
        return _reused(service, s, existing, origin, exact=True)

    analysis = Analysis(
        id=uid(),
        project_id=pid,
        key=analysis_key,
        name="固定嵌入来源",
        state="frozen",
        selection_version=1,
        sources=[],
        created_by=owner_id,
    )
    s.add(analysis)
    s.flush()
    manager = DocumentService(service)
    mapped, revisions = {}, []
    for item in origin["documents"]:
        source = item["artifact"]
        raw = b64decode(source["base64"], validate=True)
        artifact = Artifact(
            id=uid(),
            project_id=pid,
            snapshot_id=uid(),
            relative_path=source["path"],
            sha256=source["sha256"],
            size_bytes=len(raw),
            kind="markdown",
            media_type="text/markdown",
            sensitivity="confidential" if source["requires_source_read"] or require_source_read else "internal",
            object_key=service._put_object(raw),
            metadata_json={
                "encoding": source["encoding"],
                "allow_platform_llm": False,
                "requires_source_read": bool(source["requires_source_read"] or require_source_read),
                "portable_embed_origin": True,
            },
        )
        s.add(artifact)
        if item.get("assets"):
            from .attachments import raster_media

            for asset in item["assets"]:
                raw_asset = b64decode(asset["base64"], validate=True)
                try:
                    media_type = raster_media(raw_asset, asset["media_type"])
                except DomainError:
                    raise archive_error() from None
                restricted = asset["requires_source_read"] or require_source_read
                s.add(
                    Artifact(
                        id=uid(),
                        project_id=pid,
                        snapshot_id=artifact.snapshot_id,
                        relative_path=asset["path"],
                        sha256=asset["sha256"],
                        size_bytes=len(raw_asset),
                        kind="screenshot",
                        media_type=media_type,
                        sensitivity="confidential" if restricted else "internal",
                        object_key=service._put_object(raw_asset),
                        metadata_json={"requires_source_read": bool(restricted), "allow_platform_llm": False},
                    )
                )
        s.flush()
        doc_entity = _entity(s, pid, "document", item["key"])
        section_revisions, section_map = [], {}
        for ordinal, chapter in enumerate(item["sections"]):
            entity = _entity(s, pid, "section", chapter["key"])
            revision = manager._revision(
                s,
                entity,
                artifact,
                chapter["title"],
                chapter["markdown"],
                {
                    "kind": "document_section",
                    "sectionKey": chapter["key"],
                    "startLine": chapter["start_line"],
                    "endLine": chapter["end_line"],
                },
                {
                    "document_key": item["key"],
                    "heading_path": chapter["heading_path"],
                    "ordinal": ordinal,
                    "portable_origin_revision_id": chapter["revision_id"],
                    "manual_lock": False,
                },
            )
            section_revisions.append(revision)
            section_map[chapter["revision_id"]] = revision.id
        metadata = manager.with_sections(
            s,
            doc_entity,
            artifact,
            section_revisions,
            {
                "source_kind": "portable_embed_origin",
                "portable_origin_revision_id": item["revision_id"],
                "material_path": source["path"],
            },
        )
        doc = manager._revision(
            s,
            doc_entity,
            artifact,
            item["title"],
            item["markdown"],
            {
                "kind": "document",
                "path": source["path"],
            },
            metadata,
        )
        revisions.extend([doc, *section_revisions])
        mapped[item["revision_id"]] = (doc.id, section_map)
    for row in revisions:
        s.add(Selection(analysis_set_id=analysis.id, entity_id=row.entity_id, entity_revision_id=row.id))
    s.flush()

    release_id = uid()
    manifest = service._manifest(s, analysis, revisions)
    manifest["portable_embed_origin"] = {
        key: origin[key]
        for key in ("release_id", "manifest_sha256", "archive_sha256", "origin_project_id", "release_no")
    }
    records = {}
    for item in origin["documents"]:
        doc_id, _ = mapped[item["revision_id"]]
        entries = []
        for edge in item["edges"]:
            result = {
                "reference": {
                    "id": edge["reference_id"],
                    "source_section_key": edge["source_section_key"],
                    "source_range": edge["source_range"],
                    "raw_href": edge["raw_href"],
                    "basis_target_content_sha256": edge["target"]["content_sha256"] if edge["target"] else None,
                },
                "declaration": {key: edge[key] for key in ("reference_id", "embed_id", "mode", "render")},
                "resolution_status": edge["resolution_status"],
            }
            if target := edge["target"]:
                source_key = (target["release_id"], target["origin_manifest_sha256"])
                destination = target["document_revision_id"]
                if source_key == origin_key:
                    target_doc, sections = mapped[destination]
                else:
                    location = imported[source_key][destination]
                    target_doc, sections = location["document_revision_id"], location["sections"]
                    result["origin"] = {
                        "release_id": location["release_id"],
                        "manifest_sha256": location["manifest_sha256"],
                    }
                result["target"] = {
                    **{key: target[key] for key in ("document_key", "section_key", "content_sha256")},
                    "document_revision_id": target_doc,
                    "section_revision_id": sections.get(target["section_revision_id"]),
                }
            entries.append(result)
        if entries:
            records[doc_id] = entries
    manifest["embed_snapshot"] = {"version": 1, "release_id": release_id, "documents": records}
    release = Release(
        id=release_id,
        analysis_set_id=analysis.id,
        project_id=pid,
        release_no=RELEASE_PREFIX + binding_sha[:40],
        published_by=owner_id,
        change_note="导入的固定嵌入来源",
        manifest_sha256=sha(canonical(manifest)),
        manifest_json=manifest,
    )
    s.add(release)
    s.flush()
    return {rid: _revision_dto(doc, sections, release) for rid, (doc, sections) in mapped.items()}


def restore_portable_pins(service, s, pid, owner_id, bundle, actor):
    ref = bundle.manifest.get("documentEmbedsManifest")
    if not ref:
        return
    artifact = next((row for row in bundle.artifacts if row["path"] == ref["path"]), None)
    if artifact is None or artifact["sha256"] != ref["sha256"] or sha(artifact["content"]) != ref["sha256"]:
        raise archive_error()
    data = _json(artifact["content"])
    origins = data.get("origins", [])
    if not origins:
        return
    verified_origin_documents(origins)
    require_read = artifact.get("sensitivity") == "confidential" or any(
        member["requires_source_read"]
        for origin in origins
        for item in origin["documents"]
        for member in [item["artifact"], *item.get("assets", [])]
    )
    if actor and require_read and not service._can(s, actor, pid, "source:read"):
        # Metadata-only resolutions remain unavailable when the importing identity
        # cannot bring the original permission-protected dependency into this project.
        return
    s.scalar(select(Project.id).where(Project.id == pid).with_for_update())
    by_key = {(row["release_id"], row["manifest_sha256"]): row for row in origins}
    imported, visiting = {}, set()

    def install(key):
        if key in imported:
            return
        if key in visiting:
            raise DomainError("VKS_EMBED_MANIFEST_INVALID", "固定来源保存版形成循环", 422)
        visiting.add(key)
        scope = by_key[key]
        for doc in scope["documents"]:
            for edge in doc["edges"]:
                if target := edge["target"]:
                    dependency = target["release_id"], target["origin_manifest_sha256"]
                    if dependency != key:
                        install(dependency)
        imported[key] = _import_origin(service, s, pid, owner_id, scope, imported, require_source_read=require_read)
        visiting.remove(key)

    for key in by_key:
        install(key)

    for item in bundle.entities:
        metadata = item.get("metadata") or {}
        sidecar = metadata.get("document_embeds")
        if item["type"] != "document" or not sidecar:
            continue
        for declaration in sidecar["items"]:
            target = declaration["target"]
            if declaration["mode"] != "pinned" or "status" in target:
                continue
            key = target["release_id"], target["origin_manifest_sha256"]
            location = imported.get(key, {}).get(target["document_revision_id"])
            if not location:
                continue
            target["release_id"] = location["release_id"]
            target["origin_manifest_sha256"] = location["manifest_sha256"]
            target["document_revision_id"] = location["document_revision_id"]
            target["section_revision_id"] = location["sections"].get(target["section_revision_id"])
        metadata["document_embeds_sha256"] = sha(canonical(sidecar))
