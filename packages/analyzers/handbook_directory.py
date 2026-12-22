"""Data-only directory reader, also usable in a short-lived interpreter."""

import json
import sys
from hashlib import sha256

from .offline_prototype import HANDBOOK, _inflate, _scripts, handbook_toc
from .vks_ingest import safe_path


def handbook_navigation(raw, *, prefix="handbook/"):
    """Read a supported handbook's declared TOC as data; execute nothing."""
    envelope = _scripts(raw, {HANDBOOK: "application/octet-stream", "fh-pack-meta": "application/json"})
    if HANDBOOK in envelope:
        raw = _inflate(envelope[HANDBOOK], handbook=True)
        meta = json.loads(envelope.get("fh-pack-meta", "{}"))
        if (
            meta.get("format") != "fh-gzip-html-1"
            or meta.get("bytes") != len(raw)
            or meta.get("sha256") != sha256(raw).hexdigest()
        ):
            raise ValueError("Invalid handbook envelope")
    del envelope
    large_scripts = []
    source = _scripts(raw, {"source-data": "application/json"}, large_scripts=large_scripts).get("source-data")
    if not source:
        return {"order": [], "categories": []}
    documents = json.loads(source)
    if not isinstance(documents, dict) or len(documents) > 5000:
        raise ValueError("Invalid handbook document directory")
    paths = {}
    for key, document in documents.items():
        if isinstance(document, dict) and isinstance(document.get("path"), str):
            paths[key] = prefix + safe_path(document["path"])
    del documents, source
    return handbook_toc(_toc_markup(raw, large_scripts), paths)


def _toc_markup(raw, large_scripts):
    # The TOC parser needs the surrounding markup only. Omit unique script
    # bodies already identified by HTMLParser, never matching arbitrary tags
    # inside JSON. Leave ambiguous or repeated content intact.
    spans = []
    if len(large_scripts) <= 8:
        while large_scripts:
            body = large_scripts.pop().encode("utf-8")
            prefix_bytes = body[:64]
            offset = raw.find(prefix_bytes)
            if offset >= 0 and raw.find(prefix_bytes, offset + 1) < 0 and raw.startswith(body, offset):
                spans.append((offset, offset + len(body)))
            del body
    large_scripts.clear()
    if spans:
        parts = []
        cursor = 0
        for start, end in sorted(spans):
            parts.append(memoryview(raw)[cursor:start])
            cursor = end
        parts.append(memoryview(raw)[cursor:])
        return b"".join(parts)
    return raw


if __name__ == "__main__":
    plan = handbook_navigation(sys.stdin.buffer.read(), prefix=sys.argv[1])
    sys.stdout.buffer.write(json.dumps(plan, ensure_ascii=False).encode("utf-8"))
