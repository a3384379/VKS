"""Read immutable knowledge workbench extensions in one selected HTML file."""

import json
from collections import OrderedDict
from hashlib import sha256
from threading import RLock
from uuid import NAMESPACE_URL, uuid5

from .knowledge_filters import matches
from .library import IDENTITY, SHA256, LibraryError
from .reference_traversal import Edge, direct_reference_path, evidence_attribution, traverse

PAGE_BYTES = 56 * 1024
KINDS = {"text", "date", "boolean", "number", "select", "multi_select"}
SYSTEM_FIELDS = {
    "title",
    "document_title",
    "system.path",
    "system.source",
    "updated_at",
    "body_updated_at",
    "system.release",
    "references.content_status",
    "references.resolution_status",
}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def digest(value):
    return sha256(value.encode()).hexdigest()


def unavailable(feature):
    return LibraryError(f"此成品库未包含可用的{feature}。", "VKS_CAPABILITY_UNAVAILABLE")


def invalid():
    return LibraryError("筛选参数或版本无效。", "VKS_LIBRARY_INVALID_INPUT")


class LibraryWorkbench:
    def __init__(self, library, payload):
        self.library = library
        facts = {
            "project_id": library.project_id,
            "release_id": library.snapshot_id,
            "manifest_sha256": library.manifest,
        }
        self.scope = {**facts, "scope_fingerprint": digest(canonical({"version": "knowledge-scope-v1", **facts}))}
        self.schema = self._load(payload, "knowledge_schema", self._schema)
        self.properties = self._load(payload, "knowledge_properties", self._properties) if self.schema else None
        self.views = self._load(payload, "knowledge_views", self._views)
        self.embeds = self._load(payload, "document_embeds", self._embeds)
        self.packs = OrderedDict()
        self.lock = RLock()

    def _load(self, payload, key, loader):
        try:
            row = payload.get(key)
            if row is not None and type(row["version"]) is int and row["version"] == 1 and row["scope"] == self.scope:
                return loader(row)
        except (TypeError, ValueError, KeyError, AttributeError, RecursionError, LibraryError):
            pass
        return None

    def _schema(self, ext):
        schema = ext["schema"]
        props = schema["properties"]
        if (
            schema["available"] is not True
            or type(schema["schema_version"]) is not int
            or not 1 <= schema["schema_version"]
            or not isinstance(props, list)
            or len(props) > 64
            or digest(canonical({"properties": props})) != schema["sha256"]
        ):
            raise ValueError("property definitions")
        ids, keys = set(), set()
        for row in props:
            if (
                not IDENTITY.fullmatch(row["property_id"])
                or not IDENTITY.fullmatch(row["key"])
                or row["type"] not in KINDS
                or row["property_id"] in ids
                or row["key"] in keys
                or not isinstance(row["label"], str)
            ):
                raise ValueError("property definition")
            ids.add(row["property_id"])
            keys.add(row["key"])
        return schema

    def _properties(self, ext):
        schema = {row["property_id"] for row in self.schema["properties"]}
        facts = {}
        for key, source in (("documents", self.library.documents), ("sections", self.library.sections)):
            rows = ext[key]
            if not isinstance(rows, dict) or rows.keys() != source.keys():
                raise ValueError("property records")
            for rid, row in rows.items():
                obj = source[rid]
                body = obj.content if key == "sections" else obj.markdown
                if (
                    not IDENTITY.fullmatch(row["entity_id"])
                    or not isinstance(row["key"], str)
                    or len(row["key"]) > 1000
                    or (row["content_sha256"] is not None and row["content_sha256"] != digest(body))
                    or not row["properties"].keys() <= schema
                    or not row["fields"].keys() <= SYSTEM_FIELDS
                ):
                    raise ValueError("property record")
                facts[rid] = row
        return facts

    def _views(self, ext):
        output = {}
        if not isinstance(ext["items"], list) or len(ext["items"]) > 50:
            raise ValueError("view records")
        for row in ext["items"]:
            key = row["view_id"], row["row_version"]
            definition = row["definition"]
            if (
                not IDENTITY.fullmatch(key[0])
                or type(key[1]) is not int
                or key[1] < 1
                or key in output
                or row["definition_sha256"] != digest(canonical(definition))
                or definition["version"] != 1
                or definition["scope"]["mode"] != "frozen"
                or not isinstance(row["name"], str)
            ):
                raise ValueError("view definition")
            output[key] = row
        return output

    def _embeds(self, ext):
        def check_item(item, depth):
            if depth > 4 or not IDENTITY.fullmatch(item["reference_id"]):
                raise ValueError("embed depth")
            source = item["source"]
            if source["source_scope"]["project_id"] != self.library.project_id:
                raise ValueError("embed source")
            for ref in (source, item.get("target")):
                if ref is None:
                    continue
                scope = ref["source_scope"]
                if (
                    not IDENTITY.fullmatch(ref["document_revision_id"])
                    or not SHA256.fullmatch(ref["content_sha256"])
                    or scope["project_id"] != self.library.project_id
                    or not SHA256.fullmatch(scope["manifest_sha256"])
                    or not IDENTITY.fullmatch(scope["release_id"])
                ):
                    raise ValueError("embed endpoint")
                facts = {key: scope[key] for key in ("project_id", "release_id", "manifest_sha256")}
                if scope["scope_fingerprint"] != digest(canonical({"version": "knowledge-scope-v1", **facts})):
                    raise ValueError("embed version")
                if ref["scope_relation"] == "root" and scope == self.scope:
                    did = ref["document_revision_id"]
                    sid = ref.get("section_revision_id")
                    if did not in self.library.documents or (
                        sid and (sid not in self.library.sections or self.library.sections[sid].document_id != did)
                    ):
                        raise ValueError("embed membership")
            target = item.get("target")
            if (
                "markdown" in item
                and item["markdown"] is not None
                and (not target or digest(item["markdown"]) != target["content_sha256"])
            ):
                raise ValueError("embed text")
            for child in item["dependencies"]:
                check_item(child, depth + 1)

        result = ext["documents"]
        if not result.keys() <= self.library.documents.keys():
            raise ValueError("embed documents")
        for did, row in result.items():
            overrides = row.get("unrendered_targets", {})
            if not isinstance(overrides, dict) or len(overrides) > 200_000:
                raise ValueError("embed traversal overrides")
            for rid, target in overrides.items():
                if not IDENTITY.fullmatch(rid):
                    raise ValueError("embed traversal reference")
                if target is not None:
                    doc, sid = target["document_revision_id"], target["section_revision_id"]
                    if (
                        doc not in self.library.documents
                        or (sid is not None and
                            (sid not in self.library.sections or self.library.sections[sid].document_id != doc))
                        or target["content_status"] not in {"unchanged", "changed", "unknown"}
                    ):
                        raise ValueError("embed traversal target")
            for sid, fingerprint in row.get("section_composite_content_fingerprints", {}).items():
                if (
                    sid not in self.library.sections or self.library.sections[sid].document_id != did
                    or not SHA256.fullmatch(fingerprint)
                ):
                    raise ValueError("embed section fingerprint")
            for item in row["items"]:
                if item["source"]["document_revision_id"] != did or item["source"]["source_scope"] != self.scope:
                    raise ValueError("embed host")
                check_item(item, 1)
        return result

    def capabilities(self):
        return {
            "properties": "ready" if self.properties is not None else "not_available",
            "saved_views": "ready" if self.views is not None else "not_available",
            "embeds": (
                "not_available"
                if self.embeds is None
                else "partial"
                if any(row.get("truncated") for row in self.embeds.values())
                else "ready"
            ),
            "reference_depth_max": 3 if self.library.references.generation or self.embeds else 0,
            "evidence_collection": "ready" if self.properties is not None else "not_available",
            "maintenance_execution": "not_available",
            "batch_write": "not_available",
            "directory_watch": "not_available",
        }

    def view_list(self, offset=0):
        if self.views is None:
            raise unavailable("保存视图")
        start = list(self.views.values())
        if not 0 <= offset <= len(start):
            raise invalid()
        result = {"scope": self.scope, "items": [], "next_offset": None}
        for row in start[offset : offset + 10]:
            result["items"].append(
                dict(row, compatible=row["definition"]["scope"]["release_id"] == self.library.snapshot_id)
            )
            if len(canonical(result).encode()) > PAGE_BYTES - 512:
                result["items"].pop()
                break
        end = offset + len(result["items"])
        if end < len(start):
            if offset == end:
                raise LibraryError("保存视图定义超出响应预算。", "VKS_BUDGET_EXCEEDED")
            result["next_offset"] = end
        return result

    def _fields(self, did, sid):
        document = self.library.documents[did]
        row = self.properties[sid or did]
        return {
            "title": self.library.sections[sid].title if sid else document.title,
            "document_title": document.title,
            "system.path": document.path,
            **row["fields"],
            **{"property:" + key: item["value"] for key, item in row["properties"].items()},
        }

    def _filter(self, expression):
        if self.schema is None:
            raise unavailable("属性定义")
        schema = self.schema["properties"]
        aliases = {"props." + item["key"]: "property:" + item["property_id"] for item in schema}
        fields = SYSTEM_FIELDS | set(aliases.values())
        count = 0

        def normalize(node, depth):
            nonlocal count
            if not isinstance(node, dict):
                raise invalid()
            if len(node) == 1 and set(node) & {"and", "or"}:
                key, values = next(iter(node.items()))
                if (
                    depth >= 2
                    or not isinstance(values, list)
                    or len(values) > 20
                    or not values
                    and (depth or key == "or")
                ):
                    raise invalid()
                return {key: [normalize(child, depth + 1) for child in values]}
            count += 1
            if count > 20 or not {"field", "op"} <= node.keys() or not node.keys() <= {"field", "op", "value"}:
                raise invalid()
            field, op = node["field"], node["op"]
            field = aliases.get(field, field)
            others = {"eq", "ne", "contains", "contains_all", "contains_any", "range"}
            if field not in fields or op not in {"exists", "missing", *others} or ("value" in node) != (op in others):
                raise invalid()
            if op in {"contains_all", "contains_any", "range"} and (
                not isinstance(node["value"], list)
                or not 1 <= len(node["value"]) <= 32
                or op == "range"
                and len(node["value"]) != 2
            ):
                raise invalid()
            return {**node, "field": field}

        try:
            return normalize(expression, 0)
        except (TypeError, KeyError):
            raise invalid() from None

    def selection(self, *, view_id=None, view_row_version=None, property_filter=None):
        if bool(view_id) != bool(view_row_version):
            raise invalid()
        if not view_id and property_filter is None:
            return None, None
        if self.properties is None:
            raise unavailable("属性")
        definition = {"object_kind": "document", "query": "", "filter": {"and": []}}
        if view_id:
            if self.views is None:
                raise unavailable("保存视图")
            record = self.views.get((view_id, view_row_version))
            if record is None or record["definition"]["scope"]["release_id"] != self.library.snapshot_id:
                raise LibraryError("此成品库不含该视图的准确版本。", "VKS_VIEW_INCOMPATIBLE")
            definition = record["definition"]
        ast = self._filter(definition["filter"])
        supplemental = self._filter(property_filter) if property_filter is not None else {"and": []}
        query = definition["query"].casefold()
        documents, sections = set(), set()
        try:
            for did, document in self.library.documents.items():
                for sid in document.section_ids if definition["object_kind"] == "section" else (None,):
                    fields = self._fields(did, sid)
                    if query and not any(
                        query in value.casefold()
                        for value in (
                            fields["title"],
                            fields["document_title"],
                            fields["system.path"],
                            *(fields.get("property:prop_aliases") or []),
                        )
                    ):
                        continue
                    if matches(fields, ast) and matches(fields, supplemental):
                        documents.add(did)
                        sections.update((sid,) if sid else document.section_ids)
        except (TypeError, ValueError):
            raise invalid() from None
        return documents, sections

    def read_embeds(self, *, document_revision_id, section_id=None, offset=0, reference_id=None):
        if self.embeds is None:
            raise unavailable("文档嵌入")
        if document_revision_id not in self.library.documents or (
            section_id and self.library.section(section_id).document_id != document_revision_id
        ):
            raise LibraryError("此成品库未包含该位置。", "VKS_TARGET_UNAVAILABLE")
        projection = self.embeds.get(document_revision_id, {})
        items = [
            item
            for item in projection.get("items", ())
            if (not section_id or item["source"].get("section_revision_id") == section_id)
            and (reference_id is None or item["reference_id"] == reference_id)
        ]
        if not 0 <= offset <= len(items):
            raise invalid()
        page = {
            "scope": self.scope,
            "items": [],
            "next_offset": None,
            "composite_content_fingerprint": self._composite(projection, section_id),
            "truncated": projection.get("truncated", False),
        }
        for item in items[offset : offset + 3]:
            page["items"].append(item)
            if len(canonical(page).encode()) > PAGE_BYTES - 512:
                # Keep accurate source identity and expose full bodies through the reader.
                page["items"][-1] = {k: v for k, v in item.items() if k not in {"markdown", "dependencies"}}
                page["truncated"] = True
                if len(canonical(page).encode()) > PAGE_BYTES - 512:
                    page["items"].pop()
                    break
        end = offset + len(page["items"])
        if end < len(items):
            if end == offset:
                raise LibraryError("嵌入详情超出响应预算。", "VKS_BUDGET_EXCEEDED")
            page["next_offset"] = end
        return page

    def expand(self, direct, limit, max_related, depth, *, allowed=None, within_view=False, checkpoint=lambda: None):
        refs = self.library.references
        start = direct[: limit - min(max_related, limit // 2)]
        seeds = {(self.library.sections[row["section_id"]].document_id, row["section_id"]): dict(row) for row in start}
        stop = []
        summary = {
            "reference_index_state": refs.state,
            "requested_depth": depth,
            "reached_depth": 0,
            "reference_result_count": 0,
            "scope_limited": "exported_current_file",
            "stop_reasons": stop,
        }
        if not depth or not seeds or not max_related:
            return direct, summary
        if not refs.generation and not self.embeds:
            stop.append("index_unavailable")
            return direct, summary
        pinned = {}

        def outgoing(node):
            did, sid = node
            projection = (self.embeds or {}).get(did, {})
            embedded = {
                item["reference_id"]: item for item in projection.get("items", ())
                if not sid or item["source"].get("section_revision_id") == sid
            }
            overrides = projection.get("unrendered_targets", {})
            incomplete = projection.get("truncated") and "unrendered_targets" not in projection
            for row in refs.outgoing.get(("section", sid) if sid else ("document", did), ()):
                rid = row["id"]
                item = embedded.pop(rid, None)
                if row["role"] != "content" or row["excluded"]:
                    yield row, None
                elif item is not None:
                    yield None, item
                elif rid in overrides and (target := overrides[rid]) is not None:
                    yield dict(
                        row, presentation="embed", target=target,
                        content_status=target["content_status"], resolution_status="resolved",
                    ), None
                elif incomplete or rid in overrides:
                    if "index_unavailable" not in stop:
                        stop.append("index_unavailable")
                    yield None, None
                else:
                    yield row, None
            for item in embedded.values():
                yield None, item

        def project(rows):
            for row, embed in rows:
                if row is None and embed is None:
                    yield None
                    continue
                if embed and (embed["resolution_status"] != "resolved" or not embed.get("target")):
                    yield None
                    continue
                if row and (row["role"] != "content" or row["resolution_status"] != "resolved" or row["excluded"]):
                    yield None
                    continue
                value = row or embed
                source, target = value["source"], value["target"]
                did, sid = target["document_revision_id"], target.get("section_revision_id")
                historical = bool(embed and target["scope_relation"] == "pinned_dependency")
                if within_view and allowed is not None and (historical or (sid or did) not in allowed):
                    yield None
                    continue
                ref_id = value.get("reference_id") or value["id"]
                step = {
                    "edge_kind": "embed" if embed or row.get("presentation") == "embed" else "explicit_reference",
                    "reference_id": ref_id,
                    "source_document_revision_id": source["document_revision_id"],
                    "source_section_revision_id": source.get("section_revision_id"),
                    "target_document_revision_id": did,
                    "target_section_revision_id": sid,
                    "content_status": value["content_status"],
                }
                if historical:
                    step["source_scope"] = target["source_scope"]
                    pinned[ref_id] = embed
                yield Edge((did, sid), step, leaf=historical)

        graph = traverse(seeds, seeds, depth, min(max_related, limit // 2), outgoing, project, checkpoint=checkpoint)
        output = list(seeds.values())
        for key, row in seeds.items():
            if paths := graph.paths.get(key):
                row["traversal"] = paths[0].dto()
                if len(paths) > 1:
                    row["traversal_paths"] = [path.dto() for path in paths[1:]]
        for did, sid in graph.added:
            paths = graph.paths[did, sid]
            step = paths[0].edges[-1].step
            if embed := pinned.get(step["reference_id"]):
                host = step["source_document_revision_id"]
                item = {
                    "section_id": sid,
                    "title": embed.get("target_section_title") or embed["target_document_title"],
                    "document_title": embed["target_document_title"],
                    "document_revision_id": did,
                    "excerpt": (embed.get("markdown") or "")[:480],
                    "file_url": self.library.url(document_revision_id=host),
                    "target_scope": step["source_scope"],
                    "binding_count": 0,
                }
            else:
                if sid:
                    item = {**self.library.reference(sid), "excerpt": self.library.sections[sid].content[:480]}
                else:
                    document = self.library.documents[did]
                    item = {
                        "title": document.title,
                        "document_title": document.title,
                        "section_id": None,
                        "excerpt": (document.markdown or "")[:480],
                        "file_url": self.library.url(document_revision_id=did),
                    }
                item["binding_count"] = len(self.library.section_bindings.get(sid, ()))
            item.update(
                target_kind="section" if sid else "document",
                document_revision_id=did,
                retrieval_origin="reference",
                match="reference",
                traversal=paths[0].dto(),
                resolution_status="resolved",
                content_status=step["content_status"],
            )
            if len(paths[0].edges) == 1:
                item["reference_path"] = direct_reference_path(paths[0].root[1], step["reference_id"], did, sid)
            if len(paths) > 1:
                item["traversal_paths"] = [path.dto() for path in paths[1:]]
            if allowed is not None and (step.get("source_scope") or (sid or did) not in allowed):
                item["outside_view"] = True
            output.append(item)
        emitted = {item["section_id"] for item in output}
        output.extend(row for row in direct[len(start) :] if row["section_id"] not in emitted)
        output = output[:limit]
        summary["reached_depth"] = graph.reached_depth
        stop.extend(graph.stop_reasons)
        remaining_chars = 6000
        bounded = []
        for index, row in enumerate(output):
            allowance = max(1, remaining_chars // (len(output) - index))
            if len(row["excerpt"]) > allowance and "response_budget" not in stop:
                stop.append("response_budget")
            row = {**row, "excerpt": row["excerpt"][:allowance]}
            if len(canonical([*bounded, row]).encode()) > PAGE_BYTES:
                if "response_budget" not in stop:
                    stop.append("response_budget")
                break
            remaining_chars -= len(row["excerpt"])
            bounded.append(row)
        summary["truncated"] = any(reason != "index_unavailable" for reason in stop)
        summary["reference_result_count"] = sum(row.get("match") == "reference" for row in bounded)
        return bounded, summary

    def _pack_cursor(self, pack_id, offset):
        token = digest(canonical([self.library.ref, pack_id, offset, "vks.offline-evidence/1"]))
        return f"{offset}.{token}"

    def _pack_page(self, pack, cursor):
        offset = 0
        if cursor:
            try:
                offset = int(cursor.split(".", 1)[0])
                if not 0 < offset < len(pack["items"]) or cursor != self._pack_cursor(pack["pack_id"], offset):
                    raise ValueError
            except ValueError as exc:
                raise LibraryError("证据续读位置已失效。", "VKS_CURSOR_STALE") from exc
        page = {**pack, "items": [], "next_cursor": None}
        chars = 0
        for row in pack["items"][offset : offset + 8]:
            size = len(row["quote"])
            if chars + size > 6000:
                break
            page["items"].append(row)
            if len(canonical(page).encode()) > PAGE_BYTES - 1024:
                page["items"].pop()
                break
            chars += size
        end = offset + len(page["items"])
        if end < len(pack["items"]):
            if end == offset:
                raise LibraryError("证据条目超出响应预算。", "VKS_BUDGET_EXCEEDED")
            page["next_cursor"] = self._pack_cursor(pack["pack_id"], end)
        return page

    def _source(self, hit):
        sid = hit["section_id"]
        did = hit.get("document_revision_id") or self.library.sections[sid].document_id
        path = hit.get("traversal")
        if hit.get("target_scope") and path:
            step = path["steps"][-1]
            host = step["source_document_revision_id"]
            embed = next(
                (
                    item
                    for item in (self.embeds or {}).get(host, {}).get("items", ())
                    if item["reference_id"] == step["reference_id"]
                ),
                None,
            )
            if embed and embed.get("markdown"):
                return embed["target"], embed["markdown"]
            return None, None
        doc = self.properties.get(did)
        section = self.properties.get(sid) if sid else None
        row = section or doc
        if doc is None or not row["content_sha256"]:
            return None, None
        source = {
            "document_id": doc["entity_id"],
            "document_revision_id": did,
            "document_key": doc["key"],
            "section_revision_id": sid,
            "section_key": section["key"] if section else None,
            "content_sha256": row["content_sha256"],
            "source_scope": self.scope,
            "scope_relation": "root",
        }
        if composite := self._composite((self.embeds or {}).get(did, {}), sid):
            source["composite_content_fingerprint"] = composite
        return source, self.library.sections[sid].content if sid else self.library.documents[did].markdown

    @staticmethod
    def _composite(projection, sid):
        if sid:
            return projection.get("section_composite_content_fingerprints", {}).get(sid)
        return projection.get("composite_content_fingerprint")

    def evidence(
        self,
        *,
        operation,
        pack_id=None,
        cursor=None,
        question=None,
        reference_depth=2,
        dependency_scope="within_release",
        view_id=None,
        view_row_version=None,
        property_filter=None,
        checkpoint=lambda: None,
    ):
        if self.properties is None:
            raise unavailable("证据收集所需的准确文档标识")
        if operation == "read":
            with self.lock:
                pack = self.packs.get(pack_id)
            if pack is None:
                raise LibraryError("证据包已过期，请用同一成品库重新收集。", "VKS_TARGET_UNAVAILABLE")
            return self._pack_page(pack, cursor)
        if operation != "collect" or not question or not question.strip():
            raise invalid()
        docs, sections = self.selection(
            view_id=view_id, view_row_version=view_row_version, property_filter=property_filter,
        )
        allowed = docs | sections if docs is not None else None
        rows = self.library.search(question.strip(), 20, eligible=sections)
        rows, retrieval = self.expand(
            rows,
            20,
            6,
            reference_depth,
            allowed=allowed,
            within_view=dependency_scope == "within_view",
            checkpoint=checkpoint,
        )
        items = []
        for hit in rows:
            checkpoint()
            source, original = self._source(hit)
            quote = hit["excerpt"]
            if not source or not quote.strip() or (start := original.find(quote)) < 0:
                continue
            span = {"start": start, "end": start + len(quote), "unit": "unicode_codepoint"}
            source = {**source, "quote": quote, "source_span": span}
            items.append(
                {
                    "item_id": digest(canonical(source)),
                    "source": source,
                    "quote": quote,
                    "quote_range": {
                        "basis": "section_unicode_codepoints" if source.get("section_revision_id")
                        else "document_unicode_codepoints",
                        "start": start, "end": start + len(quote),
                    },
                    "traversal": hit.get("traversal"),
                    **evidence_attribution(hit),
                    "retrieval_origin": hit.get("retrieval_origin", "direct"),
                    "file_url": hit["file_url"],
                }
            )
        pack = {
            "schema_version": "vks.evidence-pack/1",
            "question": question,
            "scope": self.scope,
            "items": items,
            "assessment": None,
            "stop_reasons": retrieval["stop_reasons"],
            "truncated": retrieval.get("truncated", False),
            "scope_limited": "exported_current_file",
            "gaps": [] if items else [{"kind": "missing_evidence", "message": "此成品库中没有可核对的原文。"}],
        }
        fingerprint = digest(canonical(pack))
        identifier = str(uuid5(NAMESPACE_URL, f"vks-offline-evidence:{self.library.ref}:{fingerprint}"))
        pack.update(pack_id=identifier, fingerprint=fingerprint)
        with self.lock:
            self.packs[identifier] = pack
            self.packs.move_to_end(identifier)
            if len(self.packs) > 24:
                self.packs.popitem(last=False)
        return self._pack_page(pack, None)
