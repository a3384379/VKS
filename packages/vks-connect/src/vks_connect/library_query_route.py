"""Run unscoped searches and section reads against a verified projection."""

import re

from .config import read_library_selection
from .library_integrity import file_signature, matches_segments, verify_digest
from .library_query_cache import MAX_SOURCE_BYTES, ProjectionFallback, load_projection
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

    def close(self):
        if self.projection is not None:
            self.projection.close()
            self.projection = None

    def _verified(self, path, signature, checkpoint):
        if self.projection.segments:
            return matches_segments(path, signature, self.projection.segments, file_signature, checkpoint)
        return verify_digest(path, signature, checkpoint) == self.projection.ref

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
            ref = verify_digest(path, signature, checkpoint)
            if not ref or (options and ref != options[0]):
                raise ProjectionFallback
            self.projection = load_projection(self.root, ref, signature[2], checkpoint)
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
        if name == SECTION:
            result = {"data": projection.read(*options[1:])}
        else:
            result = self._search(projection, *options[1:], checkpoint)
        if read_library_selection(self.preference) != selection or not self._verified(path, signature, checkpoint):
            raise ProjectionFallback
        if read_library_selection(self.preference) != selection:
            raise ProjectionFallback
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
