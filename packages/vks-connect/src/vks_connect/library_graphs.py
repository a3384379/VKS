"""Bounded reads of the graph projection embedded in a saved library."""

from collections import Counter, OrderedDict, defaultdict, deque
from concurrent.futures import Future, wait
from hashlib import sha256
from threading import Lock
from urllib.parse import urlencode

from .library import SHA256, LibraryError, identity, items, normalized, string
from .library_graph_contracts import PARTS, TRACE_LIMITS
from .library_workbench import canonical
from .reference_definitions import chapter_definitions, definition_context

GRAPH_ERROR = "VKS_LIBRARY_GRAPH_UNAVAILABLE"
INTEGRITY = "VKS_LIBRARY_GRAPH_INTEGRITY"
EVIDENCE_REFERENCE_CHARS = 4000
DEFINITION_DOCUMENT_CACHE_SIZE = 8
DEFINITION_INDEX_ENTRY_LIMIT = 1024
DEFINITION_INDEX_CHAR_LIMIT = 128 * 1024
EVIDENCE_CONTEXT_CACHE_SIZE = 128


def digest_text(value):
    return sha256(value.encode("utf-8")).hexdigest()


def required_digest(row, key):
    value = string(row, key, 64)
    if not SHA256.fullmatch(value):
        raise ValueError(key)
    return value


def keyed(rows):
    index = {identity(row, "key"): row for row in rows}
    if len(index) != len(rows):
        raise ValueError("duplicate key")
    return index


def cursor_for(scope, offset):
    return f"{offset}.{digest_text(canonical([1, scope, offset]))}"


def cursor_offset(scope, cursor, length):
    if cursor is None:
        return 0
    offset, _, _ = cursor.partition(".")
    if offset.isascii() and offset.isdecimal() and len(offset) <= 10:
        value = int(offset)
        if value < length and cursor_for(scope, value) == cursor:
            return value
    raise LibraryError("续读位置已失效，请重新读取。", "VKS_CURSOR_STALE")


def size(data):
    return len(canonical({"data": data}).encode("utf-8"))


def budget_error():
    return LibraryError("该项超过单次读取预算。", "VKS_LIBRARY_RESPONSE_BUDGET")


def page(data, rows, *, offset, limit, budget, cursor_scope=None, render=None):
    selected = []
    reasons = []
    for row in rows[offset:offset + limit]:
        if render is not None:
            row = render(row)
        if size(row) > budget - 2048:
            row = {key: row[key] for key in ("key", "graph_ref", "section_id") if key in row}
            row["item_budget_exceeded"] = True
            if "item_budget_exceeded" not in reasons:
                reasons.append("item_budget_exceeded")
        if size({**data, "items": [*selected, row]}) > budget - 512:
            reasons.append("response_budget")
            break
        selected.append(row)
    end = offset + len(selected)
    if not selected and end < len(rows):
        raise budget_error()
    next_page = end if end < len(rows) else None
    return {
        **data, "items": selected, "offset": offset, "total_items": len(rows),
        **({"next_offset": next_page} if cursor_scope is None else {
            "next_cursor": cursor_for(cursor_scope, end) if next_page is not None else None,
        }),
        "truncated": next_page is not None or bool(reasons), "stop_reasons": reasons,
    }


def text_page(data, body, offset, max_chars, *, cursor_scope=None):
    end = min(offset + max_chars, len(body))
    result = {
        **data, "offset": offset, "total_chars": len(body), "content": body[offset:end],
        "truncated": end < len(body), "stop_reasons": [],
    }
    if size(result) > 40 * 1024 - 256:
        # Find the largest original prefix that fits even for escaped characters.
        left, right = offset, end
        while left < right:
            middle = (left + right + 1) // 2
            if size({**result, "content": body[offset:middle]}) <= 40 * 1024 - 256:
                left = middle
            else:
                right = middle - 1
        end = left
        if end == offset:
            raise budget_error()
        result.update(content=body[offset:end], truncated=True, stop_reasons=["response_budget"])
    if cursor_scope is None:
        return {**result, "next_offset": end if end < len(body) else None}
    return {**result, "next_cursor": cursor_for(cursor_scope, end) if end < len(body) else None}


