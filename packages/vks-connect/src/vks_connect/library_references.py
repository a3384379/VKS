"""Validate and read the optional frozen reference extension in a local library."""

import base64
import binascii
import json
from collections import defaultdict, deque
from datetime import datetime
from hashlib import sha256

from .library import IDENTITY, SHA256, LibraryError
from .library_cache import MIN_SECTIONS, ReferenceValidationCache
from .reference_traversal import direct_reference_path

try:
    from .document_references import SourceOccurrences
except ModuleNotFoundError as error:
    if error.name != f"{__package__}.document_references":
        raise
    # Editable checkouts share the analyzer source with the service.
    from packages.analyzers.document_references import SourceOccurrences


RESOLUTIONS = (
    "resolved", "missing_document", "missing_section", "ambiguous", "out_of_scope", "unavailable", "unsupported"
)
CONTENT_STATES = ("unchanged", "changed", "unknown")
WARNING_CODES = ("REFERENCE_INDEX_PARTIAL", "REFERENCE_LIMIT_REACHED", "SOURCE_LOCATOR_UNAVAILABLE")
RESOLVER_VERSION = "document-references-v1"
RANGE_BASIS = "document_markdown_unicode_codepoints"
RESPONSE_BYTES = 56 * 1024
CHANGED_NOTICE = "目标内容已变化，引用含义待复核。"
NO_INDEX_NOTICE = "当前成品库未包含文档引用索引。"
UNSUPPORTED = "VKS_REFERENCE_INDEX_UNSUPPORTED"
INVALID = "VKS_REFERENCE_INDEX_INVALID"

ID_PROPERTY = {"type": "string", "pattern": f"^{IDENTITY.pattern}$"}
FILTER_PROPERTIES = {
    "resolution_status": {"type": "array", "items": {"enum": list(RESOLUTIONS)}, "minItems": 1, "uniqueItems": True},
    "content_status": {"type": "array", "items": {"enum": list(CONTENT_STATES)}, "minItems": 1, "uniqueItems": True},
    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
    "cursor": {"type": "string", "minLength": 1, "maxLength": 256},
}
READ_PROPERTIES = {
    **FILTER_PROPERTIES,
    "document_revision_id": ID_PROPERTY,
    "section_id": ID_PROPERTY,
    "direction": {"enum": ["outgoing", "incoming", "both"], "default": "both"},
    "include_excluded": {"type": "boolean", "default": False},
}
CHECK_PROPERTIES = {
    **FILTER_PROPERTIES,
    "include_excluded": {"type": "boolean", "default": False},
    "document_revision_ids": {
        "type": "array", "items": ID_PROPERTY, "minItems": 1, "maxItems": 100, "uniqueItems": True,
    },
}


def _digest(text):
    return sha256(text.encode("utf-8")).hexdigest()


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _shape(row, fields, optional=()):
    if not isinstance(row, dict) or row.keys() - optional != set(fields.split()):
        raise ValueError("reference shape")


def _matches(pattern, value):
    return isinstance(value, str) and bool(pattern.fullmatch(value))


