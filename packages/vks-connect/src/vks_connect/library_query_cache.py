"""Private, authenticated projections of successfully parsed library bytes."""

import hmac
import json
import os
import sqlite3
import stat
import tempfile
import unicodedata
from collections import Counter
from functools import cached_property
from hashlib import sha256
from heapq import nsmallest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

from .library_cache import MIN_SECTIONS, QUERY_DISK_BYTES, private_cache_key, private_info
from .library_integrity import Segment, source_segments
from .library_search_text import keyword_score, normalized, quote_start, terms

# Bump with parser semantics, cached context, or the physical search format.
FORMAT = ("vks-query-v1", unicodedata.unidata_version)
PAGE_BYTES = 4096
MAX_DB_BYTES = 32 * 1024 * 1024
MAX_CONTEXT_BYTES = 16 * 1024
MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_ENTRY_BYTES = 36 + MAX_DB_BYTES + MAX_CONTEXT_BYTES
DOMAIN = b"vks-library-query-v1\0"


def cache_root(preference):
    if (os.name == "posix" and hasattr(sqlite3.Connection, "deserialize")
            and os.getenv("VKS_CONNECT_LIBRARY_CACHE") == "on"):
        return preference.parent / "library-cache" / "query"
    return None


def read_private(path, limit, checkpoint):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not private_info(before, stat.S_ISREG) or not 0 < before.st_size <= limit:
            raise ValueError("invalid cache file")
        data = bytearray(before.st_size)
        view = memoryview(data)
        for offset in range(0, len(data), 1024 * 1024):
            checkpoint()
            part = view[offset:offset + 1024 * 1024]
            if stream.readinto(part) != len(part):
                raise ValueError("incomplete cache file")
        after = os.fstat(stream.fileno())
        if (before.st_mtime_ns, before.st_ctime_ns, before.st_size) != (
            after.st_mtime_ns, after.st_ctime_ns, after.st_size,
        ):
            raise ValueError("cache file changed")
        return view


def load_projection(root, ref, file_size, checkpoint):
    if not private_info(root.stat(follow_symlinks=False), stat.S_ISDIR):
        raise ValueError("invalid cache directory")
    key = read_private(root / "key", 32, checkpoint)
    if len(key) != 32:
        raise ValueError("invalid cache key")
    raw = read_private(root / (ref + ".query"), MAX_ENTRY_BYTES, checkpoint)
    size = int.from_bytes(raw[32:36], "big")
    if not 0 < size <= MAX_CONTEXT_BYTES or not 0 < len(raw) - 36 - size <= MAX_DB_BYTES:
        raise ValueError("invalid cache size")
    tag = hmac.new(bytes(key), DOMAIN, "sha256")
    tag.update(raw[32:])
    checkpoint()
    if not hmac.compare_digest(tag.digest(), raw[:32]):
        raise ValueError("invalid cache authentication")
    manifest = json.loads(bytes(raw[36:36 + size]))
    if (tuple(manifest["format"]) != FORMAT or manifest["context"]["library_ref"] != ref
            or manifest["source_size"] != file_size):
        raise ValueError("outdated query cache")
    segments = tuple(Segment(start, count, bytes.fromhex(digest)) for start, count, digest in manifest["segments"])
    cursor = 0
    for part in segments:
        if part.offset != cursor or part.length <= 0 or len(part.digest) != 32:
            raise ValueError("invalid source range")
        cursor += part.length
    if segments and (len(segments) != 4 or cursor != file_size):
        raise ValueError("incomplete source ranges")
    db = sqlite3.connect(":memory:")
    try:
        db.deserialize(raw[36 + size:])
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
    except BaseException:
        db.close()
        raise
    return QueryProjection(db, manifest["context"], segments)


