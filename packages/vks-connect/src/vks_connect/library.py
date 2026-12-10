"""Read the inert data envelope of a local VKS read-only library."""

import base64
import gzip
import io
import json
import math
import os
import re
import stat
import threading
import unicodedata
import zlib
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from heapq import nsmallest
from pathlib import Path
from urllib.parse import urlencode
from uuid import uuid4

from .config import save_private_json
from .library_cache import MIN_SECTIONS, LibraryTermCache
from .library_integrity import matches_segments, source_segments
from .library_vectors import LibraryVectors
from .local_embeddings import DIMENSIONS, MODEL, PROFILE
from .sidebar import IMAGE_MAX_BYTES, RASTER_TYPES

# Python 3.12 reports creation time in st_ctime_ns on Windows.
CTIME_TRACKS_CHANGES = os.name != "nt"
MAX_FILE_BYTES = 128 * 1024 * 1024
MAX_DATA_BYTES = 256 * 1024 * 1024
READ_CHUNK_BYTES = 1024 * 1024
PAYLOAD = re.compile(
    rb'<script\s+id="vks-payload"\s+type="application/octet-stream"\s+'
    rb'data-encoding="gzip-base64"\s*>\s*([A-Za-z0-9+/=]+)\s*</script>'
)
SHA256 = re.compile(r"[a-f0-9]{64}")
IDENTITY = re.compile(r"[a-zA-Z0-9_.:-]{1,96}")
ASCII_TERMS = re.compile(r"[a-z0-9_]+")
CJK_TERMS = re.compile(r"[\u3400-\u9fff]+")
MARKDOWN_MARKER = re.compile(r"#{1,6}\s|`{3,}|~{3,}")


class LibraryError(ValueError):
    def __init__(self, message, code="VKS_LIBRARY_INVALID"):
        super().__init__(message)
        self.code = code


def normalized(value):
    return unicodedata.normalize("NFKC", value).casefold()


def terms(value):
    yield from ASCII_TERMS.findall(value)
    for run in CJK_TERMS.findall(value):
        if len(run) == 1:
            yield run
        else:
            yield from (run[i : i + 2] for i in range(len(run) - 1))


def string(row, key, maximum):
    value = row[key]
    if not isinstance(value, str) or len(value) > maximum:
        raise ValueError(key)
    return value


def identity(row, key="id"):
    value = string(row, key, 96)
    if not IDENTITY.fullmatch(value):
        raise ValueError(key)
    return value


def items(row, key, maximum):
    value = row[key]
    if not isinstance(value, list) or len(value) > maximum:
        raise ValueError(key)
    return value


@dataclass
class Section:
    title: str
    document_title: str
    content: str
    images: dict
    indexed_title: str
    indexed_text: str
    counts: dict[str, int]
    document_id: str | None
    start_line: int | None = None


@dataclass
class Document:
    title: str
    markdown: str | None
    partial: bool
    section_ids: list[str]
    path: str


