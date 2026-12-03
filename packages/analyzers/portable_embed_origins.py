"""Verify the original bytes, exact body ranges and edges of bundled embed origins."""

from base64 import b64decode
from binascii import Error as Base64Error
from hashlib import sha256

from .document_references import extract
from .vks_ingest import BundleError, canonical_json, safe_path

MAX_ORIGIN_DOCUMENTS = 50
MAX_ORIGIN_BYTES = 1_500_000


def archive_error():
    return BundleError("VKS_EMBED_MANIFEST_INVALID", "固定嵌入来源的正文、位置或依赖摘要不匹配")


def commitment(origin):
    return sha256(canonical_json({key: value for key, value in origin.items() if key != "archive_sha256"})).hexdigest()


def section_body(lines, start, end):
    return "\n".join(lines[start - 1 : end]).rstrip("\r\n")


def verified_origin_documents(origins):
    """Return immutable source records keyed by the original manifest and revision."""
    result, archive_ids, count, size = {}, set(), 0, 0
    for origin in origins:
        origin_key = (origin["release_id"], origin["manifest_sha256"])
        if origin_key in archive_ids or origin["archive_sha256"] != commitment(origin):
            raise archive_error()
        archive_ids.add(origin_key)
        keys, chapter_keys = set(), set()
        for doc in origin["documents"]:
            count += 1
            key = (*origin_key, doc["revision_id"])
            artifact = doc["artifact"]
            try:
                raw = b64decode(artifact["base64"], validate=True)
                raw_text = raw.decode(artifact["encoding"])
                path = safe_path(artifact["path"])
            except (ValueError, UnicodeError, LookupError, Base64Error):
                raise archive_error() from None
            markdown = doc["markdown"]
            size += len(raw) + len(markdown.encode())
            if (
                count > MAX_ORIGIN_DOCUMENTS
                or size > MAX_ORIGIN_BYTES
                or key in result
                or doc["key"] in keys
                or sha256(raw).hexdigest() != artifact["sha256"]
                or sha256(markdown.encode()).hexdigest() != doc["content_sha256"]
                or raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
                != markdown.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
            ):
                raise archive_error()
            types = {
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
                ".gif": "image/gif",
            }
            paths = {path.casefold()}
            for asset in doc.get("assets", []):
                try:
                    pieces = b64decode(asset["base64"], validate=True)
                    asset_path = safe_path(asset["path"])
                except (ValueError, Base64Error):
                    raise archive_error() from None
                size += len(pieces)
                extension = "." + asset_path.rsplit(".", 1)[-1].casefold()
                if (
                    not pieces
                    or size > MAX_ORIGIN_BYTES
                    or asset_path.casefold() in paths
                    or sha256(pieces).hexdigest() != asset["sha256"]
                    or types.get(extension) != asset["media_type"]
                ):
                    raise archive_error()
                paths.add(asset_path.casefold())
            keys.add(doc["key"])
            result[key] = doc
            ids, keys_here, last_start = set(), set(), 0
            lines = markdown.splitlines()
            for chapter in doc["sections"]:
                cid, ckey, start, end, body = (
                    chapter["revision_id"],
                    chapter["key"],
                    chapter["start_line"],
                    chapter["end_line"],
                    chapter["markdown"],
                )
                size += len(body.encode())
                if (
                    size > MAX_ORIGIN_BYTES
                    or cid in ids
                    or ckey in chapter_keys
                    or not last_start <= start <= end <= max(1, len(lines))
                    or sha256(body.encode()).hexdigest() != chapter["content_sha256"]
                    or body.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") != section_body(lines, start, end)
                ):
                    raise archive_error()
                ids.add(cid)
                chapter_keys.add(ckey)
                keys_here.add(ckey)
                last_start = start
            if doc["edges"]:
                declarations, _ = extract(markdown, path)
                positions = {
                    (loc["start_offset"], loc["end_offset"]): ref["raw_href"]
                    for ref in declarations
                    if (loc := ref.get("source_range"))
                }
                edges, used_positions = set(), set()
                for edge in doc["edges"]:
                    if edge["reference_id"] in edges or (
                        edge["source_section_key"] is not None and edge["source_section_key"] not in keys_here
                    ):
                        raise archive_error()
                    edges.add(edge["reference_id"])
                    if span := edge["source_range"]:
                        where = span["start_offset"], span["end_offset"]
                        if (
                            where in used_positions
                            or where not in positions
                            or (edge["raw_href"] is not None and positions[where] != edge["raw_href"])
                        ):
                            raise archive_error()
                        used_positions.add(where)
    for key, doc in result.items():
        for edge in doc["edges"]:
            target = edge["target"]
            if edge["resolution_status"] == "resolved":
                if target is None or match_target(result, target) is None:
                    raise archive_error()
                if edge["mode"] == "follow_scope" and key[:2] != (
                    target["release_id"],
                    target["origin_manifest_sha256"],
                ):
                    raise archive_error()
            elif target is not None:
                raise archive_error()
    return result


def match_target(documents, target):
    key = (target["release_id"], target["origin_manifest_sha256"], target["document_revision_id"])
    doc = documents.get(key)
    if doc is None or doc["key"] != target["document_key"]:
        return None
    item = doc
    if target.get("section_revision_id"):
        item = next(
            (
                chapter
                for chapter in doc["sections"]
                if chapter["revision_id"] == target["section_revision_id"]
                and chapter["key"] == target.get("section_key")
            ),
            None,
        )
    elif target.get("section_key"):
        return None
    if item and item["content_sha256"] == target["content_sha256"]:
        return item
    return None