def save_projection(library, source, root, checkpoint):
    if root is None or len(source) > MAX_SOURCE_BYTES or len(library.sections) < MIN_SECTIONS:
        return
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not private_info(root.stat(follow_symlinks=False), stat.S_ISDIR):
            return
        import fcntl

        # Only one process may build or prune while holding this private directory's lock.
        fd = os.open(root / "write.lock", os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, "rb") as lock:
            if not private_info(os.fstat(lock.fileno()), stat.S_ISREG):
                return
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return  # The library remains available via the full reader.
            _save_projection(library, source, root, checkpoint)
    except (OSError, ValueError, OverflowError, sqlite3.Error):
        return


def _save_projection(library, source, root, checkpoint):
    try:
        previous = load_projection(root, library.ref, len(source), checkpoint)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        pass
    else:
        previous.close()
        return
    key = private_cache_key(root, "key")
    if key is None:
        return
    context = library.context()
    context["file_name"] = context["file_url"] = None
    segments = library.segments or source_segments(source, checkpoint)
    manifest = json.dumps({
        "format": FORMAT, "source_size": len(source), "context": context,
        "segments": [(part.offset, part.length, part.digest.hex()) for part in segments],
    }, ensure_ascii=False, separators=(",", ":")).encode()
    if len(manifest) > MAX_CONTEXT_BYTES:
        return
    with tempfile.TemporaryDirectory(dir=root, prefix=".build-") as temporary:
        staged = Path(temporary) / "index.sqlite3"
        _write_index(staged, library, checkpoint)
        size = staged.stat().st_size
        header = len(manifest).to_bytes(4, "big")
        tag = hmac.new(key, DOMAIN + header + manifest, "sha256")
        entry = Path(temporary) / "projection"
        target = root / (library.ref + ".query")
        with open(entry, "xb", opener=_private_opener) as output, staged.open("rb") as data:
            output.write(bytes(32) + header + manifest)
            for chunk in iter(lambda: data.read(1024 * 1024), b""):
                checkpoint()
                tag.update(chunk)
                output.write(chunk)
            output.seek(0)
            output.write(tag.digest())
        checkpoint()
        if _prune(root, target, size + 36 + len(manifest)):
            entry.replace(target)


def _private_opener(path, flags):
    return os.open(path, flags, 0o600)


def _write_index(staged, library, checkpoint):
    db = sqlite3.connect(staged)
    try:
        db.executescript(f"""
            PRAGMA page_size={PAGE_BYTES};
            PRAGMA max_page_count={MAX_DB_BYTES // PAGE_BYTES};
            PRAGMA journal_mode=OFF;
            CREATE TABLE section(
                position INTEGER PRIMARY KEY, sid TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
                document_title TEXT NOT NULL, document_id TEXT, body TEXT NOT NULL,
                indexed_title TEXT NOT NULL, indexed_body TEXT NOT NULL, text_length INTEGER NOT NULL,
                binding_count INTEGER NOT NULL
            );
            CREATE TABLE posting(
                token TEXT NOT NULL, position INTEGER NOT NULL, frequency INTEGER NOT NULL, in_title INTEGER NOT NULL,
                PRIMARY KEY(token, position)
            ) WITHOUT ROWID;
        """)
        with db:
            for position, (sid, section) in enumerate(library.sections.items()):
                checkpoint()
                db.execute("INSERT INTO section VALUES (?,?,?,?,?,?,?,?,?,?)", (
                    position, sid, section.title, section.document_title, section.document_id, section.content,
                    section.indexed_title, section.indexed_text, len(section.indexed_text),
                    len(library.section_bindings.get(sid, ())),
                ))
                # Rebuild from verified chapter text, including when the legacy term cache hit.
                counts = Counter(terms(section.indexed_title + " " + section.indexed_text))
                db.executemany("INSERT INTO posting VALUES (?,?,?,?)", (
                    (token, position, count, token in section.indexed_title) for token, count in counts.items()
                ))
    finally:
        db.close()


