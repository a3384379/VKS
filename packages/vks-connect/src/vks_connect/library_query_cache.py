"""Private, authenticated projections of successfully parsed library bytes."""

import hmac
import json
import os
import sqlite3
import stat
import struct
import sys
import tempfile
import threading
import unicodedata
from collections import Counter
from functools import cached_property
from heapq import nsmallest
from pathlib import Path
from urllib.parse import urlencode

from .config import save_private_json
from .library_cache import MIN_SECTIONS, QUERY_DISK_BYTES, private_cache_key, private_info
from .library_integrity import Segment, source_segments
from .library_search_text import CJK_TERMS, fuse_candidates, keyword_score, normalized, quote_start, terms

# Bump with parser semantics, cached context, or the physical search format.
FORMAT = ("vks-query-v2", unicodedata.unidata_version, "compact")
PAGE_BYTES = 4096
MAX_DB_BYTES = 32 * 1024 * 1024
MAX_CONTEXT_BYTES = 16 * 1024
MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_VECTOR_BYTES = 32 * 1024 * 1024
MAX_ENTRY_BYTES = 36 + MAX_DB_BYTES + MAX_CONTEXT_BYTES + MAX_VECTOR_BYTES
# Section count <= 60,000. A negative frequency indicates a title match.
POSTING = struct.Struct(">Hi")
VECTOR_HEADER = struct.Struct("<Hd")
DOMAIN = b"vks-library-query-v2\0"


