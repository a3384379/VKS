"""Validate portable reference declarations against the exact imported material."""

from bisect import bisect_right
from collections import Counter, defaultdict
from hashlib import sha256

from .cancellation import checkpoint
from .document_references import extract
from .vks_ingest import BundleError, canonical_json, safe_path

MAX_DECLARATIONS = 200_000


def invalid():
    return BundleError("VKS_REFERENCE_INDEX_INVALID", "文档引用声明与包内正文、选中身份或准确位置不匹配")


def match_key(row, section_key):
    return canonical_json(
        [
            section_key,
            row["href"],
            row["raw_href"],
            row["link_text"],
            row["source_range"],
            row["definition_range"],
        ]
    )


def attach_reference_manifest(manifest, artifacts, entities):
    documents = {row["stable_key"]: row for row in entities if row["type"] == "document"}
    sections = defaultdict(dict)
    for row in entities:
        if row["type"] == "section":
            sections[row["metadata"]["document_key"]][row["stable_key"]] = row["locator"]
    seen_documents, seen_ids = set(), set()
    count = 0
    for declared in manifest["documents"]:
        checkpoint()
        key = declared["documentKey"]
        path = safe_path(declared["artifactPath"])
        document, artifact = documents.get(key), artifacts.get(path)
        sidecar = declared["sidecar"]
        if (
            not document
            or not artifact
            or key in seen_documents
            or document.get("artifact_path") != path
            or artifact["sha256"] != sidecar["artifact_sha256"]
            or sha256(document["content"].encode()).hexdigest() != sidecar["markdown_sha256"]
        ):
            raise invalid()
        seen_documents.add(key)
        count += len(sidecar["declarations"])
        if count > MAX_DECLARATIONS:
            raise BundleError("VKS_BUDGET_EXCEEDED", "资料包引用数量超过上限")

        ordered = sorted((loc["startLine"], row_key, loc["endLine"]) for row_key, loc in sections[key].items())
        starts = [start for start, _, _ in ordered]

        def section_at(line):
            i = bisect_right(starts, line) - 1 if line else -1
            return ordered[i][1] if i >= 0 and line <= ordered[i][2] else None

        links, _ = extract(document["content"], path)
        available = Counter(match_key(row, section_at(row["line"])) for row in links)
        occurrences = set()
        for row in sidecar["declarations"]:
            checkpoint()
            binding = row["binding"]
            source_key = row["source_section_key"]
            if (
                row["id"] in seen_ids
                or row["occurrence_key"] in occurrences
                or source_key is not None
                and source_key not in sections[key]
                or (row["binding_origin"] is None) != (binding is None)
                or binding
                and (
                    binding["document_key"] not in documents
                    or binding["section_key"] is not None
                    and binding["section_key"] not in sections[binding["document_key"]]
                )
            ):
                raise invalid()
            signature = match_key(row, source_key)
            sidecar_only = row["origin"] == "explicit_binding" and row["source_range"] is None
            if not sidecar_only or available[signature]:
                if available[signature] < 1:
                    raise invalid()
                available[signature] -= 1
            elif not binding:
                raise invalid()
            seen_ids.add(row["id"])
            occurrences.add(row["occurrence_key"])
        if any(available.values()):
            raise invalid()
        document["metadata"].update(
            reference_sidecar=sidecar,
            reference_sidecar_sha256=sha256(canonical_json(sidecar)).hexdigest(),
        )