class LibraryGraphs:
    def __init__(self, library, payload):
        self.library = library
        self.graphs, self.by_key, self.archived = {}, defaultdict(list), {}
        self.archive_conflicts = set()
        self._document_definitions = OrderedDict()
        self._evidence_contexts = OrderedDict()
        self._definition_lock = Lock()
        self._pending_definitions = {}
        self.invalid = 0
        self.version = payload.get("business_graphs_version")
        self.legacy = "business_graphs_version" not in payload
        self.supported = self.legacy or (type(self.version) is int and self.version == 1)
        if not self.supported:
            return
        records = payload.get("business_graphs", [])
        if not isinstance(records, list) or len(records) > 1000:
            self.invalid += 1
            return
        candidates = {}
        identities = Counter()
        for ordinal, graph in enumerate(records):
            try:
                key = identity(graph, "graph_key")
                source = identity(graph, "source_release_id") if "source_release_id" in graph else None
                string(graph, "title", 2000)
                string(graph, "release_no", 160)
                string(graph["menu"], "label", 2000)
                scenes = keyed(items(graph, "scenarios", 12))
                if not scenes or identity(graph, "default_scenario_key") not in scenes:
                    raise ValueError("default scenario")
                for scene in scenes.values():
                    self.validate_scene(scene)
                ref = "g_" + digest_text(canonical([library.ref, ordinal, graph]))
                candidates[ref] = (ordinal, graph, scenes, source)
                if source:
                    identities[key, source] += 1
            except (ValueError, KeyError, TypeError, RecursionError):
                self.invalid += 1
        for ref, record in candidates.items():
            _, graph, _, source = record
            key = graph["graph_key"]
            if source and identities[key, source] > 1:
                self.invalid += 1
                continue
            self.graphs[ref] = record
            self.by_key[key].append(ref)
        self.load_archive(payload.get("graph_evidence_sections", []))

    @staticmethod
    def validate_scene(scene):
        string(scene, "label", 2000)
        string(scene, "applicability", 2000)
        steps = keyed(items(scene, "steps", 40))
        for step in steps.values():
            string(step, "label", 2000)
        for key in ("main_path", "terminal_steps"):
            if any(step not in steps for step in items(scene, key, 40)):
                raise ValueError(key)
        if identity(scene, "start_step") not in steps:
            raise ValueError("start step")
        keyed(items(scene, "modules", 40))
        for part, limit in PARTS.items():
            if part == "impacts" and part not in scene:
                continue
            for row in keyed(items(scene, part, limit)).values():
                if part == "transitions" and (
                    row["from_step"] not in steps or row["to_step"] not in steps
                    or row["kind"] not in {"next", "conditional", "async", "check", "retry"}
                ):
                    raise ValueError("transition")
                if part == "evidence":
                    identity(row, "document_revision_id")
                    identity(row, "section_revision_id")

    def load_archive(self, rows):
        if not isinstance(rows, list) or len(rows) > 60000:
            self.invalid += 1
            return
        for row in rows:
            try:
                pair = identity(row, "document_revision_id"), identity(row, "section_revision_id")
                body = string(row, "content", 2_000_000)
                if "body_sha256" in row and required_digest(row, "body_sha256") != digest_text(body):
                    raise ValueError("archive digest")
                if pair in self.archived and self.archived[pair]["content"] != body:
                    raise ValueError("conflicting archive records")
                self.archived.setdefault(pair, row)
            except (ValueError, TypeError, KeyError):
                self.invalid += 1
                if isinstance(row, dict):
                    did, sid = row.get("document_revision_id"), row.get("section_revision_id")
                    if isinstance(did, str) and isinstance(sid, str):
                        self.archive_conflicts.add((did, sid))

    def capabilities(self):
        graphs = [record[1] for record in self.graphs.values()]
        origins = sum(record[3] is not None for record in self.graphs.values())
        sources = [row for graph in graphs for scene in graph["scenarios"] for row in scene["evidence"]]
        available = sum(
            (row["document_revision_id"], row["section_revision_id"]) not in self.archive_conflicts
            and (self.current_section((row["document_revision_id"], row["section_revision_id"])) is not None
                 or (row["document_revision_id"], row["section_revision_id"]) in self.archived)
            for row in sources
        )
        full_documents = sum(not doc.partial and doc.markdown is not None for doc in self.library.documents.values())
        return {
            "business_graphs": "partial" if self.invalid else "ready" if graphs else "not_available",
            "graph_provenance": ("ready" if origins and origins == len(graphs) and all("origin" in row for row in sources)
                                 else "partial" if origins else "not_available"),
            "graph_evidence": "ready" if sources and available == len(sources) else "partial" if sources else "not_available",
            "document_read": ("ready" if full_documents and full_documents == len(self.library.documents)
                              else "partial" if self.library.documents else "not_available"),
            "business_graphs_version": 1,
            "graph_export_version": self.version if type(self.version) is int else None,
            "graph_export_supported": self.supported,
            "invalid_graph_records": self.invalid,
            "graph_trace_limits": TRACE_LIMITS,
            "graph_structure_scope": "library_only",
        }

    def base(self, operation, scope_applied="library_only", **data):
        return {"scope": self.library.scope(), "operation": operation, "scope_applied": scope_applied, **data}

    def graph_summary(self, ref, record):
        _, graph, scenes, source = record
        return {
            "graph_ref": ref, "graph_key": graph["graph_key"], "title": graph["title"],
            "menu_label": graph["menu"]["label"], "scenario_count": len(scenes),
            "default_scenario_key": graph["default_scenario_key"], "origin_exact": source is not None,
            "source_scope": {"project_id": self.library.project_id, "source_release_id": source,
                             "release_no": graph["release_no"]},
        }

    def list_graphs(self, query="", limit=20, cursor=None):
        needle = normalized(query).strip()
        rows = [
            self.graph_summary(ref, record) for ref, record in self.graphs.items()
            if not needle or any(needle in normalized(value) for value in (
                record[1]["title"], record[1]["menu"]["label"], *(scene["label"] for scene in record[2].values()),
            ))
        ]
        scope = [self.library.ref, "graphs", needle]
        return page(self.base("list", index_state=self.capabilities()["business_graphs"]), rows,
                    offset=cursor_offset(scope, cursor, len(rows)), limit=limit, budget=16 * 1024, cursor_scope=scope)

    def graph(self, ref):
        if ref not in self.graphs:
            raise LibraryError("当前成品库没有该图谱，请重新读取目录。", GRAPH_ERROR)
        return self.graphs[ref]

    @staticmethod
    def scene(record, key):
        if key not in record[2]:
            raise LibraryError("当前图谱没有该场景。", GRAPH_ERROR)
        return record[2][key]

    @staticmethod
    def scene_summary(scene):
        return {"key": scene["key"], "label": scene["label"],
                "counts": {part: len(scene.get(part, [])) for part in PARTS}}

    def read_graph(self, graph_ref, operation, scenario_key=None, part="summary", limit=20, cursor=None, **options):
        record = self.graph(graph_ref)
        summary = self.graph_summary(graph_ref, record)
        data = self.base(operation, **summary)
        if operation == "overview":
            result = {**data, "menu": record[1]["menu"],
                      "scenarios": [self.scene_summary(scene) for scene in record[2].values()],
                      "truncated": False, "stop_reasons": []}
            if size(result) > 32 * 1024:
                raise budget_error()
            return result
        scene = self.scene(record, scenario_key)
        data["scenario_key"] = scenario_key
        if operation == "evidence":
            # Origin is required independently for each evidence record.
            del data["origin_exact"]
            return self.read_evidence(record, scene, data, cursor=cursor, **options)
        data["part"] = part
        if part == "summary":
            result = {
                **data, "scene": {**self.scene_summary(scene),
                                  **{key: scene[key] for key in (
                                      "applicability", "main_path", "start_step", "terminal_steps",
                                  )},
                                  "modules": [{key: row[key] for key in ("key", "label", "kind") if key in row}
                                              for row in scene["modules"]]},
                "truncated": False, "stop_reasons": [],
            }
            if size(result) > 64 * 1024:
                raise budget_error()
            return result
        rows = scene.get(part, [])
        scope = [self.library.ref, graph_ref, scenario_key, "scene", part]
        return page(data, rows, offset=cursor_offset(scope, cursor, len(rows)), limit=limit,
                    budget=64 * 1024, cursor_scope=scope)

    def current_section(self, pair):
        section = self.library.sections.get(pair[1])
        return section if section and section.document_id == pair[0] else None

    def view_scope(self, view_id, view_row_version, dependency_scope):
        documents, sections = self.library.workbench.selection(view_id=view_id, view_row_version=view_row_version)
        return (documents, sections) if dependency_scope == "within_view" else (None, None)

    def _cached_definition(self, cache, key, build, limit, checkpoint, *, retain=None):
        # Coalesce only identical work. Even oversized indexes can be shared
        # by current readers without entering the retained LRU.
        pending_key = id(cache), key
        with self._definition_lock:
            if key in cache:
                cache.move_to_end(key)
                return cache[key]
            pending = self._pending_definitions.get(pending_key)
            leader = pending is None
            if leader:
                pending = self._pending_definitions[pending_key] = Future()
        if not leader:
            while not pending.done():
                checkpoint()
                wait([pending], timeout=0.05)
            return pending.result()
        try:
            result = build()
            if retain is None or retain(result):
                with self._definition_lock:
                    cache[key] = result
                    if len(cache) > limit:
                        cache.popitem(last=False)
            pending.set_result(result)
            return result
        except BaseException as error:
            pending.set_exception(error)
            raise
        finally:
            with self._definition_lock:
                del self._pending_definitions[pending_key]

    def _current_definition_context(self, pair, scope_key, allowed_sections, checkpoint):
        document_id, section_id = pair

        def build_index():
            return chapter_definitions(
                (sid, self.library.sections[sid].content)
                for sid in self.library.documents[document_id].section_ids
            )

        def retain_index(definitions):
            return len(definitions) <= DEFINITION_INDEX_ENTRY_LIMIT and sum(
                len(label) + len(text) for (_, label), (_, text) in definitions.items()
            ) <= DEFINITION_INDEX_CHAR_LIMIT

        def build_context():
            definitions = self._cached_definition(
                self._document_definitions, document_id, build_index, DEFINITION_DOCUMENT_CACHE_SIZE,
                checkpoint, retain=retain_index,
            )
            if allowed_sections is not None:
                definitions = {key: item for key, item in definitions.items() if item[0] in allowed_sections}
            source, _, incomplete = definition_context(
                section_id, self.library.sections[section_id].content, definitions, max_chars=EVIDENCE_REFERENCE_CHARS,
            )
            return source, incomplete

        # An exact saved-view revision has fixed membership within this library.
        return self._cached_definition(
            self._evidence_contexts, (pair, scope_key), build_context, EVIDENCE_CONTEXT_CACHE_SIZE,
            checkpoint,
        )

    def read_evidence(self, record, scene, data, evidence_key, cursor=None, max_chars=4000,
                      view_id=None, view_row_version=None, dependency_scope="within_release", checkpoint=lambda: None):
        allowed_docs, allowed_sections = self.view_scope(view_id, view_row_version, dependency_scope)
        evidence = next((row for row in scene["evidence"] if row["key"] == evidence_key), None)
        if evidence is None:
            raise LibraryError("当前图谱场景没有该证据。", "VKS_LIBRARY_EVIDENCE_UNAVAILABLE")
        pair = evidence["document_revision_id"], evidence["section_revision_id"]
        origin = evidence.get("origin") if not self.legacy else None
        relation = "unknown"
        current = self.current_section(pair)
        archived = self.archived.get(pair)
        if origin is not None:
            try:
                original = identity(origin, "document_revision_id"), identity(origin, "section_revision_id")
                source = identity(origin, "source_release_id")
                required_digest(origin, "revision_fingerprint")
                required_digest(origin, "body_sha256")
                mapping = origin["relation_to_readable"]
                if source != record[3] or mapping not in {"same_revision", "verified_equivalent"}:
                    raise ValueError("origin")
                if mapping == "same_revision" and original != pair:
                    raise ValueError("revision pair")
                if mapping == "verified_equivalent" and (original == pair or original[1] != pair[1] or not current):
                    raise ValueError("equivalent pair")
            except (ValueError, KeyError, TypeError):
                raise LibraryError("证据来源信息不一致。", INTEGRITY) from None
            relation = ("verified_equivalent" if mapping == "verified_equivalent" else
                        "current" if current and source == self.library.snapshot_id else "historical")
        if dependency_scope == "within_view":
            if relation != "current":
                raise LibraryError("严格视图仅支持准确的当前修订证据。", "VKS_LIBRARY_SCOPE_UNSUPPORTED")
            if pair[0] not in allowed_docs or pair[1] not in allowed_sections:
                raise LibraryError("证据不在固定视图内。", "VKS_LIBRARY_OUTSIDE_SCOPE")
        if pair in self.archive_conflicts or (current and archived and current.content != archived["content"]):
            raise LibraryError("同一修订定位的正文不一致。", INTEGRITY)
        if not current and not archived:
            raise LibraryError("当前成品库未打包证据正文。", "VKS_LIBRARY_EVIDENCE_UNAVAILABLE")
        body = current.content if current else archived["content"]
        body_hash = digest_text(body)
        if origin is not None and origin["body_sha256"] != body_hash:
            raise LibraryError("证据正文摘要与来源不一致。", INTEGRITY)
        scope = [self.library.ref, data["graph_ref"], scene["key"], "evidence", evidence_key,
                 view_id, view_row_version, dependency_scope]
        offset = cursor_offset(scope, cursor, len(body))
        url = self.library.url(pair[1]) if current else None
        if not current and origin and self.version == 1:
            url = self.evidence_url(record, scene, evidence)
        reference_source = archived.get("reference_source") if archived and not current else None
        definition_fields = {}
        if isinstance(reference_source, str):
            definition_fields = {
                "reference_source": reference_source[:EVIDENCE_REFERENCE_CHARS],
                "reference_source_truncated": len(reference_source) > EVIDENCE_REFERENCE_CHARS,
            }
        if relation == "current" and "[" in body:
            reference_source, incomplete = self._current_definition_context(
                pair, (dependency_scope, view_id, view_row_version), allowed_sections, checkpoint,
            )
            if reference_source:
                definition_fields["reference_source"] = reference_source
            if reference_source or incomplete:
                definition_fields["reference_source_truncated"] = incomplete
        images = current.images if current else archived.get("images")
        return text_page({
            **data, "scope_applied": "within_view" if dependency_scope == "within_view" else "library_only",
            "evidence_key": evidence_key, "origin": origin, "origin_exact": origin is not None,
            "source_relation": relation, "body_sha256": body_hash,
            "readable_locator": {"storage": "documents" if current else "graph_evidence_sections",
                                 "document_revision_id": pair[0], "section_revision_id": pair[1]},
            "file_url": url, "link_precision": ("section" if current else "graph_evidence") if url else "unavailable",
            "has_images": bool(images),
            **definition_fields,
        }, body, offset, max_chars, cursor_scope=scope)

    def evidence_url(self, record, scene, evidence):
        return self.library.url() + "#" + urlencode({
            "graphEvidence": record[0], "scene": scene["key"], "evidence": evidence["key"],
            "docRevision": evidence["document_revision_id"], "sectionRevision": evidence["section_revision_id"],
            "sourceRelease": evidence["origin"]["source_release_id"], "bodySha256": evidence["origin"]["body_sha256"],
        })

    def trace(self, graph_ref, scenario_key, start_step_key, direction="outgoing",
              max_depth=2, max_nodes=20, max_edges=40, include_impacts=False):
        record = self.graph(graph_ref)
        scene = self.scene(record, scenario_key)
        steps = keyed(scene["steps"])
        if start_step_key not in steps:
            raise LibraryError("当前场景没有该起始步骤。", GRAPH_ERROR)
        adjacency = defaultdict(list)
        for edge in scene["transitions"]:
            if direction in {"outgoing", "both"}:
                adjacency[edge["from_step"]].append((edge, edge["to_step"], "outgoing"))
            if direction in {"incoming", "both"}:
                adjacency[edge["to_step"]].append((edge, edge["from_step"], "incoming"))
        data = self.base(
            "trace", **self.graph_summary(graph_ref, record), scenario_key=scenario_key,
            start_step_key=start_step_key, direction=direction, nodes=[], edges=[], impacts=[],
        )
        seen = {start_step_key}
        visited_edges, reasons = set(), set()
        data["nodes"].append({**steps[start_step_key], "depth": 0})
        if size(data) > 64 * 1024 - 256:
            raise budget_error()
        queue = deque([(start_step_key, 0)])
        while queue:
            key, depth = queue.popleft()
            for edge, target, traversal in adjacency[key]:
                if edge["key"] in visited_edges:
                    continue
                if depth >= max_depth:
                    reasons.add("depth_limit")
                    continue
                if len(data["edges"]) >= max_edges:
                    reasons.add("edge_limit")
                    continue
                new_node = target not in seen
                if new_node and len(seen) >= max_nodes:
                    reasons.add("node_limit")
                    continue
                data["edges"].append({**edge, "traversal": traversal})
                if new_node:
                    data["nodes"].append({**steps[target], "depth": depth + 1})
                if size(data) > 64 * 1024 - 256:
                    data["edges"].pop()
                    if new_node:
                        data["nodes"].pop()
                    reasons.add("response_budget")
                    continue
                visited_edges.add(edge["key"])
                if new_node:
                    seen.add(target)
                    queue.append((target, depth + 1))
        if include_impacts:
            for impact in scene.get("impacts", []):
                if impact.get("source_step_key") not in seen:
                    continue
                targets = [ref for ref in self.by_key.get(impact.get("target_graph_key"), ())
                           if impact.get("target_scenario_key") in self.graphs[ref][2]]
                status = "resolved" if len(targets) == 1 else "ambiguous" if targets else "target_unavailable"
                data["impacts"].append({**impact, "target_status": status,
                                        "target_graph_ref": targets[0] if len(targets) == 1 else None})
                if size(data) > 64 * 1024 - 256:
                    data["impacts"].pop()
                    reasons.add("response_budget")
                    break
        return {**data, "truncated": bool(reasons), "stop_reasons": sorted(reasons)}

    def read_document(self, document_revision_id, operation, offset=0, limit=20, max_chars=4000,
                      view_id=None, view_row_version=None, dependency_scope="within_release"):
        allowed_docs, allowed_sections = self.view_scope(view_id, view_row_version, dependency_scope)
        did = document_revision_id
        doc = self.library.documents.get(did)
        if doc is None:
            raise LibraryError("此成品库未包含该文档。", "VKS_TARGET_UNAVAILABLE")
        strict = dependency_scope == "within_view"
        if strict and did not in allowed_docs:
            raise LibraryError("该文档不在固定视图内。", "VKS_LIBRARY_OUTSIDE_SCOPE")
        sections = [sid for sid in doc.section_ids if sid in allowed_sections] if strict else doc.section_ids
        full = not doc.partial and doc.markdown is not None
        if strict:
            view = self.library.workbench.views[view_id, view_row_version]
            full = full and view["definition"]["object_kind"] == "document" and len(sections) == len(doc.section_ids)
        data = self.base(operation, "within_view" if strict else "library_only",
                         document_revision_id=did, title=doc.title,
                         partial=doc.partial or (strict and not full), has_full_markdown=full,
                         file_url=None if strict and not full else self.library.url(document_revision_id=did))
        if operation == "toc":
            if offset > len(sections):
                raise LibraryError("目录续读位置超出范围。", "VKS_INVALID_INPUT")

            def toc_row(sid):
                section = self.library.sections[sid]
                return {"section_id": sid, "title": section.title, "start_line": section.start_line,
                        "file_url": self.library.url(sid)}

            return page(data, sections, offset=offset, limit=limit, budget=16 * 1024, render=toc_row)
        if not full:
            if strict and not doc.partial and doc.markdown is not None:
                raise LibraryError("固定视图没有选择整篇文档，请按目录读取章节。", "VKS_LIBRARY_OUTSIDE_SCOPE")
            raise LibraryError("全文未导出，请通过目录和章节工具读取。", "VKS_LIBRARY_DOCUMENT_PARTIAL")
        if offset > len(doc.markdown):
            raise LibraryError("正文续读位置超出范围。", "VKS_INVALID_INPUT")
        return text_page(data, doc.markdown, offset, max_chars)
