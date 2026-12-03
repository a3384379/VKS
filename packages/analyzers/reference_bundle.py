"""Validate portable reference declarations against the exact imported material."""

from bisect import bisect_right
from collections import defaultdict, deque
from hashlib import sha256

from .cancellation import checkpoint
from .document_references import (
    SOURCE_PARSER_VERSION,
    converted_html_href,
    declarations_for_links,
    extract,
    valid_binding,
)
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


def _match_occurrences(rows, links, locations, section_at, *, previous_document_key=None):
    available = defaultdict(deque)
    positioned = {}
    for link, location in zip(links, locations, strict=True):
        available[match_key(link, section_at(link["line"]))].append(location)
        if pos := link["source_range"]:
            positioned[pos["start_offset"]] = link
    # Older autolinks had no range. For otherwise indistinguishable rows only
    # the original deterministic occurrence identity proves which one was edited.
    ambiguous = {key for key, candidates in available.items() if len(candidates) > 1} if previous_document_key else set()
    by_identity = {}
    if ambiguous:
        identities = declarations_for_links(links, previous_document_key, section_at)
        for identity, location in zip(identities, locations, strict=True):
            key = match_key(identity, identity["source_section_key"])
            if key in ambiguous:
                by_identity[key, identity["id"], identity["occurrence_key"]] = location
        for key in ambiguous:
            del available[key]
    matched, sidecar_only = {}, []
    for row in rows:
        key = match_key(row, row["source_section_key"])
        if key in ambiguous:
            location = by_identity.pop((key, row["id"], row["occurrence_key"]), None)
            if location is None:
                return None
            matched[location] = row
            continue
        candidates = available.get(key)
        if not candidates and (pos := row["source_range"]):
            link = positioned.get(pos["start_offset"])
            if link and converted_html_href(row, link["raw_href"], link["origin"]):
                canonical = dict(row, raw_href=link["raw_href"], href=link["href"])
                candidates = available.get(match_key(canonical, row["source_section_key"]))
        if candidates:
            matched[candidates.popleft()] = row
        elif row["origin"] == "explicit_binding" and row["source_range"] is None and row["binding"]:
            sidecar_only.append(row)
        else:
            return None
    return None if by_identity or any(available.values()) else (matched, sidecar_only)


def _verified_sidecar(sidecar, markdown, path, key, section_at):
    locations = []
    links, _ = extract(markdown, path, locators=locations)
    rows = sidecar["declarations"]
    if _match_occurrences(rows, links, locations, section_at) is not None:
        return dict(sidecar, parser_version=SOURCE_PARSER_VERSION)
    parser_version = sidecar.get("parser_version")
    if parser_version not in (None, 2, SOURCE_PARSER_VERSION):
        raise invalid()

    # Only the previous parser's exact declarations qualify for migration.
    # Match old and new parses by their original token locations, never by URL
    # alone. This drops literal examples and keeps edits on surviving links.
    previous_locations = []
    previous, _ = extract(
        markdown, path, legacy=parser_version is None, previous_syntax=parser_version != SOURCE_PARSER_VERSION,
        locators=previous_locations, wiki=False,
    )
    verified = _match_occurrences(rows, previous, previous_locations, section_at, previous_document_key=key)
    if verified is None:
        raise invalid()
    by_location, sidecar_only = verified
    migrated = declarations_for_links(links, key, section_at)
    for row, location in zip(migrated, locations, strict=True):
        if prior := by_location.get(location):
            for name in (
                "id",
                "occurrence_key",
                "binding",
                "binding_origin",
                "basis_target_content_sha256",
                "excluded",
            ):
                row[name] = prior[name]
            if prior["origin"] == "html":
                row.update(origin="html", role=prior["role"])
                if "native_role" in prior:
                    row["native_role"] = prior["native_role"]
    return dict(sidecar, declarations=migrated + sidecar_only, parser_version=SOURCE_PARSER_VERSION)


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
        ordered = sorted((loc["startLine"], row_key, loc["endLine"]) for row_key, loc in sections[key].items())
        starts = [start for start, _, _ in ordered]

        def section_at(line, starts=starts, ordered=ordered):
            i = bisect_right(starts, line) - 1 if line else -1
            return ordered[i][1] if i >= 0 and line <= ordered[i][2] else None

        sidecar = _verified_sidecar(sidecar, document["content"], path, key, section_at)
        count += len(sidecar["declarations"])
        if count > MAX_DECLARATIONS:
            raise BundleError("VKS_BUDGET_EXCEEDED", "资料包引用数量超过上限")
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
                    not valid_binding(binding, row["basis_target_content_sha256"])
                    or "document_key" in binding
                    and (
                        binding["document_key"] not in documents
                        or binding["section_key"] is not None
                        and binding["section_key"] not in sections[binding["document_key"]]
                    )
                )
            ):
                raise invalid()
            seen_ids.add(row["id"])
            occurrences.add(row["occurrence_key"])
        document["metadata"].update(
            reference_sidecar=sidecar,
            reference_sidecar_sha256=sha256(canonical_json(sidecar)).hexdigest(),
        )