class ReferenceIndex:
    def __init__(self, library, payload, *, exact_documents, cache_root=None, checkpoint=lambda: None):
        self.library = library
        self.scope = {
            "library_ref": library.ref,
            "project_id": library.project_id,
            "snapshot_id": library.snapshot_id,
            "manifest_sha256": library.manifest,
        }
        self.state, self.generation, self.reason, self.error = "not_available", None, NO_INDEX_NOTICE, None
        self.rows, self.by_id = [], {}
        self.outgoing, self.incoming = defaultdict(list), defaultdict(list)
        extension = payload.get("document_references")
        if "document_references" not in payload:
            return
        try:
            if not isinstance(extension, dict) or not exact_documents:
                raise ValueError("reference extension")
            if "version" in extension and (type(extension["version"]) is not int or extension["version"] != 1):
                raise LibraryError("此成品库的引用扩展版本不受支持，请更新连接器。", UNSUPPORTED)
            if "resolver_version" in extension and extension["resolver_version"] != RESOLVER_VERSION:
                raise LibraryError("此成品库的引用解析版本不受支持，请更新连接器。", UNSUPPORTED)
            if "source_parser_version" in extension and (
                type(extension["source_parser_version"]) is not int or extension["source_parser_version"] != 3
            ):
                raise LibraryError("此成品库的引用语法版本不受支持，请更新连接器。", UNSUPPORTED)
            cache = (
                ReferenceValidationCache(cache_root, library.ref)
                if cache_root is not None and len(library.sections) >= MIN_SECTIONS else None
            )
            hit = cache is not None and cache.hit()
            self._load(extension, checkpoint=checkpoint, source_syntax_checked=hit)
            if cache is not None and not hit:
                checkpoint()
                cache.remember()
        except LibraryError as error:
            self.state, self.reason, self.error = "error", str(error), error.code
        except (ValueError, TypeError, KeyError, OverflowError):
            self.state, self.reason, self.error = "error", "成品库文档引用索引损坏，请重新导出。", INVALID

    def _load(self, extension, *, checkpoint, source_syntax_checked=False):
        _shape(extension, "version scope generation index_state generated_at resolver_version references warnings",
               optional=("source_parser_version",))
        expected_scope = {
            "project_id": self.library.project_id,
            "release_id": self.library.snapshot_id,
            "manifest_sha256": self.library.manifest,
        }
        state, warnings, rows = extension["index_state"], extension["warnings"], extension["references"]
        timestamp = extension["generated_at"]
        if (
            extension["scope"] != expected_scope
            or not _matches(SHA256, extension["generation"])
            or not isinstance(timestamp, str) or len(timestamp) > 40
            or datetime.fromisoformat(timestamp).tzinfo is None
            or state not in ("ready", "partial")
            or not isinstance(warnings, list) or len(warnings) > 1000
            or bool(warnings) != (state == "partial")
            or not isinstance(rows, list) or len(rows) > 200000
        ):
            raise ValueError("reference extension")
        missing_positions = set()
        for warning in warnings:
            _shape(warning, "code message source_document_revision_id")
            did = warning["source_document_revision_id"]
            if (
                warning["code"] not in WARNING_CODES
                or not isinstance(warning["message"], str) or not 0 < len(warning["message"]) <= 1000
                or did is not None and did not in self.library.documents
            ):
                raise ValueError("reference warning")
            if warning["code"] == "SOURCE_LOCATOR_UNAVAILABLE":
                missing_positions.add(did)

        identities, occurrences, digests = set(), set(), {}
        source_links = None if source_syntax_checked else {}
        outgoing, incoming = defaultdict(list), defaultdict(list)
        strict_source = "source_parser_version" in extension
        previous_candidates = set()
        for index, row in enumerate(rows):
            if index % 128 == 0:
                checkpoint()
            self._validate(row, digests, missing_positions, source_links, previous_candidates, strict_source, checkpoint)
            source, target = row["source"], row["target"]
            occurrence = (source["document_revision_id"], row["occurrence_key"])
            if row["id"] in identities or occurrence in occurrences:
                raise ValueError("duplicate reference")
            identities.add(row["id"])
            occurrences.add(occurrence)
            outgoing[("document", source["document_revision_id"])].append(row)
            if source["section_revision_id"]:
                outgoing[("section", source["section_revision_id"])].append(row)
            if target["document_revision_id"] is not None:
                incoming[("document", target["document_revision_id"])].append(row)
                if target["section_revision_id"]:
                    incoming[("section", target["section_revision_id"])].append(row)

        for did in previous_candidates:
            checkpoint()
            document = self.library.documents[did]
            if strict_source or not source_links[did].matches_previous_document(
                document.markdown, document.path, outgoing[("document", did)]
            ):
                raise ValueError("source link")

        self.rows = sorted(rows, key=lambda row: row["id"])
        self.by_id = {row["id"]: row for row in self.rows}
        self.outgoing = {key: sorted(value, key=lambda row: row["id"]) for key, value in outgoing.items()}
        self.incoming = {key: sorted(value, key=lambda row: row["id"]) for key, value in incoming.items()}
        self.state = state
        self.reason = "引用检查仅覆盖当前成品中的已索引内容。" if warnings else None
        self.generation = extension["generation"]

    def _content_hash(self, digests, endpoint):
        did, sid = endpoint["document_revision_id"], endpoint["section_revision_id"]
        key = did, sid
        if key not in digests:
            document = self.library.documents[did]
            content = self.library.sections[sid].content if sid is not None else document.markdown
            if content is None:
                raise ValueError("missing Markdown")
            digests[key] = _digest(content)
        return digests[key]

    def _endpoint(self, endpoint):
        _shape(endpoint, "document_revision_id section_revision_id document_stable_key section_stable_key content_sha256")
        for key in ("document_stable_key", "section_stable_key"):
            value = endpoint[key]
            if value is not None and (not isinstance(value, str) or not 0 < len(value) <= 1024):
                raise ValueError("stable key")
        did, sid = endpoint["document_revision_id"], endpoint["section_revision_id"]
        if did is not None and (not _matches(IDENTITY, did) or did not in self.library.documents):
            raise ValueError("document membership")
        if sid is not None and (
            not _matches(IDENTITY, sid) or sid not in self.library.sections
            or did is None or self.library.sections[sid].document_id != did
        ):
            raise ValueError("section membership")

    def _validate(self, row, digests, missing_positions, source_links, previous_candidates, strict_source, checkpoint):
        _shape(row, "id kind origin source target target_kind raw_href source_range resolution_status "
                    "content_status excluded basis_target_content_sha256 occurrence_key declaration_sha256 role",
               optional=("href", "presentation"))
        origin, resolution, content = row["origin"], row["resolution_status"], row["content_status"]
        target_kind, href, basis = row["target_kind"], row["raw_href"], row["basis_target_content_sha256"]
        if (
            row["kind"] != "references" or origin not in ("markdown", "html", "explicit_binding")
            or row["role"] not in ("content", "navigation")
            or row.get("presentation", "link") not in ("link", "embed") or target_kind not in ("document", "section")
            or resolution not in RESOLUTIONS or content not in CONTENT_STATES
            or not isinstance(row["excluded"], bool) or not isinstance(href, str) or not 0 < len(href) <= 4096
            or ("href" in row and (not isinstance(row["href"], str) or not 0 < len(row["href"]) <= 4096))
            or not _matches(IDENTITY, row["id"]) or not _matches(IDENTITY, row["occurrence_key"])
            or not _matches(SHA256, row["declaration_sha256"])
            or basis is not None and not _matches(SHA256, basis)
        ):
            raise ValueError("reference")
        source, target = row["source"], row["target"]
        self._endpoint(source)
        self._endpoint(target)
        did = source["document_revision_id"]
        source_hash = self._content_hash(digests, {**source, "section_revision_id": None})
        if did is None or source["content_sha256"] != source_hash:
            raise ValueError("source digest")
        position = row["source_range"]
        if position is None:
            if origin != "explicit_binding" and did not in missing_positions and None not in missing_positions:
                raise ValueError("source range")
        else:
            _shape(position, "basis start_offset end_offset")
            start, end = position["start_offset"], position["end_offset"]
            if (
                position["basis"] != RANGE_BASIS or type(start) is not int or type(end) is not int
                or not 0 <= start < end <= len(self.library.documents[did].markdown)
            ):
                raise ValueError("source range")
            if source_links is not None:
                if did not in source_links:
                    checkpoint()
                    document = self.library.documents[did]
                    source_links[did] = SourceOccurrences(document.markdown, document.path)
                if not source_links[did].take(row, position, strict_raw=strict_source):
                    previous_candidates.add(did)
        target_doc, target_sec, target_hash = (
            target["document_revision_id"], target["section_revision_id"], target["content_sha256"]
        )
        if target_kind == "document" and (target_sec is not None or target["section_stable_key"] is not None):
            raise ValueError("document target")
        if resolution == "resolved":
            if (
                target_doc is None or (target_kind == "section") != (target_sec is not None)
                or target_hash != self._content_hash(digests, target)
            ):
                raise ValueError("target digest")
            if content == "unknown" and basis is not None and (target_sec or not self.library.documents[target_doc].partial):
                raise ValueError("target content state")
            if content != "unknown" and (basis is None or (content == "changed") != (basis != target_hash)):
                raise ValueError("target content state")
        elif (
            content != "unknown" or target_hash is not None or target_sec is not None
            or (target_doc is not None) != (resolution == "missing_section")
            or resolution == "missing_section" and target_kind != "section"
            or resolution in ("out_of_scope", "unavailable")
            and any((basis, target["document_stable_key"], target["section_stable_key"]))
        ):
            raise ValueError("unresolved target")

    def capabilities(self):
        available = self.generation is not None
        return {
            "document_references": available,
            "document_references_version": 1 if available else None,
            "reference_index_state": self.state,
            "reference_generation": self.generation,
            "reference_index_reason": self.reason,
            **({"reference_index_error": self.error} if self.error else {}),
        }

    def _base(self):
        if self.error:
            raise LibraryError(self.reason, self.error)
        return {
            "scope": self.scope,
            "generation": self.generation,
            "index_state": self.state,
            "items": [],
            "next_cursor": None,
            "truncated": False,
            **({"reason": self.reason} if self.reason else {}),
        }

    def _describe(self, endpoint):
        did, sid = endpoint["document_revision_id"], endpoint["section_revision_id"]
        document = self.library.documents.get(did)
        section = self.library.sections.get(sid)
        return {
            **endpoint,
            "document_title": document.title if document else None,
            "section_title": section.title if section else None,
            "file_url": self.library.url(sid, document_revision_id=None if sid else did) if document else None,
        }

    def _effective(self, row):
        override = self.library.workbench.embed_overrides.get(row["id"])
        if override is None:
            return row
        updated, embed = override
        if updated is not None:
            sid = updated["target"]["section_revision_id"]
            target = {key: updated["target"].get(key) for key in row["target"]}
            return {**updated, "target": target, "target_kind": "section" if sid else "document"}
        target = {**dict.fromkeys(row["target"]), **((embed or {}).get("target") or {})}
        return {
            **row,
            "target": target,
            "resolution_status": embed["resolution_status"] if embed else "unavailable",
            "content_status": embed["content_status"] if embed else "unknown",
            "embed_projection": embed,
        }

    def _item(self, row, direction):
        source, target = self._describe(row["source"]), self._describe(row["target"])
        if row["resolution_status"] == "resolved" and target["content_sha256"] is None:
            sid, did = target["section_revision_id"], target["document_revision_id"]
            content = self.library.sections[sid].content if sid else self.library.documents[did].markdown
            if content is not None:
                target["content_sha256"] = _digest(content)
        embed = row.get("embed_projection")
        if embed and target.get("scope_relation") == "pinned_dependency":
            file_url = self.library.url(document_revision_id=source["document_revision_id"], reference_id=row["id"])
            target.update(document_title=embed.get("target_document_title"), section_title=embed.get("target_section_title"),
                          file_url=file_url if embed.get("markdown") else None)
        kind = row["target_kind"]
        if embed and row["resolution_status"] == "resolved":
            kind = "section" if target["section_revision_id"] else "document"
        position = row["source_range"]
        excerpt = None
        if position is not None:
            document = self.library.documents[source["document_revision_id"]]
            start, end = position["start_offset"], position["end_offset"]
            excerpt = document.markdown[start:min(end, start + 300)]
        return {
            "reference_id": row["id"],
            "direction": direction,
            "kind": row["kind"],
            "origin": row["origin"],
            "role": row["role"],
            "target_kind": kind,
            "source": source,
            "target": target,
            **{f"{side}_{key}": endpoint[key] for side, endpoint in (("source", source), ("target", target))
               for key in ("document_revision_id", "section_revision_id", "document_title", "section_title", "file_url")},
            "target_content_sha256": target["content_sha256"],
            "basis_target_content_sha256": row["basis_target_content_sha256"],
            "resolution_status": row["resolution_status"],
            "content_status": row["content_status"],
            "excluded": row["excluded"],
            "raw_href": row["raw_href"],
            **({"href": row["href"]} if "href" in row else {}),
            "excerpt": excerpt,
            "occurrence": {key: row[key] for key in ("occurrence_key", "source_range", "declaration_sha256")},
            **({"notice": CHANGED_NOTICE} if row["content_status"] == "changed" else {}),
        }

    def _page(self, result, rows, filters, limit, cursor, build_item):
        scope_key = _digest(_json([self.scope, self.generation, filters, limit]))
        offset = 0
        if cursor is not None:
            try:
                data = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
                if (
                    not isinstance(data, list) or len(data) != 2 or data[0] != scope_key
                    or type(data[1]) is not int or not 0 < data[1] < len(rows)
                ):
                    raise ValueError("cursor")
                offset = data[1]
            except (ValueError, TypeError, UnicodeError, binascii.Error, RecursionError):
                raise LibraryError("引用分页参数或索引已变化，请从首页读取。", "VKS_REFERENCE_CURSOR_STALE") from None
        elif not rows:
            return result

        for row in rows[offset:offset + limit]:
            result["items"].append(build_item(row))
            if len(_json(result).encode()) > RESPONSE_BYTES - 256:
                result["items"].pop()
                if not result["items"]:
                    raise LibraryError("引用结果超出大小上限。", "VKS_BUDGET_EXCEEDED")
                break
        position = offset + len(result["items"])
        if position < len(rows):
            result["truncated"] = True
            result["next_cursor"] = base64.urlsafe_b64encode(_json([scope_key, position]).encode()).decode()
        return result

    @staticmethod
    def _matches_states(row, resolution_status, content_status):
        return (not resolution_status or row["resolution_status"] in resolution_status) and (
            not content_status or row["content_status"] in content_status
        )

    def _incoming_rows(self, node):
        for _, row, embed in self.library.workbench._adjacent(node, "incoming"):
            if embed:
                row = self.by_id.get(embed["reference_id"])
            if row is not None:
                yield row

    def read(self, *, document_revision_id=None, section_id=None, direction="both", resolution_status=(),
             content_status=(), include_excluded=False, limit=20, cursor=None):
        if (document_revision_id is None) == (section_id is None):
            raise LibraryError("请输入一个准确的文档或章节修订 ID。", "VKS_INVALID_INPUT")
        if section_id is not None and section_id not in self.library.sections or (
            document_revision_id is not None and document_revision_id not in self.library.documents
        ):
            raise LibraryError("成品库未包含指定的文档或章节。", "VKS_TARGET_UNAVAILABLE")
        result = self._base()
        key = ("section", section_id) if section_id else ("document", document_revision_id)
        by_id = {}
        for side in ("outgoing", "incoming"):
            if direction not in ("both", side):
                continue
            if side == "incoming":
                did = self.library.sections[section_id].document_id if section_id else document_revision_id
                rows = self._incoming_rows((did, section_id))
            else:
                rows = self.outgoing.get(key, ())
            for row in rows:
                row = self._effective(row)
                if (include_excluded or not row["excluded"]) and self._matches_states(row, resolution_status, content_status):
                    rid = row["id"]
                    by_id[rid] = (row, "both" if rid in by_id else side)
        rows = [by_id[rid] for rid in sorted(by_id)]
        return self._page(
            result, rows, ["read", key, direction, sorted(resolution_status), sorted(content_status), include_excluded],
            limit, cursor, lambda item: self._item(*item)
        )

    def check(self, *, document_revision_ids=(), resolution_status=(), content_status=(),
              include_excluded=False, limit=20, cursor=None):
        if any(did not in self.library.documents for did in document_revision_ids):
            raise LibraryError("成品库未包含指定的文档。", "VKS_TARGET_UNAVAILABLE")
        result = self._base()
        documents = set(document_revision_ids)
        relevant = [self._effective(row) for row in self.rows
                    if not documents or row["source"]["document_revision_id"] in documents]
        active = [row for row in relevant if not row["excluded"]]
        result["summary"] = {
            "checked_reference_count": len(relevant),
            "unresolved_reference_count": sum(row["resolution_status"] != "resolved" for row in active),
            "changed_reference_count": sum(row["content_status"] == "changed" for row in active),
            "excluded_reference_count": len(relevant) - len(active),
        } if self.generation else None
        rows = [
            row for row in (relevant if include_excluded else active)
            if self._matches_states(row, resolution_status, content_status)
            and (resolution_status or content_status or row["excluded"] or row["resolution_status"] != "resolved"
                 or row["content_status"] == "changed")
        ]
        return self._page(
            result, rows, ["check", sorted(documents), sorted(resolution_status), sorted(content_status), include_excluded],
            limit, cursor, lambda row: self._item(row, "outgoing")
        )

    def preview(self, row, quota=480):
        target = row["target"]
        sid, did = target["section_revision_id"], target["document_revision_id"]
        if sid:
            return {**self.library.reference(sid), "excerpt": self.library.sections[sid].content[:quota]}
        document = self.library.documents[did]
        headings = (self.library.sections[section].title for section in document.section_ids[:10])
        return {
            "section_id": None, "title": document.title, "document_title": document.title,
            "file_url": self.library.url(document_revision_id=did), "excerpt": "\n".join(headings)[:quota],
        }

    @staticmethod
    def _path(edge):
        return direct_reference_path(
            edge["source"]["section_revision_id"],
            edge["id"],
            edge["target"]["document_revision_id"],
            edge["target"]["section_revision_id"],
        )

    def expand_search(self, direct, limit, max_related, *, checkpoint=lambda: None):
        slots = min(max_related, limit // 2) if self.generation else 0
        seeds = direct[:limit - slots]
        rows = [dict(item) for item in seeds]
        visited = {("section", item["section_id"]) for item in rows}
        queues = deque(
            iter(self.outgoing.get(("section", item["section_id"]), ())) for item in seeds
        ) if slots else deque()
        remaining, inspected = slots, 0
        while queues and remaining:
            edges = queues.popleft()
            for edge in edges:
                inspected += 1
                if inspected % 128 == 0:
                    checkpoint()
                if edge["resolution_status"] != "resolved" or edge["excluded"] or edge["role"] != "content":
                    continue
                target = edge["target"]
                sid, did = target["section_revision_id"], target["document_revision_id"]
                key = edge["target_kind"], sid or did
                if key in visited:
                    continue
                item = {
                    **self.preview(edge),
                    "target_kind": key[0], "document_revision_id": did,
                    "retrieval_origin": "reference", "match": "reference", "reference_path": self._path(edge),
                    "resolution_status": "resolved", "content_status": edge["content_status"],
                    "binding_count": len(self.library.section_bindings.get(sid, ())),
                    **({"notice": CHANGED_NOTICE} if edge["content_status"] == "changed" else {}),
                }
                visited.add(key)
                rows.append(item)
                queues.append(edges)
                remaining -= 1
                break
        rows.extend(dict(item) for item in direct[len(seeds):] if ("section", item["section_id"]) not in visited)
        rows = rows[:limit]
        if slots:
            seed_ids = {item["section_id"] for item in seeds}
            for item in rows:
                checkpoint()
                key = ("section", item["section_id"]) if item["section_id"] else ("document", item["document_revision_id"])
                original = item.get("reference_path", {}).get("reference_id")
                paths = []
                for edge in self.incoming.get(key, ()):
                    inspected += 1
                    if inspected % 128 == 0:
                        checkpoint()
                    if (edge["id"] != original and edge["target_kind"] == key[0] and not edge["excluded"]
                            and edge["role"] == "content" and edge["source"]["section_revision_id"] in seed_ids):
                        paths.append(self._path(edge))
                        if len(paths) == 6:
                            break
                if paths:
                    item["reference_paths"] = paths
        truncated = False
        while rows:
            quota = min(480, 6000 // len(rows))
            used = sum(min(quota, len(item["excerpt"])) for item in rows)
            extra = 6000 - used
            order = sorted(range(len(rows)), key=lambda index: rows[index]["match"] == "reference")
            balanced = list(rows)
            for index in order:
                item = rows[index]
                chars = min(len(item["excerpt"]), quota + extra)
                balanced[index] = {**item, "excerpt": item["excerpt"][:chars]}
                extra -= max(0, chars - quota)
            if len(_json(balanced).encode()) <= RESPONSE_BYTES - 256:
                rows = balanced
                break
            rows.pop()
            truncated = True
        return rows, {
            "reference_index_state": self.state,
            "reference_result_count": sum(item["match"] == "reference" for item in rows),
            **({"reference_index_reason": self.reason} if self.reason else {}),
            **({"truncated": True} if truncated else {}),
        }
