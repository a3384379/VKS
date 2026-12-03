"""Read immutable knowledge workbench extensions in one selected HTML file."""

import json
from collections import OrderedDict, defaultdict
from hashlib import sha256
from itertools import zip_longest
from threading import RLock
from uuid import NAMESPACE_URL, uuid5

from .knowledge_filters import matches
from .library import IDENTITY, SHA256, LibraryError
from .library_references import CONTENT_STATES, RESOLUTIONS
from .local_embeddings import LocalModelError, local_query
from .reference_traversal import Edge, direct_reference_path, evidence_attribution, traverse

try:
    from .document_references import RANGE_BASIS, SourceLines
except ModuleNotFoundError as error:
    if error.name != f"{__package__}.document_references":
        raise
    from packages.analyzers.document_references import RANGE_BASIS, SourceLines

PAGE_BYTES = 56 * 1024
EXCERPT_CHARS = 480
SEARCH_CHARS = 6000
REFERENCE_DIRECTIONS = ("outgoing", "incoming", "both")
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


def local_search(library, question, limit=8, *, eligible=None, retrieval_mode="auto"):
    vector = None
    index = library.local_vectors if retrieval_mode == "auto" else None
    if index:
        try:
            vector = local_query(question)
        except LocalModelError:
            pass
    return library.search(question, limit, vector, index=index, eligible=eligible)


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
        self.partial_embed_traversal = False
        self.embed_overrides = {}
        self.embed_outgoing = defaultdict(list)
        self.embed_incoming = defaultdict(list)
        self.reference_incoming = {}
        self._index_embeds()
        self.whole_document_incoming = defaultdict(list)
        for (kind, did), rows in library.references.incoming.items():
            if kind == "document":
                for row in self.reference_incoming.get((kind, did), rows):
                    if row["target"]["section_revision_id"] is None:
                        self.whole_document_incoming[did].append((row, None))
        for (did, sid), rows in self.embed_incoming.items():
            if sid is None:
                for row, embed in rows:
                    if (embed or row)["target"].get("section_revision_id") is None:
                        self.whole_document_incoming[did].append((row, embed))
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
            if (
                depth > 4 or not IDENTITY.fullmatch(item["reference_id"])
                or item["resolution_status"] not in RESOLUTIONS or item["content_status"] not in CONTENT_STATES
            ):
                raise ValueError("embed declaration")
            source = item["source"]
            if source["source_scope"]["project_id"] != self.library.project_id:
                raise ValueError("embed source")
            for ref in (source, item.get("target")):
                if ref is None:
                    continue
                scope = ref["source_scope"]
                if (
                    not IDENTITY.fullmatch(ref["document_revision_id"])
                    or (ref.get("section_revision_id") is not None and not IDENTITY.fullmatch(ref["section_revision_id"]))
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
            if item.get("markdown") is not None and (
                not target or digest(item["markdown"]) != target["content_sha256"]
                or not isinstance(item["target_document_title"], str)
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
            "reference_directions": list(REFERENCE_DIRECTIONS) if self.library.references.generation or self.embeds else [],
            "evidence_collection": "ready" if self.library.documents else "not_available",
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

    def exact_embed(self, document_revision_id, reference_id):
        items = (self.embeds or {}).get(document_revision_id, {}).get("items", ())
        return next((item for item in items if item["reference_id"] == reference_id), None)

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

    def _index_embeds(self):
        refs = self.library.references

        def index(row, embed):
            value = embed or row
            source, target = value["source"], value.get("target")
            did, sid = source["document_revision_id"], source.get("section_revision_id")
            if (sid is not None and
                    (sid not in self.library.sections or self.library.sections[sid].document_id != did)):
                return
            self.embed_outgoing[did, None].append((row, embed))
            if sid:
                self.embed_outgoing[did, sid].append((row, embed))
            if value["resolution_status"] != "resolved" or not target:
                return
            if embed and (target["scope_relation"] != "root" or target["source_scope"] != self.scope):
                return
            did, sid = target["document_revision_id"], target.get("section_revision_id")
            self.embed_incoming[did, None].append((row, embed))
            if sid:
                self.embed_incoming[did, sid].append((row, embed))

        overridden_targets = set()
        for did, projection in (self.embeds or {}).items():
            items = {item["reference_id"]: item for item in projection["items"]}
            overrides = projection.get("unrendered_targets", {})
            legacy_partial = projection.get("truncated") and "unrendered_targets" not in projection
            if legacy_partial:
                self.partial_embed_traversal = True
            for row in refs.outgoing.get(("document", did), ()):
                rid = row["id"]
                item = items.pop(rid, None)
                if row["role"] != "content" or row["excluded"]:
                    continue
                if item is not None:
                    self.embed_overrides[rid] = (None, item)
                    index(None, item)
                # The omitted override could belong to an ordinary Markdown link.
                elif rid in overrides or legacy_partial:
                    target = overrides.get(rid)
                    override = dict(
                        row, presentation="embed", target=target, content_status=target["content_status"],
                        resolution_status="resolved",
                    ) if target else None
                    self.embed_overrides[rid] = (override, None)
                    if override:
                        index(override, None)
                else:
                    continue
                target = row["target"]
                if target["document_revision_id"]:
                    overridden_targets.add(("document", target["document_revision_id"]))
                if target["section_revision_id"]:
                    overridden_targets.add(("section", target["section_revision_id"]))
            for item in items.values():
                index(None, item)
        self.reference_incoming = {
            key: tuple(row for row in refs.incoming.get(key, ()) if row["id"] not in self.embed_overrides)
            for key in overridden_targets
        }

    def _adjacent(self, node, direction):
        did, sid = node
        key = ("section", sid) if sid else ("document", did)
        refs = self.library.references
        if direction == "outgoing":
            for row in refs.outgoing.get(key, ()):
                yield direction, *self.embed_overrides.get(row["id"], (row, None))
            for row, item in self.embed_outgoing.get(node, ()):
                if item is not None and item["reference_id"] not in self.embed_overrides:
                    yield direction, row, item
            return

        indexed = self.reference_incoming.get(key, refs.incoming.get(key, ()))

        def exact():
            yield from ((row, None) for row in indexed)
            yield from self.embed_incoming.get(node, ())

        whole_document = self.whole_document_incoming.get(did, ()) if sid else ()
        for pair in zip_longest(exact(), whole_document):
            for occurrence in pair:
                if occurrence is not None:
                    yield direction, *occurrence

    def _occurrence_span(self, did, sid, loc):
        document = self.library.documents[did].markdown or ""
        section = self.library.sections[sid] if sid else None
        original = section.content if section else document
        if isinstance(loc, dict) and loc.get("basis") == RANGE_BASIS:
            begin, end = loc.get("start_offset"), loc.get("end_offset")
            if type(begin) is int and type(end) is int and 0 <= begin < end <= len(document):
                if section is None:
                    return original, begin, end
                elif section.start_line is None:
                    section_start = document.rfind(original, 0, begin + len(original))
                    if not 0 <= section_start <= begin < end <= section_start + len(original):
                        return None
                    return original, begin - section_start, end - section_start
                else:
                    lines = SourceLines(document).offsets
                    if section.start_line > len(lines) or (section_start := lines[section.start_line - 1]) > begin:
                        return None
                    prefix = document[section_start:begin].replace("\r\n", "\n").replace("\r", "\n")
                    occurrence = document[begin:end].replace("\r\n", "\n").replace("\r", "\n")
                    if not original.startswith(prefix + occurrence):
                        return None
                    return original, len(prefix), len(prefix) + len(occurrence)
        return None

    def expand(
        self, direct, limit, max_related, depth, *, reference_direction="outgoing",
        allowed=None, within_view=False, eligible=None, checkpoint=lambda: None,
    ):
        refs = self.library.references
        slots = min(max_related, limit // 2)
        if reference_direction != "outgoing":
            # Broad backlinks should supplement the ranked hits without taking half the page.
            protected_hits = min(len(direct), limit - max(1, limit // 4))
            slots = min(slots, limit - protected_hits)
        all_direct = {
            (self.library.sections[row["section_id"]].document_id, row["section_id"]): dict(row) for row in direct
        }
        seeds = list(all_direct)[:limit - slots]
        stop = []
        summary = {
            "reference_index_state": refs.state,
            "requested_depth": depth,
            "requested_direction": reference_direction,
            "reached_depth": 0,
            "reference_result_count": 0,
            "scope_limited": "exported_current_file",
            "stop_reasons": stop,
            "truncated": False,
        }
        if not depth or not seeds or not max_related:
            return direct, summary
        if not refs.generation and not self.embeds:
            stop.append("index_unavailable")
            return direct, summary
        if refs.state == "partial" or self.partial_embed_traversal:
            stop.append("index_partial")
        pinned = {}

        def adjacent(node):
            if reference_direction == "both":
                outgoing, incoming = self._adjacent(node, "outgoing"), self._adjacent(node, "incoming")
                for pair in zip_longest(incoming, outgoing):
                    yield from (entry for entry in pair if entry is not None)
            else:
                yield from self._adjacent(node, reference_direction)

        def project(rows):
            for direction, row, embed in rows:
                if row is None and embed is None:
                    if "index_unavailable" not in stop:
                        stop.append("index_unavailable")
                    yield None
                    continue
                value = row or embed
                if (value["resolution_status"] != "resolved" or not value.get("target")
                        or row and (row["role"] != "content" or row["excluded"])):
                    yield None
                    continue
                source, target = value["source"], value["target"]
                original_source = source["document_revision_id"], source.get("section_revision_id")
                original_target = target["document_revision_id"], target.get("section_revision_id")
                historical = bool(embed and target["scope_relation"] == "pinned_dependency")
                if embed and (historical and not embed.get("markdown") or not historical and (
                        target["scope_relation"] != "root" or target["source_scope"] != self.scope)):
                    if "index_unavailable" not in stop:
                        stop.append("index_unavailable")
                    yield None
                    continue
                destination = original_source if direction == "incoming" else original_target
                did, sid = destination
                if eligible is not None and (historical or sid not in eligible):
                    yield None
                    continue
                if within_view and allowed is not None and (historical or (sid or did) not in allowed):
                    yield None
                    continue
                ref_id = value.get("reference_id") or value["id"]
                step = {
                    "edge_kind": "embed" if embed or row.get("presentation") == "embed" else "explicit_reference",
                    "direction": direction,
                    "reference_id": ref_id,
                    "source_document_revision_id": original_source[0],
                    "source_section_revision_id": original_source[1],
                    "target_document_revision_id": original_target[0],
                    "target_section_revision_id": original_target[1],
                    "content_status": value["content_status"],
                }
                if historical:
                    step["source_scope"] = target["source_scope"]
                    destination = ("@" + target["source_scope"]["scope_fingerprint"] + ":" + did, sid)
                    pinned[destination] = embed
                yield Edge(destination, step, leaf=historical, source_range=value.get("source_range"))

        graph = traverse(seeds, all_direct, depth, slots, adjacent, project, checkpoint=checkpoint)
        output = []
        remaining = list(all_direct)[len(seeds):]
        for key in [*seeds, *graph.added, *remaining][:limit]:
            paths = graph.paths.get(key)
            occurrence = None
            if key in all_direct:
                item = all_direct[key]
                for index, path in enumerate(paths or ()):
                    edge = path.edges[-1]
                    if edge.step["direction"] != "incoming":
                        continue
                    occurrence = self._occurrence_span(*key, edge.source_range)
                    if occurrence is None:
                        continue
                    if index:
                        paths = [path, *paths[:index], *paths[index + 1:]]
                    break
            else:
                step = paths[0].edges[-1].step
                did, sid = key
                if embed := pinned.get(key):
                    host = step["source_document_revision_id"]
                    did = step["target_document_revision_id"]
                    item = {
                        "section_id": sid,
                        "title": embed.get("target_section_title") or embed["target_document_title"],
                        "document_title": embed["target_document_title"],
                        "excerpt": embed["markdown"][:480],
                        "file_url": self.library.url(document_revision_id=host, reference_id=step["reference_id"]),
                        "target_scope": step["source_scope"],
                        "binding_count": 0,
                    }
                else:
                    location = paths[0].edges[-1].source_range if step["direction"] == "incoming" else None
                    occurrence = self._occurrence_span(did, sid, location)
                    if sid:
                        original = self.library.sections[sid].content
                        item = self.library.reference(sid)
                    else:
                        document = self.library.documents[did]
                        original = document.markdown or ""
                        item = {
                            "title": document.title,
                            "document_title": document.title,
                            "section_id": None,
                            "file_url": self.library.url(document_revision_id=did),
                        }
                    item.update(excerpt=original[:EXCERPT_CHARS], quote_start=0,
                                binding_count=len(self.library.section_bindings.get(sid, ())))
                item.update(
                    target_kind="section" if sid else "document",
                    document_revision_id=did,
                    retrieval_origin="reference",
                    reference_direction=step["direction"],
                    match="reference",
                    resolution_status="resolved",
                    content_status=step["content_status"],
                )
                if len(paths[0].edges) == 1 and step["direction"] == "outgoing":
                    item["reference_path"] = direct_reference_path(paths[0].root[1], step["reference_id"], did, sid)
                if allowed is not None and (step.get("source_scope") or (sid or did) not in allowed):
                    item["outside_view"] = True
            if paths:
                item["traversal"] = paths[0].dto()
                if len(paths) > 1:
                    item["traversal_paths"] = [path.dto() for path in paths[1:]]
            output.append((item, occurrence))

        summary["reached_depth"] = graph.reached_depth
        stop.extend(graph.stop_reasons)
        remaining_chars = SEARCH_CHARS
        reserved = 0
        minimums = []
        for _, occurrence in output:
            needed = occurrence[2] - occurrence[1] if occurrence else 0
            if needed > EXCERPT_CHARS or reserved + needed > SEARCH_CHARS:
                needed = 0
            minimums.append(needed)
            reserved += needed
        bounded = []
        for index, (row, occurrence) in enumerate(output):
            minimum = minimums[index]
            allowance = min(EXCERPT_CHARS, minimum + (remaining_chars - reserved) // (len(output) - index))
            reserved -= minimum
            if minimum:
                original, start, _ = occurrence
                offset = max(0, start - min(176, allowance - minimum))
                row = {**row, "excerpt": original[offset:offset + allowance], "quote_start": offset,
                       "reference_direction": "incoming"}
            elif occurrence:
                if "reference_quote_budget" not in stop:
                    stop.append("reference_quote_budget")
                if row.get("match") == "reference":
                    row = {**row, "excerpt": ""}
            if (len(row["excerpt"]) > allowance or (occurrence and not minimum)) and "response_budget" not in stop:
                stop.append("response_budget")
            row = {**row, "excerpt": row["excerpt"][:allowance]}
            if len(canonical([*bounded, row]).encode()) > PAGE_BYTES:
                if "response_budget" not in stop:
                    stop.append("response_budget")
                break
            remaining_chars -= len(row["excerpt"])
            bounded.append(row)
        summary["truncated"] = any(reason not in {"index_unavailable", "index_partial"} for reason in stop)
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
            embed = self.exact_embed(host, step["reference_id"])
            if embed and embed.get("markdown"):
                return embed["target"], embed["markdown"]
            return None, None
        original = self.library.sections[sid].content if sid else self.library.documents[did].markdown
        if self.properties is None:
            document = self.library.documents.get(did)
            if document is None or original is None or (not sid and document.partial):
                return None, None
            # Older files retain immutable revision IDs, but no logical entity identity.
            return {
                "document_revision_id": did,
                "section_revision_id": sid,
                "content_sha256": digest(original),
                "source_scope": self.scope,
                "scope_relation": "root",
            }, original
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
        return source, original

    @staticmethod
    def _composite(projection, sid):
        if sid:
            return projection.get("section_composite_content_fingerprints", {}).get(sid)
        return projection.get("composite_content_fingerprint")

    def collect_passages(
        self, question, *, limit, reference_depth, reference_direction, retrieval_mode, dependency_scope,
        view_id=None, view_row_version=None, property_filter=None, eligible=None, checkpoint=lambda: None,
    ):
        if (reference_direction not in REFERENCE_DIRECTIONS or retrieval_mode not in ("auto", "keyword")
                or dependency_scope not in ("within_release", "within_view")
                or type(reference_depth) is not int or not 0 <= reference_depth <= 3):
            raise invalid()
        docs, sections = self.selection(
            view_id=view_id, view_row_version=view_row_version, property_filter=property_filter,
        )
        allowed = docs | sections if docs is not None else None
        seeds = sections if eligible is None else eligible if sections is None else eligible & sections
        rows = local_search(self.library, question.strip(), limit, eligible=seeds, retrieval_mode=retrieval_mode)
        rows, retrieval = self.expand(
            rows, limit, 6, reference_depth, reference_direction=reference_direction, allowed=allowed,
            within_view=dependency_scope == "within_view", eligible=eligible, checkpoint=checkpoint,
        )
        passages = []
        for hit in rows:
            checkpoint()
            source, original = self._source(hit)
            if original is None:
                sid = hit["section_id"]
                if eligible is None or sid not in self.library.sections or hit.get("target_scope"):
                    continue
                original = self.library.sections[sid].content
            quote = hit["excerpt"]
            if not quote.strip():
                continue
            start = hit.get("quote_start")
            if start is None:
                start = original.find(quote)
            if start < 0 or original[start:start + len(quote)] != quote:
                continue
            span = {"start": start, "end": start + len(quote), "unit": "unicode_codepoint"}
            item = {
                "quote": quote,
                "traversal": hit.get("traversal"),
                **evidence_attribution(hit),
                "retrieval_origin": hit.get("retrieval_origin", "direct"),
                "file_url": hit["file_url"],
            }
            if hit.get("reference_direction"):
                item["reference_direction"] = hit["reference_direction"]
            if source is not None:
                if "document_id" not in source:
                    item.update(source_identity="frozen_revision", title=hit["title"], document_title=hit["document_title"])
                source = {**source, "quote": quote, "source_span": span}
                item.update(
                    item_id=digest(canonical(source)), source=source,
                    quote_range={
                        "basis": "section_unicode_codepoints" if source.get("section_revision_id") else
                        "document_unicode_codepoints",
                        "start": start, "end": start + len(quote),
                    },
                )
            passages.append((hit, item))
        gaps = []
        if not passages:
            gaps.append({"kind": "missing_evidence", "message": "此成品库中没有可核对的原文。"})
        if {"index_unavailable", "index_partial"} & set(retrieval["stop_reasons"]):
            gaps.append({"kind": "reference_index_incomplete", "message": "当前成品库的引用索引无法覆盖全部引用。"})
        if "reference_quote_budget" in retrieval["stop_reasons"]:
            gaps.append({"kind": "reference_quote_budget", "message": "部分反向引用超出原文片段预算，未截取为引文。"})
        return passages, {**retrieval, "retrieval_mode": retrieval_mode}, gaps

    def evidence(
        self,
        *,
        operation,
        pack_id=None,
        cursor=None,
        question=None,
        reference_depth=2,
        reference_direction="outgoing",
        retrieval_mode="keyword",
        dependency_scope="within_release",
        view_id=None,
        view_row_version=None,
        property_filter=None,
        checkpoint=lambda: None,
    ):
        if not self.library.documents:
            raise unavailable("证据收集所需的准确文档修订")
        if operation == "read":
            with self.lock:
                pack = self.packs.get(pack_id)
            if pack is None:
                raise LibraryError("证据包已过期，请用同一成品库重新收集。", "VKS_TARGET_UNAVAILABLE")
            return self._pack_page(pack, cursor)
        if operation != "collect" or not question or not question.strip():
            raise invalid()
        passages, retrieval, gaps = self.collect_passages(
            question, limit=20, reference_depth=reference_depth, reference_direction=reference_direction,
            retrieval_mode=retrieval_mode, dependency_scope=dependency_scope, view_id=view_id,
            view_row_version=view_row_version, property_filter=property_filter, checkpoint=checkpoint,
        )
        pack = {
            "schema_version": "vks.evidence-pack/1",
            "question": question,
            "scope": self.scope,
            "items": [item for _, item in passages],
            "assessment": None,
            "retrieval": retrieval,
            "stop_reasons": retrieval["stop_reasons"],
            "truncated": retrieval["truncated"],
            "scope_limited": "exported_current_file",
            "gaps": gaps,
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
