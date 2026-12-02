"""Apply a portable embed declaration only to its verified source occurrence."""

from hashlib import sha256

from .portable_embed_origins import match_target, verified_origin_documents
from .vks_ingest import BundleError, canonical_json


def attach_embed_manifest(manifest, artifacts, entities):
    documents = {row["stable_key"]: row for row in entities if row["type"] == "document"}
    sections = {(row["metadata"]["document_key"], row["stable_key"]) for row in entities if row["type"] == "section"}
    seen_documents = set()

    def invalid():
        return BundleError("VKS_EMBED_MANIFEST_INVALID", "嵌入侧车与准确文档、引用位置或来源摘要不匹配")

    origins = verified_origin_documents(manifest.get("origins", []))
    commitments = set()
    for dependency in manifest["dependencies"]:
        if sha256(dependency["markdown"].encode()).hexdigest() != dependency["content_sha256"]:
            raise invalid()
        commitment = (dependency["origin_manifest_sha256"], dependency["content_sha256"])
        if commitment in commitments:
            raise invalid()
        commitments.add(commitment)

    for record in manifest["documents"]:
        key, path = record["documentKey"], record["artifactPath"]
        document, artifact = documents.get(key), artifacts.get(path)
        if (
            key in seen_documents
            or document is None
            or artifact is None
            or document.get("artifact_path") != path
            or artifact["sha256"] != record["artifactSha256"]
            or sha256(document["content"].encode()).hexdigest() != record["markdownSha256"]
        ):
            raise invalid()
        seen_documents.add(key)
        refs = document["metadata"].get("reference_sidecar", {}).get("declarations", [])
        known_refs = {row["id"] for row in refs}
        suppressed = set(record["suppressedReferenceIds"])
        if not suppressed <= known_refs or len(suppressed) != len(record["suppressedReferenceIds"]):
            raise invalid()
        seen_refs, seen_ids = set(), set()
        for entry in record["declarations"]:
            rid, eid = entry["reference_id"], entry["embed_id"]
            if rid not in known_refs or rid in seen_refs or eid in seen_ids or rid in suppressed:
                raise invalid()
            seen_refs.add(rid)
            seen_ids.add(eid)
            target = entry["target"]
            if "status" in target:
                continue
            if entry["mode"] == "follow_scope":
                document_key = target["document_key"]
                chapter = target.get("section_key")
                if document_key not in documents or chapter and (document_key, chapter) not in sections:
                    raise invalid()
                if any(key in target for key in ("release_id", "document_revision_id", "origin_manifest_sha256")):
                    raise invalid()
            elif (
                not target.get("release_id")
                or not target.get("document_revision_id")
                or not target.get("origin_manifest_sha256")
                or not target.get("content_sha256")
                or bool(target.get("section_key")) != bool(target.get("section_revision_id"))
            ):
                raise invalid()
            else:
                origin_key = (target["release_id"], target["origin_manifest_sha256"], target["document_revision_id"])
                if origin_key in origins and match_target(origins, target) is None:
                    raise invalid()
        sidecar = {
            "version": 1,
            "markdown_sha256": record["markdownSha256"],
            "items": record["declarations"],
            "suppressed_reference_ids": sorted(suppressed),
        }
        document["metadata"].update(
            document_embeds=sidecar,
            document_embeds_sha256=sha256(canonical_json(sidecar)).hexdigest(),
        )
