"""Build a bounded, authorized copy of the historical Markdown read closure."""

from base64 import b64encode

from packages.analyzers.document_references import extract
from packages.analyzers.portable_embed_origins import (
    MAX_ORIGIN_BYTES,
    MAX_ORIGIN_DOCUMENTS,
    commitment,
    section_body,
)
from packages.analyzers.vks_ingest import BundleError, safe_path

from .document_references import body_hash
from .documents import DocumentService
from .exports import allow_artifact, read_original
from .models import Artifact, Entity, Release, Revision
from .reading import ReadingService, artifact_policy

MAX_ARTIFACT_BYTES = 140_000
MAX_DOCUMENT_CHARS = 120_000


def portable_selector(target):
    scope = target["source_scope"]
    return {
        **{
            key: target[key]
            for key in (
                "document_key",
                "section_key",
                "document_revision_id",
                "section_revision_id",
                "content_sha256",
            )
        },
        "release_id": scope["release_id"],
        "origin_manifest_sha256": scope["manifest_sha256"],
    }


class PortableEmbedArchive:
    def __init__(self, service, s, actor, release, caps):
        self.service, self.s, self.actor, self.release, self.caps = service, s, actor, release, caps
        self.reading = ReadingService(service)
        self.documents = {}
        self.origins = {}
        self.revisions = set()
        self.artifacts = set()
        self.confidential = False
        self.size = 0

    def _artifact(self, row):
        revision = self.s.get(Artifact, row.artifact_id) if row.artifact_id else None
        if not revision or not allow_artifact(revision, self.caps, self.s):
            return None
        policy = artifact_policy(self.s, revision)
        # An importable generic fixture cannot carry a trace access grant.
        if policy["requires_trace_read"] or revision.kind != "markdown":
            return None
        return revision

    def _new_document(self, target):
        scope = target["source_scope"]
        release = self.s.get(Release, scope["release_id"])
        row = self.s.get(Revision, target["document_revision_id"])
        if (
            not row
            or not release
            or release.project_id != self.release.project_id
            or release.manifest_sha256 != scope["manifest_sha256"]
        ):
            return None
        entity = self.s.get(Entity, row.entity_id)
        artifact = self._artifact(row)
        if (
            entity is None
            or artifact is None
            or entity.stable_key != target["document_key"]
            or len(row.content) > MAX_DOCUMENT_CHARS
            or artifact.size_bytes > MAX_ARTIFACT_BYTES
            or len(self.documents) >= MAX_ORIGIN_DOCUMENTS
        ):
            return None
        choices = self.reading.index(self.s, release).selections
        if choices.get(entity.id) != row.id or not self.service._visible_revision(
            self.s, self.actor, release.project_id, row
        ):
            return None
        chapters = DocumentService._sections(self.s, entity, row)
        if (
            not chapters
            or len(chapters) > 250
            or any(
                choices.get(chapter.entity_id) != chapter.id
                or chapter.artifact_id != artifact.id
                or not self.service._visible_revision(self.s, self.actor, release.project_id, chapter)
                for chapter in chapters
            )
        ):
            return None
        encoding = artifact.metadata_json.get("encoding", "utf-8").replace("utf-8-bom", "utf-8-sig")
        if encoding not in {"utf-8", "utf-8-sig"}:
            return None
        raw = read_original(self.service, artifact)
        try:
            path = safe_path(artifact.relative_path)
            text = raw.decode(encoding)
        except (BundleError, UnicodeError):
            return None
        normalize = lambda data: data.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
        size = len(raw) + len(row.content.encode())
        if normalize(text) != normalize(row.content) or self.size + size > MAX_ORIGIN_BYTES:
            return None
        sections, lines = [], row.content.splitlines()
        for chapter in chapters:
            item = self.s.get(Entity, chapter.entity_id)
            start = chapter.locator.get("startLine") or chapter.locator.get("line_start")
            end = chapter.locator.get("endLine") or chapter.locator.get("line_end")
            size += len(chapter.content.encode())
            if not start or not end or normalize(chapter.content) != section_body(lines, start, end):
                return None
            sections.append(
                {
                    "revision_id": chapter.id,
                    "key": item.stable_key,
                    "title": chapter.name,
                    "markdown": chapter.content,
                    "content_sha256": body_hash(chapter),
                    "start_line": start,
                    "end_line": end,
                    "heading_path": chapter.metadata_json.get("heading_path") or [],
                }
            )
        images = self._assets(row, choices)
        if images is None:
            return None
        assets, asset_ids, asset_size = images
        if self.size + size + asset_size > MAX_ORIGIN_BYTES:
            return None
        self.artifacts.update(asset_ids)
        policy = artifact_policy(self.s, artifact)
        restricted = artifact.sensitivity == "confidential" or policy["requires_source_read"]
        self.confidential |= any(item["requires_source_read"] for item in assets)
        size += asset_size
        self.confidential |= restricted
        self.size += size
        self.revisions.update([row.id, *(chapter.id for chapter in chapters)])
        origin_key = (scope["release_id"], scope["manifest_sha256"])
        self.origins.setdefault(
            origin_key,
            {
                "release_id": release.id,
                "origin_project_id": release.project_id,
                "manifest_sha256": release.manifest_sha256,
                "release_no": (release.manifest_json.get("portable_embed_origin") or {}).get("release_no")
                or release.release_no,
            },
        )
        declarations, _ = extract(row.content, path)
        positions = {
            (loc["start_offset"], loc["end_offset"]): declaration["raw_href"]
            for declaration in declarations
            if (loc := declaration["source_range"])
        }
        return {
            "revision_id": row.id,
            "key": entity.stable_key,
            "title": row.name,
            "markdown": row.content,
            "content_sha256": body_hash(row),
            "artifact": {
                "path": path,
                "encoding": encoding,
                "sha256": artifact.sha256,
                "base64": b64encode(raw).decode("ascii"),
                "requires_source_read": restricted,
            },
            "sections": sections,
            "assets": assets,
            "edges": {},
        }, positions

    def _assets(self, row, choices):
        from .attachments import find_attachment, mounted_attachments
        from .readonly_export import document_images
        from .service import DomainError

        try:
            mounted = mounted_attachments(self.s, row.project_id, row, choices)
        except DomainError:
            return None
        images, _, missing = document_images(
            self.service,
            self.s,
            self.actor,
            row.project_id,
            row,
            (),
            self.caps,
            mounted,
            markdown=row.content,
        )
        if missing or len(images) > 16:
            return None
        assets, ids, size = {}, set(), 0
        for href, encoded in images.items():
            attachment, path = find_attachment(self.s, row, href, mounted)
            if path in assets:
                continue
            policy = artifact_policy(self.s, attachment)
            if attachment.size_bytes > MAX_ARTIFACT_BYTES or policy["requires_trace_read"]:
                return None
            try:
                path = safe_path(path)
            except BundleError:
                return None
            prefix, data = encoded.split(",", 1)
            assets[path] = {
                "path": path,
                "media_type": prefix.removeprefix("data:").removesuffix(";base64"),
                "sha256": attachment.sha256,
                "base64": data,
                "requires_source_read": bool(
                    attachment.sensitivity == "confidential" or policy["requires_source_read"]
                ),
            }
            ids.add(attachment.id)
            size += attachment.size_bytes
        return list(assets.values()), ids, size

    def add(self, item):
        target = item.get("target")
        if target is None:
            return None
        selector = portable_selector(target)
        key = selector["release_id"], selector["origin_manifest_sha256"], selector["document_revision_id"]
        if key[0] == self.release.id:
            return None
        if key not in self.documents:
            self.documents[key] = self._new_document(target)
        entry = self.documents[key]
        if entry is None:
            return None
        record, positions = entry
        for nested in item["dependencies"]:
            ref = nested["reference_id"]
            if ref in record["edges"]:
                continue
            span = nested.get("source_range")
            raw = positions.get((span["start_offset"], span["end_offset"])) if span else None
            if span and raw is None:
                continue
            dependency = self.add(nested)
            status = nested["resolution_status"]
            if status == "resolved" and dependency is None:
                status = "out_of_scope"
            record["edges"].setdefault(
                ref,
                {
                    "reference_id": ref,
                    "embed_id": nested["embed_id"],
                    "mode": nested["mode"],
                    "render": nested["render"],
                    "source_section_key": nested["source"]["section_key"],
                    "source_range": span,
                    "raw_href": raw if status != "unavailable" else None,
                    "resolution_status": status,
                    "target": dependency,
                },
            )
        return selector

    def records(self):
        origins = []
        for origin_key, origin in sorted(self.origins.items()):
            documents = [
                dict(
                    record,
                    edges=sorted(
                        record["edges"].values(),
                        key=lambda edge: ((edge["source_range"] or {}).get("start_offset", -1), edge["reference_id"]),
                    ),
                )
                for key, entry in self.documents.items()
                if key[:2] == origin_key and entry is not None
                for record in [entry[0]]
            ]
            item = dict(origin, documents=sorted(documents, key=lambda row: row["revision_id"]))
            origins.append(dict(item, archive_sha256=commitment(item)))
        return origins
