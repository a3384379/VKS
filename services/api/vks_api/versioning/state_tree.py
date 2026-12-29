"""Persistent hash-trie collections keyed by stable business identity."""

from __future__ import annotations

import hashlib
import json
from collections import OrderedDict, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import batched

from ..object_store import INLINE_LIMIT, CorruptObject, ObjectLimitExceeded
from .object_links import store_edges

LEGACY_FORMAT = "vks.state.v1"
FORMAT = "vks.state.v2"
BUCKET_LIMIT = INLINE_LIMIT
RELATION_FORMAT = "vks.relation.v1"
EVIDENCE_FORMAT = "vks.evidence.v1"
EVIDENCE_CHUNK_SIZE = 32
INLINE_EVIDENCE_REFS = 16


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _prefix(stable_id, depth, width=1):
    start = width * depth
    return hashlib.sha256(stable_id.encode()).hexdigest()[start : start + width]


def _groups(rows, depth, width):
    children = defaultdict(dict)
    for stable_id, value in rows.items():
        children[_prefix(stable_id, depth, width)][stable_id] = value
    return children


@dataclass(frozen=True)
class NodeRef:
    hash: str
    members: int
    weight: int

    def data(self):
        return [self.hash, self.members, self.weight]


@dataclass(frozen=True)
class Change:
    collection: str
    stable_id: str
    before: str | None
    after: str | None