class Library:
    def __init__(self, path, digest, payload, *, segments=(), cache_root=None, checkpoint=lambda: None):
        if payload["schema_version"] not in (1, 2):
            raise ValueError("schema_version")
        self.path = path
        self.ref = digest
        self.segments = segments
        project, snapshot = payload["project"], payload["snapshot"]
        self.project_id = identity(project)
        self.project_name = string(project, "name", 2000)
        self.snapshot_id = identity(snapshot)
        self.version = string(snapshot, "name", 160)
        self.manifest = string(snapshot, "sha256", 64)
        self.state_root = None
        if payload["schema_version"] == 2:
            root_hash = string(snapshot, "root_hash", 64)
            if snapshot.get("storage_format") != "state_root" or not SHA256.fullmatch(root_hash):
                raise ValueError("state root")
            self.state_root = root_hash
        if not self.project_name or not self.version or not SHA256.fullmatch(self.manifest):
            raise ValueError("snapshot")
        self.sections, self.documents = {}, {}
        exact_documents = True
        for document in items(payload, "documents", 10000):
            checkpoint()
            title = string(document, "title", 2000)
            did = document.get("id")
            if not isinstance(did, str) or not IDENTITY.fullmatch(did) or did in self.documents:
                did = None
                exact_documents = False
            section_ids = []
            images = document.get("images", {})
            if not isinstance(images, dict):
                raise TypeError("images")
            for section in items(document, "sections", 60000):
                sid = identity(section)
                if sid in self.sections or len(self.sections) >= 60000:
                    raise ValueError("sections")
                heading = string(section, "title", 2000)
                content = string(section, "content", 2_000_000)
                start_line = section.get("start_line")
                indexed_title, indexed_text = normalized(title + " " + heading), normalized(content)
                self.sections[sid] = Section(
                    heading,
                    title,
                    content,
                    images,
                    indexed_title,
                    indexed_text,
                    {},
                    did,
                    start_line if type(start_line) is int and start_line > 0 else None,
                )
                section_ids.append(sid)
            if did is not None:
                markdown = document.get("markdown")
                self.documents[did] = Document(
                    title, markdown if isinstance(markdown, str) else None, document.get("partial") is True, section_ids,
                    document["path"] if isinstance(document.get("path"), str) else "",
                )
        self.bindings = {}
        self.section_bindings = defaultdict(list)
        for binding in items(payload, "bindings", 60000):
            bid = identity(binding)
            references = items(binding, "section_ids", 1000)
            if bid in self.bindings or not all(isinstance(sid, str) and sid in self.sections for sid in references):
                raise ValueError("bindings")
            self.bindings[bid] = {
                "id": bid,
                "title": string(binding, "title", 2000),
                "summary": string(binding, "summary", 2_000_000),
                "section_ids": references,
            }
            for sid in references:
                self.section_bindings[sid].append(bid)
        self.vectors = LibraryVectors.read(payload.get("rag"), self.sections, checkpoint=checkpoint)
        plan = payload.get("chatgpt_plan")
        eligible = plan.get("section_ids") if isinstance(plan, dict) else None
        self.plan_sections = frozenset(
            sid for sid in eligible if isinstance(sid, str) and sid in self.sections
        ) if isinstance(eligible, list) else frozenset()
        local = payload.get("local_rag")
        self.local_vectors = None
        if isinstance(local, dict) and (local.get("profile"), local.get("model"), local.get("dimensions")) == (
            PROFILE, MODEL, DIMENSIONS
        ):
            self.local_vectors = LibraryVectors.read(local, self.sections, checkpoint=checkpoint)
        from .library_references import ReferenceIndex

        self.references = ReferenceIndex(self, payload, exact_documents=exact_documents,
                                         cache_root=cache_root, checkpoint=checkpoint)
        from .library_workbench import LibraryWorkbench

        self.workbench = LibraryWorkbench(self, payload)
        self._graphs = None
        self._graph_lock = threading.Lock()
        self._lexical = None
        self._lexical_lock = threading.Lock()
        self._cached_quote_start = lru_cache(maxsize=512)(self._quote_start)
        cache = (
            LibraryTermCache(cache_root, digest, payload["schema_version"])
            if cache_root is not None and len(self.sections) >= MIN_SECTIONS else None
        )
        counts = cache.load(list(self.sections)) if cache is not None else None
        for index, (sid, section) in enumerate(self.sections.items()):
            if index % 128 == 0:
                checkpoint()
            section.counts = counts[sid] if counts is not None else Counter(
                terms(section.indexed_title + " " + section.indexed_text),
            )
        if cache is not None and counts is None:
            checkpoint()
            cache.save(self.sections, checkpoint=checkpoint)
        self.graph_payload = {key: payload[key] for key in (
            "business_graphs", "graph_evidence_sections",
        ) if key in payload}
        capabilities = payload.get("capabilities")
        if isinstance(capabilities, dict) and "business_graphs_version" in capabilities:
            self.graph_payload["business_graphs_version"] = capabilities["business_graphs_version"]

    @property
    def graphs(self):
        from .library_graphs import LibraryGraphs

        with self._graph_lock:
            if self._graphs is None:
                self._graphs = LibraryGraphs(self, self.graph_payload)
            return self._graphs

    def scope(self):
        return {
            "library_ref": self.ref, "project_id": self.project_id,
            "snapshot_id": self.snapshot_id, "manifest_sha256": self.manifest,
        }

    def context(self):
        return {
            "library_ref": self.ref,
            "project_id": self.project_id,
            "project_name": self.project_name,
            "snapshot_id": self.snapshot_id,
            "version": self.version,
            "manifest_sha256": self.manifest,
            **({"storage_format": "state_root", "root_hash": self.state_root} if self.state_root else {}),
            "file_name": self.path.name,
            "file_url": self.url(),
            "section_count": len(self.sections),
            "binding_count": len(self.bindings),
            "can_analyze": bool(self.plan_sections),
            "vector_index": self.vectors.info() if self.vectors else None,
            "local_vector_index": self.local_vectors.info() if self.local_vectors else None,
            "capabilities": {**self.references.capabilities(), **self.workbench.capabilities(),
                             **self.graphs.capabilities()},
        }

    def section(self, section_id):
        if section_id not in self.sections:
            raise LibraryError("成品库未包含该章节。", "VKS_LIBRARY_SECTION_MISSING")
        return self.sections[section_id]

    def url(self, section_id=None, *, document_revision_id=None, reference_id=None):
        if document_revision_id is not None:
            if section_id is not None:
                raise LibraryError("文档和章节只能选择一项。", "VKS_INVALID_INPUT")
            if document_revision_id not in self.documents:
                raise LibraryError("成品库未包含该文档。", "VKS_TARGET_UNAVAILABLE")
            params = {"doc": document_revision_id}
            if reference_id is not None:
                params["embed"] = reference_id
            return self.path.as_uri() + "#" + urlencode(params)
        if section_id is None:
            return self.path.as_uri()
        self.section(section_id)
        return self.path.as_uri() + "#" + urlencode({"section": section_id})

    def reference(self, sid):
        section = self.sections[sid]
        return {
            "section_id": sid,
            "title": section.title,
            "document_title": section.document_title,
            **({"document_revision_id": section.document_id} if section.document_id else {}),
            "file_url": self.url(sid),
        }

    def search(self, query, limit, vector=None, *, index=None, eligible=None):
        if not normalized(query).strip():
            return []
        index = self.vectors if index is None else index
        semantic = index.rank(vector, max(30, limit * 2), eligible=eligible) if vector is not None and index else ()
        ranked = self.search_candidates(query, limit, semantic=semantic, eligible=eligible)
        return [self.search_result(sid, query, match) for sid, match in ranked]

    def search_candidates(self, query, limit, *, semantic=(), eligible=None, checkpoint=lambda: None):
        query = normalized(query).strip()
        if not query:
            return []
        query_terms = set(terms(query))
        candidates = max(30, limit * 2)
        broad_search = len(self.sections) >= 64 and len(query_terms) <= 32 and (eligible is None or len(eligible) >= 64)
        index = None
        if broad_search:
            from .library_lexical import LexicalCandidates

            with self._lexical_lock:
                if self._lexical is None:
                    self._lexical = LexicalCandidates(self.sections)
                index = self._lexical
        key = (query, candidates) if index is not None and eligible is None and candidates <= 200 else None
        lexical = index.cached_ranking(key) if key else None
        if lexical is None:
            if index is not None:
                positions = index.select(self.sections, query, query_terms, eligible, checkpoint)
            else:
                positions = (sid for sid in self.sections if eligible is None or sid in eligible)
            scored = []
            for position, sid in enumerate(positions):
                if position % 256 == 0:
                    checkpoint()
                section = self.sections[sid]
                length_weight = 1 + len(section.indexed_text) / 2400
                score = sum(
                    (1 + math.log(count)) / length_weight + (4 if term in section.indexed_title else 0)
                    for term in query_terms if (count := section.counts.get(term, 0))
                )
                if query in section.indexed_title:
                    score += 20
                if query in section.indexed_text:
                    score += 4
                if score:
                    scored.append((-score, sid))
            lexical = tuple(sid for _, sid in nsmallest(candidates, scored))
            if key:
                index.remember_ranking(key, lexical)
        ranking = lexical
        if semantic:
            fusion = defaultdict(float)
            for matches in (lexical, semantic):
                for rank, sid in enumerate(matches, 1):
                    fusion[sid] += 1 / (60 + rank)
            ranking = sorted(fusion, key=lambda sid: (-fusion[sid], sid))
        return [(sid, "hybrid" if sid in semantic and sid in lexical else "semantic" if sid in semantic else "keyword")
                for sid in ranking[:limit]]

    def search_result(self, sid, query, match):
        content = self.sections[sid].content
        query_terms = frozenset(terms(normalized(query)))
        find_start = self._cached_quote_start if len(query) <= 256 and len(query_terms) <= 32 else self._quote_start
        start = find_start(sid, query_terms)
        return {**self.reference(sid), "excerpt": content[start:start + 480].rstrip(), "quote_start": start,
                "binding_count": len(self.section_bindings.get(sid, ())), "match": match}

    def _quote_start(self, sid, query_terms):
        content = self.sections[sid].content
        best_score = (-1, False)
        perfect = (len(query_terms), True)
        start = offset = 0
        for raw in content.splitlines(keepends=True):
            line = raw.rstrip("\r\n")
            stripped = line.lstrip()
            if stripped and not MARKDOWN_MARKER.match(stripped):
                for left in range(0, len(line), 360):
                    part = line[left:left + 480]
                    score = (len(query_terms.intersection(terms(normalized(part)))), len(part) >= 24)
                    if score > best_score:
                        best_score, start = score, offset + left
                    if score == perfect or left + 480 >= len(line):
                        break
            if best_score == perfect:
                break
            offset += len(raw)
        return start

    def read(self, section_id, offset, max_chars):
        content = self.section(section_id).content
        if offset > len(content):
            raise LibraryError("章节续读位置超出范围。", "VKS_LIBRARY_INVALID_INPUT")
        end = min(offset + max_chars, len(content))
        return {
            **self.reference(section_id),
            "offset": offset,
            "next_offset": end if end < len(content) else None,
            "content": content[offset:end],
            "binding_count": len(self.section_bindings.get(section_id, ())),
        }

    def associations(self, section_id, offset, limit):
        self.section(section_id)
        ids = self.section_bindings.get(section_id, ())
        end = min(offset + limit, len(ids))
        return {
            "offset": offset,
            "next_offset": end if end < len(ids) else None,
            "bindings": [
                {
                    "id": bid,
                    "title": self.bindings[bid]["title"],
                    "summary": self.bindings[bid]["summary"][:2400],
                    "sections": [self.reference(sid) for sid in self.bindings[bid]["section_ids"][:12]],
                }
                for bid in ids[offset:end]
            ],
        }

    def image(self, section_id, path):
        value = self.section(section_id).images.get(path)
        if isinstance(value, str) and len(value) <= 4 * ((IMAGE_MAX_BYTES + 2) // 3) + 64:
            prefix, _, data = value.partition(",")
            media = prefix.removeprefix("data:").removesuffix(";base64")
            if prefix == f"data:{media};base64" and media in RASTER_TYPES:
                try:
                    raw = base64.b64decode(data, validate=True)
                    if 0 < len(raw) <= IMAGE_MAX_BYTES:
                        return media, data
                except ValueError:
                    pass
        raise LibraryError("成品库未包含可预览的图片。", "VKS_LIBRARY_IMAGE_MISSING")


def file_signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def library_errors():
    try:
        yield
    except LibraryError:
        raise
    except gzip.BadGzipFile:
        raise LibraryError("成品库内容损坏，请重新选择。") from None
    except OSError:
        raise LibraryError("无法读取成品库文件，请检查本机路径或重新选择。", "VKS_LIBRARY_UNAVAILABLE") from None
    except (ValueError, TypeError, KeyError, EOFError, RecursionError, OverflowError, zlib.error):
        raise LibraryError("请选择有效的 VKS 只读成品库 HTML。") from None


def read_source(path, *, checkpoint=None):
    path = path.expanduser().resolve(strict=True)
    if path.suffix.lower() not in {".html", ".htm"} or not path.is_file():
        raise ValueError("path")
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_FILE_BYTES:
            raise ValueError("size")
        if checkpoint is None:
            raw = stream.read(before.st_size + 1)
        else:
            checkpoint()
            raw = bytearray(before.st_size)
            view = memoryview(raw)
            for offset in range(0, len(view), READ_CHUNK_BYTES):
                checkpoint()
                chunk = view[offset : offset + READ_CHUNK_BYTES]
                if stream.readinto(chunk) != len(chunk):
                    raise ValueError("changed")
            if stream.read(1):
                raise ValueError("changed")
        signature = file_signature(os.fstat(stream.fileno()))
    if signature != file_signature(before) or len(raw) != before.st_size:
        raise ValueError("changed")
    return path, raw, signature


def read_envelope(path):
    with library_errors():
        path, raw, signature = read_source(path)
        span, payload = decode_envelope(raw)
        return path, raw, span, payload, signature


def decode_envelope(raw, *, checkpoint=lambda: None):
    matches = PAYLOAD.finditer(raw)
    first = next(matches, None)
    if first is None or next(matches, None) is not None:
        raise ValueError("envelope")
    checkpoint()
    archive = base64.b64decode(first[1], validate=True)
    checkpoint()
    with gzip.GzipFile(fileobj=io.BytesIO(archive)) as data:
        decoded = data.read(MAX_DATA_BYTES + 1)
    if len(decoded) > MAX_DATA_BYTES:
        raise ValueError("size")
    checkpoint()
    return first.span(1), json.loads(decoded)


def read_library(path, *, previous=None, cache_root=None, checkpoint=lambda: None):
    with library_errors():
        path, raw, signature = read_source(path, checkpoint=checkpoint)
        digest = sha256(raw).hexdigest()
        checkpoint()
        if previous is not None and previous.path == path and previous.ref == digest:
            return previous, signature
        _, payload = decode_envelope(raw, checkpoint=checkpoint)
        segments = source_segments(raw, checkpoint) if must_hash(signature) else ()
        return Library(path, digest, payload, segments=segments, cache_root=cache_root, checkpoint=checkpoint), signature


@dataclass(frozen=True)
class LibraryRead:
    library: Library
    selection: tuple[Path, str | None]
    signature: tuple[int, ...]


def must_hash(signature):
    # Sync software can preserve mtime. On coarse clocks and platforms where
    # ctime means creation time, only the bytes establish identity.
    return not CTIME_TRACKS_CHANGES or any(stamp % 1_000_000 == 0 for stamp in signature[-2:])


def verify_digest(path, expected_signature, checkpoint):
    digest = sha256()
    buffer = memoryview(bytearray(READ_CHUNK_BYTES))
    with path.open("rb") as stream:
        if file_signature(os.fstat(stream.fileno())) != expected_signature:
            return None
        remaining = expected_signature[2]
        while remaining:
            checkpoint()
            count = stream.readinto(buffer[:min(remaining, len(buffer))])
            if not count:
                return None
            digest.update(buffer[:count])
            remaining -= count
        if (stream.read(1) or file_signature(os.fstat(stream.fileno())) != expected_signature
                or file_signature(path.stat()) != expected_signature):
            return None
    return digest.hexdigest()


def matches_source(library, path, signature, checkpoint):
    if library.segments:
        return matches_segments(path, signature, library.segments, file_signature, checkpoint)
    return verify_digest(path, signature, checkpoint) == library.ref


def changed_library():
    return LibraryError("成品库已切换，请重新获取版本并搜索。", "VKS_LIBRARY_CHANGED")


class LibraryStore:
    def __init__(self, preference_path):
        self.preference_path = preference_path
        self.cache_root = (
            preference_path.parent / "library-cache" if os.getenv("VKS_CONNECT_LIBRARY_CACHE") == "on" else None
        )
        self.lock = threading.Lock()
        self.build_lock = threading.Lock()
        self.cached = None

    def select(self, path, *, checkpoint=lambda: None):
        library, signature = read_library(Path(path), cache_root=self.cache_root, checkpoint=checkpoint)
        with self.lock:
            checkpoint()
            save_private_json(self.preference_path, {
                "path": str(library.path), "selection_generation": uuid4().hex,
            })
            self.cached = (library, signature)
        return library

    def selection(self):
        try:
            with self.preference_path.open(encoding="utf-8") as stream:
                picked = json.loads(stream.read(32768))
            return Path(picked["path"]), picked.get("selection_generation")
        except FileNotFoundError:
            raise LibraryError("请选择本机 VKS 成品库。", "VKS_LIBRARY_UNAVAILABLE") from None
        except (ValueError, TypeError, KeyError, OSError):
            raise LibraryError("成品库路径不可用，请重新选择。", "VKS_LIBRARY_UNAVAILABLE") from None

    def checkpoint(self, request):
        if self.selection() != request.selection:
            raise changed_library()

    def begin(self, expected_ref=None, *, checkpoint=lambda: None):
        selection = self.selection()
        path, _ = selection
        with library_errors():
            signature = file_signature(path.stat())
            with self.lock:
                cached = self.cached
            if (cached is not None and cached[0].path == path and cached[1] == signature
                    and (not must_hash(signature) or matches_source(cached[0], path, signature, checkpoint))):
                library = cached[0]
            else:
                # I/O and hashing are independent of parsing. Only the parser
                # holds the build lock, so selection can progress concurrently.
                path, raw, signature = read_source(path, checkpoint=checkpoint)
                digest = sha256(raw).hexdigest()
                # A cancelled concurrent reader must not wait for another reader's parser.
                while not self.build_lock.acquire(timeout=0.05):
                    checkpoint()
                try:
                    checkpoint()
                    with self.lock:
                        cached = self.cached
                    if cached is not None and cached[0].path == path and cached[0].ref == digest:
                        library = cached[0]
                    else:
                        _, payload = decode_envelope(raw, checkpoint=checkpoint)
                        segments = source_segments(raw, checkpoint) if must_hash(signature) else ()
                        library = Library(path, digest, payload, segments=segments, cache_root=self.cache_root,
                                          checkpoint=checkpoint)
                    with self.lock:
                        checkpoint()
                        if self.selection() != selection:
                            raise changed_library()
                        if file_signature(path.stat()) != signature:
                            raise changed_library()
                        self.cached = (library, signature)
                finally:
                    self.build_lock.release()
        request = LibraryRead(library, selection, signature)
        self.checkpoint(request)
        if expected_ref is not None and library.ref != expected_ref:
            raise changed_library()
        return request

    def finish(self, request, *, checkpoint=lambda: None):
        self.checkpoint(request)
        with library_errors():
            path, _ = request.selection
            signature = file_signature(path.stat())
            if signature == request.signature and (
                not must_hash(signature) or matches_source(request.library, path, signature, checkpoint)
            ):
                self.checkpoint(request)
                return
        # A changed file still goes through normal validation so invalid sources
        # and valid replacements keep their existing distinct error codes.
        checked = self.begin(request.library.ref, checkpoint=checkpoint)
        if checked.selection != request.selection:
            raise changed_library()

    def current(self, expected_ref=None):
        return self.begin(expected_ref).library