def cache_root(preference):
    if (os.name == "posix" and hasattr(sqlite3.Connection, "deserialize")
            and hasattr(sqlite3.Connection, "serialize")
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


def latest_ref(root, file_size, checkpoint):
    """A speculative read hint only. Never used to identify the selected library."""
    try:
        if private_info(root.stat(follow_symlinks=False), stat.S_ISDIR):
            hint = json.loads(bytes(read_private(root / "latest.json", 256, checkpoint)))
            ref = hint["ref"]
            if (hint["size"] == file_size and isinstance(ref, str) and len(ref) == 64
                    and all(c in "0123456789abcdef" for c in ref)):
                return ref
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def load_projection(root, ref, file_size, checkpoint, *, source_digest=None):
    if not private_info(root.stat(follow_symlinks=False), stat.S_ISDIR):
        raise ValueError("invalid cache directory")
    key = read_private(root / "key", 32, checkpoint)
    if len(key) != 32:
        raise ValueError("invalid cache key")
    raw = read_private(root / (ref + ".query"), MAX_ENTRY_BYTES, checkpoint)
    size = int.from_bytes(raw[32:36], "big")
    if not 0 < size <= MAX_CONTEXT_BYTES or len(raw) <= 36 + size:
        raise ValueError("invalid cache size")
    tag = hmac.new(bytes(key), DOMAIN, "sha256")
    tag.update(raw[32:])
    checkpoint()
    if not hmac.compare_digest(tag.digest(), raw[:32]):
        raise ValueError("invalid cache authentication")
    if source_digest is not None and source_digest.result() != ref:
        raise ValueError("stale projection hint")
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
    vector_bytes = manifest["vector_bytes"]
    end = len(raw) - vector_bytes
    if not 0 <= vector_bytes <= MAX_VECTOR_BYTES or not 0 < end - 36 - size <= MAX_DB_BYTES:
        raise ValueError("invalid projection lengths")
    db = sqlite3.connect(":memory:")
    try:
        db.deserialize(raw[36 + size:end])
        # Do not retain a second copy of the SQLite image through a subview.
        packed = bytes(raw[end:])
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
    except BaseException:
        db.close()
        raise
    return QueryProjection(db, manifest["context"], segments, packed)


def save_projection(library, source, root, checkpoint, *, background=False):
    if root is None or len(source) > MAX_SOURCE_BYTES or len(library.sections) < MIN_SECTIONS:
        return
    # Capture only fingerprints, not the HTML buffer, for background builds.
    segments = library.segments or source_segments(source, checkpoint)
    args = library, len(source), segments, root
    checkpoint()
    if not background:
        return _publish(*args, checkpoint)
    # A cold MCP read should not wait for the optional index. After the request
    # has been validated, the job is independent of the request's anyio token.
    # The non-daemon worker finishes on normal stdio shutdown. flock bounds
    # concurrent work and the content hash isolates later selection changes.
    try:
        threading.Thread(target=_publish, args=(*args, lambda: None), name="vks-query-cache", daemon=False).start()
    except (RuntimeError, MemoryError):
        return


def _publish(library, source_size, segments, root, checkpoint):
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
            _save_projection(library, source_size, segments, root, checkpoint)
    except (OSError, ValueError, OverflowError, MemoryError, sqlite3.Error):
        return


def _save_projection(library, source_size, segments, root, checkpoint):
    try:
        previous = load_projection(root, library.ref, source_size, checkpoint)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        pass
    else:
        previous.close()
        return
    key = private_cache_key(root, "key")
    if key is None:
        return
    # Keep only keyed digests, scoped to the exact library, format and budget.
    marker = hmac.digest(key, b"overflow\0" + json.dumps(
        (library.ref, FORMAT, PAGE_BYTES, MAX_DB_BYTES),
    ).encode(), "sha256").hex()
    path = root / "oversize.json"
    try:
        markers = json.loads(bytes(read_private(path, 4096, checkpoint)))
        if not isinstance(markers, list) or not all(isinstance(item, str) and len(item) == 64 for item in markers):
            markers = []
    except (OSError, ValueError, RecursionError):
        markers = []
    if marker in markers:
        return
    try:
        image = _write_index(library, checkpoint)
    except IndexTooLarge:
        checkpoint()
        save_private_json(path, [*markers[-31:], marker])
        return
    packed = _pack_vectors(library, checkpoint)
    context = library.context()
    context["file_name"] = context["file_url"] = None
    manifest = json.dumps({
        "format": FORMAT, "source_size": source_size, "vector_bytes": len(packed), "context": context,
        "segments": [(part.offset, part.length, part.digest.hex()) for part in segments],
    }, ensure_ascii=False, separators=(",", ":")).encode()
    if len(manifest) > MAX_CONTEXT_BYTES:
        return
    with tempfile.TemporaryDirectory(dir=root, prefix=".build-") as temporary:
        size = len(image) + len(packed)
        header = len(manifest).to_bytes(4, "big")
        tag = hmac.new(key, DOMAIN + header + manifest, "sha256")
        entry = Path(temporary) / "projection"
        target = root / (library.ref + ".query")
        with open(entry, "xb", opener=_private_opener) as output:
            output.write(bytes(32) + header + manifest)
            for data in (memoryview(image), memoryview(packed)):
                for offset in range(0, len(data), 1024 * 1024):
                    checkpoint()
                    chunk = data[offset:offset + 1024 * 1024]
                    tag.update(chunk)
                    output.write(chunk)
            output.seek(0)
            output.write(tag.digest())
        checkpoint()
        if _prune(root, target, size + 36 + len(manifest)):
            entry.replace(target)
            save_private_json(root / "latest.json", {"ref": library.ref, "size": source_size})


def _private_opener(path, flags):
    return os.open(path, flags, 0o600)


def _pack_vectors(library, checkpoint):
    index = library.local_vectors
    if index is None or sys.byteorder != "little":
        return b""
    width = VECTOR_HEADER.size + index.dimensions * 4
    if len(index.chunks) * width > MAX_VECTOR_BYTES:
        return b""
    positions = {sid: pos for pos, sid in enumerate(library.sections)}
    packed = bytearray()
    for i, (sid, vector, inverse) in enumerate(index.chunks):
        if i % 128 == 0:
            checkpoint()
        packed.extend(VECTOR_HEADER.pack(positions[sid], inverse))
        packed.extend(memoryview(vector).cast("B"))
    return packed


class IndexTooLarge(Exception):
    """Only a deterministic overflow of the in-memory SQLite page budget."""


def _write_index(library, checkpoint):
    db = sqlite3.connect(":memory:")
    try:
        db.executescript(f"""
            PRAGMA page_size={PAGE_BYTES};
            PRAGMA max_page_count={MAX_DB_BYTES // PAGE_BYTES};
            PRAGMA journal_mode=OFF;
            PRAGMA temp_store=MEMORY;
            CREATE TABLE section(
                position INTEGER PRIMARY KEY, sid TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
                document_title TEXT NOT NULL, document_id TEXT, body TEXT NOT NULL,
                indexed_title TEXT NOT NULL, indexed_body TEXT, text_length INTEGER NOT NULL,
                binding_count INTEGER NOT NULL
            );
            CREATE INDEX facts ON section(position, sid, text_length);
            CREATE TABLE posting(
                token TEXT PRIMARY KEY, entries BLOB NOT NULL
            ) WITHOUT ROWID;
        """)
        postings = {}
        with db:
            for position, (sid, section) in enumerate(library.sections.items()):
                checkpoint()
                db.execute("INSERT INTO section VALUES (?,?,?,?,?,?,?,?,?,?)", (
                    position, sid, section.title, section.document_title, section.document_id, section.content,
                    section.indexed_title, None if section.content == section.indexed_text else section.indexed_text,
                    len(section.indexed_text),
                    len(library.section_bindings.get(sid, ())),
                ))
                # Never sign counts loaded from the legacy, unkeyed term cache.
                counts = (Counter(terms(section.indexed_title + " " + section.indexed_text))
                          if library.reused_counts else section.counts)
                for token, count in counts.items():
                    if token not in postings:
                        postings[token] = bytearray()
                    frequency = -count if token in section.indexed_title else count
                    postings[token].extend(POSTING.pack(position, frequency))
            for i, token in enumerate(sorted(postings)):
                if i % 256 == 0:
                    checkpoint()
                db.execute("INSERT INTO posting VALUES (?,?)", (token, postings.pop(token)))
        return db.serialize()
    except sqlite3.Error as error:
        # No main, temp or journal files here. Errors publishing the entry on
        # disk are handled separately and must never suppress a later retry.
        if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
            raise IndexTooLarge from error
        raise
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
    def __init__(self, db, context, segments, packed):
        self.db = db
        self.context_data = context
        self.segments = segments
        self.ref = context["library_ref"]
        self.packed = packed
        self._vectors = None

    def close(self):
        self.db.close()

    @cached_property
    def section_facts(self):
        return {position: (sid, length) for position, sid, length in self.db.execute(
            "SELECT position, sid, text_length FROM section INDEXED BY facts",
        )}

    def local_index(self, checkpoint):
        from .library_vectors import LibraryVectors

        info = self.context_data["local_vector_index"]
        if not info:
            return None
        if self._vectors is None:
            width = VECTOR_HEADER.size + info["dimensions"] * 4
            data = memoryview(self.packed)
            if sys.byteorder != "little" or len(data) != width * info["indexed_chunks"]:
                raise ProjectionFallback
            chunks = []
            for offset in range(0, len(data), width):
                if len(chunks) % 128 == 0:
                    checkpoint()
                pos, inverse = VECTOR_HEADER.unpack_from(data, offset)
                values = data[offset + VECTOR_HEADER.size:offset + width].cast("f")
                chunks.append((self.section_facts[pos][0], values, inverse))
            self._vectors = LibraryVectors(info["model"], info["dimensions"], chunks)
        return self._vectors

    def _postings(self, token):
        row = self.db.execute("SELECT entries FROM posting WHERE token=?", (token,)).fetchone()
        return row[0] if row else b""

    def heading_counts(self, phrases):
        groups = {}
        for phrase in phrases:
            groups.setdefault(phrase[:2], []).append(phrase)
        counts = Counter()
        for prefix, group in groups.items():
            # The stored title also includes the document name. Count only
            # distinct normalized section headings, just as the full reader does.
            headings = {normalized(self.db.execute(
                "SELECT title FROM section WHERE position=?", (pos,),
            ).fetchone()[0]) for pos, freq in POSTING.iter_unpack(self._postings(prefix)) if freq < 0}
            for title in headings:
                counts.update(phrase for phrase in group if phrase in title)
        return counts

    def _exact(self, query, seed, checkpoint):
        if seed is None:
            # Single characters, ASCII substrings and punctuation need a full scan.
            return {
                pos: (title, body) for pos, title, body in self.db.execute(
                    "SELECT position, instr(indexed_title,:q), instr(coalesce(indexed_body,body),:q) FROM section "
                    "WHERE instr(indexed_title,:q) OR instr(coalesce(indexed_body,body),:q)", {"q": query},
                )
            }
        matches = {}
        for i, (pos, _) in enumerate(POSTING.iter_unpack(seed)):
            if i % 256 == 0:
                checkpoint()
            title, body = self.db.execute(
                "SELECT indexed_title, coalesce(indexed_body,body) FROM section WHERE position=?", (pos,),
            ).fetchone()
            in_title, in_body = query in title, query in body
            if in_title or in_body:
                matches[pos] = in_title, in_body
        return matches

    def search_candidates(self, query, limit, *, semantic=(), eligible=None, checkpoint):
        query = normalized(query).strip()
        if not query:
            return []
        query_terms = set(terms(query))
        if len(query_terms) > 32:
            raise ProjectionFallback
        postings = {}
        seed = None
        # Every exact match must contain each contiguous CJK bigram. Use
        # the rarest one only to narrow substring checks, never lexical scores.
        for token in query_terms:
            checkpoint()
            entries = self._postings(token)
            if len(token) == 2 and CJK_TERMS.fullmatch(token) and (seed is None or len(entries) < len(seed)):
                seed = entries
            for position, frequency in POSTING.iter_unpack(entries):
                postings.setdefault(position, []).append((abs(frequency), frequency < 0))
        exact = self._exact(query, seed, checkpoint)
        facts = self.section_facts
        ranked = []
        for index, pos in enumerate(postings.keys() | exact.keys()):
            if index % 256 == 0:
                checkpoint()
            sid, length = facts[pos]
            score = keyword_score(postings.get(pos, ()), length, *exact.get(pos, (False, False)))
            if score:
                ranked.append((-score, sid))
        lexical = tuple(sid for _, sid in nsmallest(max(30, limit * 2), ranked))
        return fuse_candidates(lexical, semantic, limit)

    def _section(self, sid):
        row = self.db.execute(
            "SELECT title, document_title, document_id, body, binding_count FROM section WHERE sid=?", (sid,),
        ).fetchone()
        if not row:
            raise ProjectionFallback
        title, document_title, document_id, body, bindings = row
        return body, bindings, {
            "section_id": sid, "title": title, "document_title": document_title,
            **({"document_revision_id": document_id} if document_id else {}),
            "file_url": self.file_url + "#" + urlencode({"section": sid}),
        }

    def search_result(self, sid, query, match):
        body, bindings, reference = self._section(sid)
        start = quote_start(body, frozenset(terms(normalized(query))))
        return {**reference, "excerpt": body[start:start + 480].rstrip(), "quote_start": start,
                "binding_count": bindings, "match": match}

    def read(self, sid, offset, max_chars):
        body, bindings, reference = self._section(sid)
        if offset > len(body):
            raise ProjectionFallback
        end = min(offset + max_chars, len(body))
        return {**reference, "offset": offset, "next_offset": end if end < len(body) else None,
                "content": body[offset:end], "binding_count": bindings}


class ProjectionFallback(Exception):
    """Defer to the SDK and full library for operations outside this projection."""
