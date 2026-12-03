"""Attach exact, inert portable property records to parsed document facts."""

from hashlib import sha256

from .vks_ingest import BundleError


def attach_property_manifest(manifest, entities, artifacts):
    documents = {(item["stable_key"], item["artifact_path"]): item for item in entities if item["type"] == "document"}
    sections = {(item["stable_key"], item["artifact_path"]): item for item in entities if item["type"] == "section"}

    def exact(item, digest):
        return item and sha256(item["content"].encode()).hexdigest() == digest

    seen = set()
    for record in manifest["documents"]:
        key = record["documentKey"], record["artifactPath"]
        document = documents.get(key)
        if key in seen or not exact(document, record["contentSha256"]):
            raise BundleError("VKS_REFERENCE_INVALID", "属性文档与实际导入身份或正文不一致")
        seen.add(key)
        overrides = {}
        for raw in record["sections"]:
            section_key = raw["sectionKey"]
            section = sections.get((section_key, record["artifactPath"]))
            if (
                section_key in overrides
                or not exact(section, raw["contentSha256"])
                or section["metadata"].get("document_key") != record["documentKey"]
            ):
                raise BundleError("VKS_REFERENCE_INVALID", "属性章节与实际导入身份或正文不一致")
            overrides[section_key] = raw["values"]
        document["metadata"]["portable_knowledge_properties"] = {
            "document": record["document"],
            "sections": overrides,
        }
        if "imported" in record:
            document["metadata"]["portable_knowledge_properties"].update(
                imported=record["imported"], artifact_sha256=artifacts[record["artifactPath"]]["sha256"],
            )