def _prune(root, target, incoming):
    entries = []
    total = incoming
    for entry in root.glob("*.query"):
        if entry == target or len(entry.stem) != 64 or any(c not in "0123456789abcdef" for c in entry.stem):
            continue
        info = entry.stat(follow_symlinks=False)
        if private_info(info, stat.S_ISREG):
            entries.append((info.st_mtime_ns, info.st_size, entry))
            total += info.st_size
    for _, size, entry in sorted(entries):
        if total <= QUERY_DISK_BYTES:
            break
        entry.unlink()
        total -= size
    return total <= QUERY_DISK_BYTES


class QueryProjection:
    def __init__(self, db, context, segments):
        self.db = db
        # v1 projections already distinguish the two accepted envelope formats.
        context.setdefault("schema_version", 2 if context.get("storage_format") == "state_root" else 1)
        self.context_data = context
        self.segments = segments
        self.ref = context["library_ref"]
        self.exact_matches = {}

    def close(self):
        self.db.close()

    @cached_property
    def sections(self):
        return {sid: SimpleNamespace(title=title) for sid, title in self.db.execute("SELECT sid, title FROM section")}

    @cached_property
    def section_facts(self):
        return {position: (sid, length) for position, sid, length in self.db.execute(
            "SELECT position, sid, text_length FROM section",
        )}

    def prepare_matches(self, queries, checkpoint):
        if len(queries) <= 1:
            return
        # Several facets share a single scan. Each comparison uses the same
        # normalized text and substring semantics as the full scorer.
        matches = {text: {} for query in queries if (text := normalized(query).strip())}
        for index, (position, title, body) in enumerate(self.db.execute(
            "SELECT position, indexed_title, indexed_body FROM section",
        )):
            if index % 256 == 0:
                checkpoint()
            for text, hits in matches.items():
                in_title, in_body = text in title, text in body
                if in_title or in_body:
                    hits[position] = in_title, in_body
        self.exact_matches = matches

    def search_candidates(self, query, limit, *, semantic=(), eligible=None, checkpoint):
        query = normalized(query).strip()
        if not query:
            return []
        query_terms = set(terms(query))
        if len(query_terms) > 32:
            raise ProjectionFallback
        postings = {}
        # Visit the terms in the same order as the original floating-point sum.
        for token in query_terms:
            checkpoint()
            for position, count, in_title in self.db.execute(
                "SELECT position, frequency, in_title FROM posting WHERE token=?", (token,),
            ):
                postings.setdefault(position, []).append((count, in_title))
        exact = self.exact_matches.get(query)
        if exact is None:
            exact = {
                pos: (title, body) for pos, title, body in self.db.execute(
                    "SELECT position, instr(indexed_title,:q), instr(indexed_body,:q) FROM section "
                    "WHERE instr(indexed_title,:q) OR instr(indexed_body,:q)", {"q": query},
                )
            }
        facts = self.section_facts
        ranked = []
        for index, pos in enumerate(postings.keys() | exact.keys()):
            if index % 256 == 0:
                checkpoint()
            sid, length = facts[pos]
            score = keyword_score(postings.get(pos, ()), length, *exact.get(pos, (False, False)))
            if score:
                ranked.append((-score, sid))
        return [(sid, "keyword") for _, sid in nsmallest(limit, ranked)]

    def search_result(self, sid, query, match):
        title, document_title, document_id, body, bindings = self.db.execute(
            "SELECT title, document_title, document_id, body, binding_count FROM section WHERE sid=?", (sid,),
        ).fetchone()
        start = quote_start(body, frozenset(terms(normalized(query))))
        return {
            "section_id": sid, "title": title, "document_title": document_title,
            **({"document_revision_id": document_id} if document_id else {}),
            "file_url": self.file_url + "#" + urlencode({"section": sid}),
            "excerpt": body[start:start + 480].rstrip(), "quote_start": start,
            "binding_count": bindings, "match": match,
        }


class ProjectionFallback(Exception):
    """Defer to the SDK and full library for operations outside this projection."""