class StateTree:
    def __init__(self, store, session):
        self.store = store
        self.session = session
        self.new_stored_bytes = 0
        self._cache = OrderedDict()
        self._cached_bytes = 0
        self._pending_inline = None
        self._pending_edges = None
        self._evidence_chunks = OrderedDict()

    @classmethod
    def for_read(cls, store, session):
        """Use one bounded verified object cache inside the current read snapshot."""
        if not session.info.get("vks_read_only"):
            return cls(store, session)
        trees = session.info.setdefault("vks_read_trees", {})
        if store not in trees:
            trees[store] = cls(store, session)
        return trees[store]

    def put_record(self, value, *, dependencies=()):
        dependencies = sorted(set(dependencies))
        return self._put({"format": "vks.record.v1", "value": value, "dependencies": dependencies}, dependencies)

    def put_evidence(self, value, artifact, previous):
        if previous is not None:
            legacy = encode({"format": "vks.record.v1", "value": value, "dependencies": [artifact]})
            if hashlib.sha256(legacy).hexdigest() == previous:
                return previous
        origin = dict(value)
        texts = {name: origin.pop(name).encode("utf-8") for name in ("excerpt", "claim")}
        refs = {name: hashlib.sha256(raw).hexdigest() for name, raw in texts.items()}
        dependencies = sorted({artifact, *refs.values()})
        payload = encode({"format": EVIDENCE_FORMAT, "value": origin, "text": refs, "dependencies": dependencies})
        key = hashlib.sha256(payload).hexdigest()
        if key == previous:
            return key
        for raw in set(texts.values()):
            self._put_bytes(raw, ())
        return self._put_bytes(payload, dependencies)

    def put_relation(self, value, evidence_refs, dependencies, previous):
        ids = value["evidence_ids"]
        evidence = [(item, evidence_refs.get(item)) for item in ids]
        inline_dependencies = sorted(set(dependencies) | {ref for _, ref in evidence if ref is not None})
        inline = encode({"format": "vks.record.v1", "value": value, "dependencies": inline_dependencies})
        inline_key = hashlib.sha256(inline).hexdigest()
        if inline_key == previous:
            return previous
        if len(ids) <= INLINE_EVIDENCE_REFS:
            return self._put_bytes(inline, inline_dependencies)
        parts = [self._relation_evidence(group) for group in batched(evidence, EVIDENCE_CHUNK_SIZE)]
        relation = dict(value)
        del relation["evidence_ids"]
        closure = sorted(set(dependencies) | set(parts))
        payload = encode(
            {"format": RELATION_FORMAT, "value": relation, "evidence_parts": parts, "dependencies": closure}
        )
        key = hashlib.sha256(payload).hexdigest()
        return key if key == previous else self._put_bytes(payload, closure)

    def _relation_evidence(self, items):
        if items in self._evidence_chunks:
            self._evidence_chunks.move_to_end(items)
            return self._evidence_chunks[items]
        key = self.put_record(
            {"ids": [identity for identity, _ in items]},
            dependencies=[ref for _, ref in items if ref is not None],
        )
        self._evidence_chunks[items] = key
        if len(self._evidence_chunks) > 1024:
            self._evidence_chunks.popitem(last=False)
        return key

    def record(self, key):
        return self._record_value(self._load(key))

    def _record_value(self, loaded, *, evidence_text=None):
        if not isinstance(loaded, dict) or "value" not in loaded:
            raise CorruptObject("Invalid state record")
        if loaded.get("format") == "vks.record.v1":
            return loaded["value"]
        if loaded.get("format") == EVIDENCE_FORMAT:
            try:
                texts = {
                    name: (evidence_text[key] if evidence_text is not None else self._raw(key)).decode("utf-8")
                    for name, key in loaded["text"].items()
                }
            except UnicodeError as exc:
                raise CorruptObject("Invalid evidence text") from exc
            return {**loaded["value"], **texts}
        if loaded.get("format") == RELATION_FORMAT:
            evidence = []
            for key in loaded["evidence_parts"]:
                part = self._load(key)
                if not isinstance(part, dict) or part.get("format") != "vks.record.v1":
                    raise CorruptObject("Invalid relation evidence record")
                evidence.extend(part["value"]["ids"])
            return {**loaded["value"], "evidence_ids": evidence}
        raise CorruptObject("Invalid state record")

    def _put(self, value, dependencies):
        return self._put_bytes(encode(value), dependencies)

    @contextmanager
    def batch(self):
        self._pending_inline = {}
        self._pending_edges = []
        try:
            yield
            self._flush_batch()
        except BaseException:
            self._evidence_chunks.clear()
            raise
        finally:
            self._pending_inline = None
            self._pending_edges = None

    def _flush_batch(self):
        if self._pending_inline:
            self.new_stored_bytes += self.store.store_inline_batch(self.session, self._pending_inline)
            self._pending_inline.clear()
        self._insert_edges(self._pending_edges)
        self._pending_edges.clear()

    def _insert_edges(self, edges):
        store_edges(self.session, edges)

    def _put_bytes(self, payload, dependencies):
        if self._pending_inline is not None and len(payload) <= INLINE_LIMIT:
            key = hashlib.sha256(payload).hexdigest()
            self._pending_inline[key] = payload
        else:
            receipt = self.store.put(self.session, payload)
            self.new_stored_bytes += receipt.new_stored_bytes
            key = receipt.hash
        edges = [{"parent_hash": key, "child_hash": child} for child in sorted(set(dependencies))]
        if self._pending_edges is None:
            self._insert_edges(edges)
        else:
            self._pending_edges.extend(edges)
            if len(self._pending_inline) >= 200 or len(self._pending_edges) >= 3000:
                self._flush_batch()
        return key

    def read_keys(self):
        """Bounded prefetch hint only. Never share decoded nodes between sessions."""
        return tuple(key for key, (_, size) in self._cache.items() if size <= 256 * 1024)[:512]

    def _load(self, key):
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key][0]
        return self._cache_bytes(key, self._raw(key))

    def _raw(self, key):
        raw = self._pending_inline.get(key) if self._pending_inline is not None else None
        return self.store.read(key, session=self.session) if raw is None else raw

    def _cache_bytes(self, key, raw):
        try:
            decoded = json.loads(raw)
        except (UnicodeError, ValueError, RecursionError) as exc:
            raise CorruptObject("Invalid state object") from exc
        if previous := self._cache.pop(key, None):
            self._cached_bytes -= previous[1]
        weight = len(raw) * 4 + 256
        if weight <= 64 * 1024 * 1024:
            while self._cached_bytes + weight > 64 * 1024 * 1024:
                _identity, (_value, removed) = self._cache.popitem(last=False)
                self._cached_bytes -= removed
            self._cache[key] = (decoded, weight)
            self._cached_bytes += weight
        return decoded

    def _root(self, project_id, root):
        if root is None:
            return FORMAT, {}
        payload = self._load(root)
        if (
            not isinstance(payload, dict)
            or payload.get("schema") not in (LEGACY_FORMAT, FORMAT)
            or payload.get("project_id") != project_id
        ):
            raise CorruptObject("State root does not belong to the project or format")
        return payload["schema"], {name: NodeRef(*ref) for name, ref in payload["collections"].items()}

    def _collections(self, project_id, root):
        return self._root(project_id, root)[1]

    def _node(self, ref, depth):
        node = self._load(ref.hash)
        if not isinstance(node, list) or len(node) != 3 or node[1] != depth or node[0] not in {"bucket", "index"}:
            raise CorruptObject("Invalid state trie node")
        return node[0], node[2]

    def _index(self, children, depth):
        refs = {prefix: ref.data() for prefix, ref in children.items()}
        return NodeRef(
            self._put(["index", depth, refs], [ref.hash for ref in children.values()]),
            sum(ref.members for ref in children.values()),
            sum(ref.weight for ref in children.values()),
        )

    def _bucket(self, rows, depth, width, limit):
        ordered = sorted(rows.items())
        members = len(ordered)
        entries = encode(ordered)
        weight = len(entries) - 1
        prefix = f'["bucket",{depth},'.encode("ascii")
        if depth > 0 and (len(prefix) + len(entries) + 1 <= limit or width == 1 and members == 1):
            key = self._put_bytes(prefix + entries + b"]", rows.values())
            return NodeRef(key, members, weight)
        if depth * width == 64:
            raise ValueError("Stable identities exceed the largest state bucket")
        return self._index(
            {
                prefix: self._bucket(subset, depth + 1, width, limit)
                for prefix, subset in _groups(rows, depth, width).items()
            },
            depth,
        )

    def _prefetch_nodes(self, refs):
        self.prefetch_objects(ref.hash for ref in refs)

    def prefetch_objects(self, keys):
        keys = [key for key in keys if key not in self._cache and key not in (self._pending_inline or {})]
        if not keys:
            return
        try:
            payloads = self.store.read_many(self.session, keys, limit=64 * 1024 * 1024)
        except ObjectLimitExceeded:
            return
        for key, raw in payloads.items():
            self._cache_bytes(key, raw)

    def _entries(self, ref, depth, checkpoint=None):
        if checkpoint is not None:
            checkpoint()
        kind, content = self._node(ref, depth)
        if kind == "bucket":
            yield from map(tuple, content)
        else:
            children = (NodeRef(*content[prefix]) for prefix in sorted(content))
            for group in batched(children, 32):
                self._prefetch_nodes(group)
                for child in group:
                    yield from self._entries(child, depth + 1, checkpoint)

    def _apply(self, ref, changes, depth, width, limit):
        kind, content = self._node(ref, depth) if ref else ("bucket", [])
        if kind == "bucket":
            rows = dict(content)
            for stable_id, value in changes.items():
                if value is None:
                    rows.pop(stable_id, None)
                else:
                    rows[stable_id] = value
            return self._bucket(rows, depth, width, limit) if rows else None

        children = {prefix: NodeRef(*child) for prefix, child in content.items()}
        for prefix, subset in _groups(changes, depth, width).items():
            updated = self._apply(children.get(prefix), subset, depth + 1, width, limit)
            if updated is None:
                children.pop(prefix, None)
            else:
                children[prefix] = updated
        if not children:
            return None
        weight = sum(child.weight for child in children.values())
        members = sum(child.members for child in children.values())
        if depth > 0 and (weight + len(encode(["bucket", depth, []])) - 1 <= limit or width == 1 and members == 1):
            rows = {
                stable_id: value for child in children.values() for stable_id, value in self._entries(child, depth + 1)
            }
            return self._bucket(rows, depth, width, limit)
        return self._index(children, depth)

    def update(self, project_id, root, changes):
        """Update only buckets affected by the supplied stable IDs."""
        schema, collections = self._root(project_id, root)
        width, limit = (2, 1024 * 1024) if schema == LEGACY_FORMAT else (1, BUCKET_LIMIT)
        with self.batch():
            for name, items in changes.items():
                if not items:
                    continue
                updated = self._apply(collections.get(name), items, 0, width, limit)
                if updated is None:
                    collections.pop(name, None)
                else:
                    collections[name] = updated
            return self._put(
                {
                    "schema": schema,
                    "project_id": project_id,
                    "collections": {k: v.data() for k, v in collections.items()},
                },
                [ref.hash for ref in collections.values()],
            )

    def items(self, project_id, root, collection):
        ref = self._collections(project_id, root).get(collection)
        if ref is not None:
            yield from self._entries(ref, 0)

    def prefetch_collections(self, project_id, roots, names):
        """Prefetch shared trie heads for a bounded group of historical roots."""
        for group in batched(roots, 512):
            self.prefetch_objects(group)
            heads = {ref.hash for root in group for name, ref in self._collections(project_id, root).items()
                     if name in names}
            if (heads and self.session.info.get("vks_graph_read_facts")
                    and self.session.bind.dialect.name == "sqlite" and names == {"workspace", "graphs"}):
                self._prefetch_graph_branch(heads)
            self.prefetch_objects(heads)

    def _prefetch_graph_branch(self, heads):
        """Link sets are hints only. Every node still goes through the normal hash and schema checks."""
        from sqlalchemy import select, text
        from ..object_store import ObjectCatalog

        prepared = self.session.info.setdefault("vks_graph_catalog", {})
        missing = heads - prepared.keys()
        if not missing:
            return
        # Only bounded graph/workspace branches, never the entity trie.
        query = text("""
            WITH RECURSIVE offsets(i) AS (VALUES(1) UNION ALL SELECT i+32 FROM offsets WHERE i<2017),
            branch(h, depth) AS (
                SELECT value, 0 FROM json_each(:heads)
                UNION ALL
                SELECT lower(hex(substr(l.child_hashes, o.i, 32))), b.depth+1
                FROM branch b JOIN v5_object_link_set l ON l.parent_hash=b.h
                CROSS JOIN offsets o WHERE b.depth<3 AND o.i+31<=length(l.child_hashes)
                LIMIT 256
            )
            SELECT * FROM v5_object_catalog WHERE hash IN (SELECT h FROM branch)
                AND (inline_data IS NULL OR length(inline_data)<=16384)
        """)
        for row in self.session.scalars(select(ObjectCatalog).from_statement(query), {"heads": json.dumps(sorted(missing))}):
            prepared[row.hash] = row

    def first_items(self, project_id, roots, collection):
        """Batch the leftmost trie paths, in exactly the order items() visits them."""
        found = {}
        level = {root: ref for root in roots if (ref := self._collections(project_id, root).get(collection))}
        depth = 0
        while level:
            self._prefetch_nodes(set(level.values()))
            children = {}
            for root, node in level.items():
                kind, content = self._node(node, depth)
                if not content:
                    continue
                if kind == "bucket":
                    found[root] = tuple(content[0])
                else:
                    children[root] = NodeRef(*content[min(content)])
            level = children
            depth += 1
        return found

    def _level_entries(self, ref):
        """Read a bounded collection in trie order without a round trip per branch."""
        level = [((), ref)]
        buckets = {}
        depth = 0
        while level:
            children = []
            for group in batched(level, 2048):
                self._prefetch_nodes(node for _, node in group)
                for path, node in group:
                    kind, content = self._node(node, depth)
                    if kind == "bucket":
                        buckets[path] = content
                    else:
                        children.extend((path + (key,), NodeRef(*value)) for key, value in content.items())
            level = children
            depth += 1
        for path in sorted(buckets):
            yield from map(tuple, buckets[path])

    def member_map(self, project_id, root, collection):
        ref = self._collections(project_id, root).get(collection)
        if ref is None:
            return {}
        if ref.members <= 60000:
            return dict(self._level_entries(ref))
        return dict(self._entries(ref, 0))

    def _entity_records(self, ref):
        for batch in batched(self._level_entries(ref), 2048):
            values = self.record_values((key for _, key in batch), batch_size=2048)
            for identity, key in batch:
                yield identity, values[key]

    def records(self, project_id, root, collection):
        """Read scoped records with bounded catalogue queries and exact object verification."""
        if collection == "entities" and (
            self.session.info.get("vks_read_only") or "vks_review_selection_facts" in self.session.info
        ):
            ref = self._collections(project_id, root).get(collection)
            if ref and ref.members <= 60000:
                yield from self._entity_records(ref)
                return
        size = 128 if collection == "graphs" else 32
        for batch in batched(self.items(project_id, root, collection), size):
            values = self.record_values((key for _, key in batch), batch_size=size)
            for identity, key in batch:
                yield identity, values[key]

    def record_values(self, keys, *, batch_size=32):
        values = {}
        budget = 16 * 1024 * 1024
        for batch in batched(dict.fromkeys(keys), batch_size):
            missing = [key for key in batch if key not in self._cache]
            try:
                payloads = self.store.read_many(self.session, missing, limit=budget)
            except ObjectLimitExceeded:
                # Individual records can exceed the prefetch budget.
                payloads = {}
            loaded = {
                key: self._cache_bytes(key, payloads[key]) if key in payloads else self._load(key)
                for key in batch
            }
            evidence_text = None
            if self._pending_inline is None:
                text_keys = {
                    key for row in loaded.values() if isinstance(row, dict) and row.get("format") == EVIDENCE_FORMAT
                    for key in row["text"].values()
                }
                if text_keys:
                    try:
                        evidence_text = self.store.read_many(self.session, text_keys, limit=budget)
                    except ObjectLimitExceeded:
                        # Large evidence still uses the ordinary verified object reads.
                        pass
            for key, row in loaded.items():
                values[key] = self._record_value(row, evidence_text=evidence_text)
        return values

    def find(self, project_id, root, collection, stable_id):
        schema, collections = self._root(project_id, root)
        ref = collections.get(collection)
        width = 2 if schema == LEGACY_FORMAT else 1
        depth = 0
        while ref is not None:
            kind, content = self._node(ref, depth)
            if kind == "bucket":
                return next((value for key, value in content if key == stable_id), None)
            child = content.get(_prefix(stable_id, depth, width))
            ref = NodeRef(*child) if child is not None else None
            depth += 1
        return None

    def find_many(self, project_id, root, collection, identities):
        return self.find_across(project_id, collection, {root: identities})[root]

    def find_across(self, project_id, collection, requests):
        """Resolve exact paths in several immutable snapshots in depth order."""
        result = {}
        pending = []
        if len(requests) > 1:
            self.prefetch_objects(key for key in requests if key)
        for root, identities in requests.items():
            schema, collections = self._root(project_id, root)
            output = result[root] = dict.fromkeys(identities)
            first = collections.get(collection)
            if output and first:
                pending.append((first, output, output, 2 if schema == LEGACY_FORMAT else 1))
        depth = 0
        while pending:
            children = []
            for batch in batched(pending, 512):
                self._prefetch_nodes(ref for ref, *_ in batch)
                for ref, remaining, output, width in batch:
                    kind, content = self._node(ref, depth)
                    if kind == "bucket":
                        rows = dict(content)
                        for identity in remaining:
                            output[identity] = rows.get(identity)
                    else:
                        children.extend(
                            (NodeRef(*content[prefix]), group, output, width)
                            for prefix, group in _groups(remaining, depth, width).items()
                            if prefix in content
                        )
            pending = children
            depth += 1
        return result

    def _warm_changes(self, before, after, checkpoint):
        """Batch changed trie paths by depth. Keep comparison order and verified reads untouched."""
        pairs = [(before, after)]
        for depth in range(65):
            children = []
            for batch in batched(pairs, 200):
                if checkpoint is not None:
                    checkpoint()
                self._prefetch_nodes(ref for pair in batch for ref in pair if ref)
                for old, new in batch:
                    left = self._node(old, depth) if old else (None, {})
                    right = self._node(new, depth) if new else (None, {})
                    a = left[1] if left[0] == "index" else {}
                    b = right[1] if right[0] == "index" else {}
                    for prefix in a.keys() | b.keys():
                        if a.get(prefix) != b.get(prefix):
                            children.append((NodeRef(*a[prefix]) if prefix in a else None,
                                             NodeRef(*b[prefix]) if prefix in b else None))
                            if len(children) >= 8192:
                                return
            if not children:
                return
            pairs = children

    def _changed_entries(self, before, after, depth, same_layout, checkpoint):
        if before == after:
            return
        if checkpoint is not None:
            checkpoint()
        old_kind, old_data = self._node(before, depth) if before else (None, None)
        new_kind, new_data = self._node(after, depth) if after else (None, None)
        if same_layout and old_kind == new_kind == "index":
            for prefix in sorted(old_data.keys() | new_data.keys()):
                old_child = NodeRef(*old_data[prefix]) if prefix in old_data else None
                new_child = NodeRef(*new_data[prefix]) if prefix in new_data else None
                yield from self._changed_entries(old_child, new_child, depth + 1, same_layout, checkpoint)
            return
        old = dict(self._entries(before, depth, checkpoint)) if before else {}
        new = dict(self._entries(after, depth, checkpoint)) if after else {}
        for stable_id in sorted(old.keys() | new.keys()):
            if old.get(stable_id) != new.get(stable_id):
                yield stable_id, old.get(stable_id), new.get(stable_id)

    def compare(self, project_id, before_root, after_root, *, checkpoint=None, prefetch=False):
        if before_root == after_root:
            return
        before_schema, before = self._root(project_id, before_root)
        after_schema, after = self._root(project_id, after_root)
        for name in sorted(before.keys() | after.keys()):
            if prefetch and before_schema == after_schema and before.get(name) != after.get(name):
                self._warm_changes(before.get(name), after.get(name), checkpoint)
            for stable_id, old, new in self._changed_entries(
                before.get(name), after.get(name), 0, before_schema == after_schema, checkpoint
            ):
                if checkpoint is not None:
                    checkpoint()
                yield Change(name, stable_id, old, new)
