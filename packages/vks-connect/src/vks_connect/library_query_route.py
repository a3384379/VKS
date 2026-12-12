"""Run unscoped searches and section reads against a verified projection."""

import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

from .config import read_library_selection
from .library_integrity import file_signature, matches_segments, verify_digest
from .library_query_cache import MAX_SOURCE_BYTES, ProjectionFallback, latest_ref, load_projection
from .library_retrieval import planned_search, query_plan
from .library_tool_contract import SEARCH, SECTION, host_capabilities


def search_arguments(arguments):
    # Accept a subset of the shared tool schema. All other inputs go to the SDK
    # for full schema validation and normal retrieval/error handling.
    if arguments.keys() - {"library_ref", "query", "retrieval_mode", "limit", "subqueries", "include_references"}:
        raise ProjectionFallback
    ref = arguments.get("library_ref")
    query = arguments.get("query")
    mode = arguments.get("retrieval_mode", "auto")
    limit = arguments.get("limit", 8)
    subqueries = arguments.get("subqueries")
    if (
        not isinstance(ref, str) or not re.fullmatch(r"[a-f0-9]{64}", ref)
        or not isinstance(query, str) or not 1 <= len(query) <= 240
        or mode not in ("auto", "keyword")
        or type(limit) is not int or not 1 <= limit <= 20
        or arguments.get("include_references", False) is not False
    ):
        raise ProjectionFallback
    if "subqueries" in arguments and (
        not isinstance(subqueries, list) or not 1 <= len(subqueries) <= 4
        or any(not isinstance(text, str) or len(text) > 240 or not text.strip() for text in subqueries)
        or len(set(subqueries)) != len(subqueries)
    ):
        raise ProjectionFallback
    return ref, query.strip(), mode, limit, subqueries or ()


def section_arguments(arguments):
    ref = arguments.get("library_ref")
    sid = arguments.get("section_id")
    offset, size = arguments.get("offset", 0), arguments.get("max_chars", 8000)
    if (arguments.keys() - {"library_ref", "section_id", "offset", "max_chars"}
            or not isinstance(ref, str) or not re.fullmatch(r"[a-f0-9]{64}", ref)
            or not isinstance(sid, str) or not 1 <= len(sid) <= 96
            or type(offset) is not int or not 0 <= offset <= 2_000_000
            or type(size) is not int or not 100 <= size <= 8000):
        raise ProjectionFallback
    return ref, sid, offset, size


class QueryRoute:
    def __init__(self, preference, root):
        self.preference = preference
        self.root = root
        self.projection = None
        self.last_hybrid = None

    def close(self):
        self.last_hybrid = None
        if self.projection is not None:
            self.projection.close()
            self.projection = None

    def _verified(self, path, signature, checkpoint):
        if self.projection.segments:
            return matches_segments(path, signature, self.projection.segments, file_signature, checkpoint)
        return verify_digest(path, signature, checkpoint) == self.projection.ref

    def _open(self, path, signature, expected, checkpoint):
        # Overlap source SHA-256 and reading/authenticating the likely cache.
        # Verify the exact source digest before decoding even the manifest.
        size = signature[2]
        hint = latest_ref(self.root, size, checkpoint)
        if hint and (not expected or hint == expected):
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="vks-source") as pool:
                digest = pool.submit(verify_digest, path, signature, checkpoint)
                try:
                    return load_projection(self.root, hint, size, checkpoint, source_digest=digest)
                except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                    ref = digest.result()
                    if ref == hint:
                        raise
        else:
            ref = verify_digest(path, signature, checkpoint)
        if not ref or (expected and ref != expected):
            raise ProjectionFallback
        return load_projection(self.root, ref, size, checkpoint)

    def call(self, name, arguments, host, qoder_ui, checkpoint):
        options = search_arguments(arguments) if name == SEARCH else None
        if name == SECTION:
            options = section_arguments(arguments)
        selection = read_library_selection(self.preference)
        path = selection[0].expanduser().resolve(strict=True)
        if path.suffix.lower() not in (".html", ".htm") or not path.is_file():
            raise ProjectionFallback
        signature = file_signature(path.stat())
        if not 0 < signature[2] <= MAX_SOURCE_BYTES:
            raise ProjectionFallback
        if self.projection is None or selection != self.selection or path != self.path:
            self.close()
            self.projection = self._open(path, signature, options[0] if options else None, checkpoint)
            self.projection.file_url = path.as_uri()
            self.selection, self.path = selection, path
        elif not self._verified(path, signature, checkpoint):
            raise ProjectionFallback
        if file_signature(path.stat()) != signature or read_library_selection(self.preference) != selection:
            raise ProjectionFallback

        projection = self.projection
        if options is None:
            return {
                "data": {
                    **projection.context_data, "file_name": path.name, "file_url": projection.file_url,
                    "host_capabilities": host_capabilities(host, qoder_ui=qoder_ui),
                }
            }
        if projection.ref != options[0]:
            raise ProjectionFallback
        key = None
        if name == SECTION:
            result = {"data": projection.read(*options[1:])}
        else:
            # One successful response per open projection. Retain no query
            # text, never cache a model failure, and always recheck the source.
            if options[2] == "auto" and projection.context_data["local_vector_index"]:
                key = sha256(json.dumps(options).encode()).digest()
            if self.last_hybrid and self.last_hybrid[0] == key:
                result = self.last_hybrid[1]
            else:
                result = self._search(projection, *options[1:], checkpoint)
        if read_library_selection(self.preference) != selection or not self._verified(path, signature, checkpoint):
            raise ProjectionFallback
        if read_library_selection(self.preference) != selection:
            raise ProjectionFallback
        if key is not None and result["retrieval"]["vector_source"] == "local":
            self.last_hybrid = key, result
        return result

    @staticmethod
    def _search(projection, query, mode, limit, subqueries, checkpoint):
        queries = ((query,) if mode == "keyword" and not subqueries else
                   query_plan(query, library=projection, subqueries=subqueries))
        index = fallback = None
        vectors = ()
        if mode == "auto" and query:
            index = projection.local_index(checkpoint)
            if index is None:
                fallback = "no_local_index"
            else:
                from .local_embeddings import LocalModelError, local_query

                try:
                    vectors = tuple(local_query(text) for text in queries)
                except LocalModelError:
                    fallback = "local_model_unavailable"
        rows = planned_search(projection, queries, limit, vectors=vectors, index=index,
                              primary=None if subqueries else query, checkpoint=checkpoint)
        return {
            "data": rows, "retrieval": {
                "requested": mode,
                "used": "hybrid" if vectors else "keyword",
                "fallback": fallback,
                "vector_source": "local" if vectors else None,
                **({"query_count": len(queries)} if len(queries) > 1 else {}),
            },
        }
