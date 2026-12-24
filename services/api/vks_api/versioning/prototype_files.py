"""Exact file inventories belonging to immutable prototype artifacts."""

from __future__ import annotations

import hashlib
import mimetypes
import posixpath
import re
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from io import BytesIO
from threading import Lock
from urllib.parse import unquote, urlsplit


from .. import material_site
from ..object_store import CorruptObject
from .state_tree import StateTree

MANIFEST_FIELD = "vks_prototype_files"
RUNTIME_FIELD = "vks_prototype_runtime_recipe"
RUNTIME_CACHE_BYTES = 32 * 1024 * 1024
RENDERERS = {"vks.site.v1": material_site.site_html}
FORMAT = "vks.prototype-files.v1"
CSS_URLS = re.compile(r"""url\(\s*['"]?([^'")]+)|@import\s*['"]([^'"]+)""", re.IGNORECASE)


def _file_role(media):
    return {
        "text/html": "page",
        "text/css": "stylesheet",
        "text/javascript": "script",
        "application/javascript": "script",
    }.get(media, "resource")


def _urls(role, raw):
    from bs4 import BeautifulSoup

    if role == "stylesheet":
        return [left or right for left, right in CSS_URLS.findall(raw.decode("utf-8-sig", errors="replace"))]
    if role != "page":
        return []
    html = BeautifulSoup(raw.decode("utf-8-sig", errors="replace"), "html.parser")
    references = [
        node.get(name) for node in html.select("[src], [href], [poster]") for name in ("src", "href", "poster")
    ]
    for style in html.select("style, [style]"):
        css = style.get("style", "") + (style.get_text() if style.name == "style" else "")
        references.extend(left or right for left, right in CSS_URLS.findall(css))
    return [link for link in references if link]


def _dependencies(path, role, raw, known_paths, namespace=""):
    found = set()
    external = False
    for raw_link in _urls(role, raw):
        try:
            link = urlsplit(raw_link.strip())
        except ValueError:
            continue
        if link.scheme or link.netloc:
            external = external or link.scheme in {"http", "https"} or bool(link.netloc)
            continue
        if not link.path:
            continue
        relative = unquote(link.path)
        target = posixpath.normpath(
            namespace + relative.lstrip("/")
            if relative.startswith("/")
            else posixpath.join(posixpath.dirname(path), relative)
        )
        if target in known_paths and target != path:
            found.add(target)
    return sorted(found), external


@contextmanager
def prepare_files(store, parsed, previous=None):
    """Stage changed payloads and inventory data on the instance volume."""
    entry = parsed["entry"]
    files = parsed["prototype_files"]
    embedded = parsed["embedded_prototype"]
    namespace = entry + "!/"
    outer_paths = {path.casefold() for path, _ in files}
    while embedded and any((namespace + path).casefold() in outer_paths for path, _ in embedded):
        namespace += "!/"
    inner_paths = {namespace + path for path, _ in embedded}
    files = files + [(namespace + path, raw) for path, raw in embedded]
    all_paths = {path for path, _ in files}
    previous_files = {item["path"]: item for item in previous["files"]} if previous else {}
    with ExitStack() as staging:
        records, pending, reusable = [], {}, {}
        for path, raw in sorted(files):
            key = hashlib.sha256(raw).hexdigest()
            prior = previous_files.get(path)
            unchanged = prior is not None and prior["sha256"] == key
            if unchanged:
                reusable[key] = raw
                media, role = prior["media_type"], prior["role"]
            else:
                media = mimetypes.guess_type(path)[0] or "application/octet-stream"
                role = _file_role(media)
                if key not in pending and key not in reusable:
                    pending[key] = staging.enter_context(store.prepare(BytesIO(raw), limit=len(raw)))
            if unchanged and all_paths == previous_files.keys():
                dependencies, external = prior["dependencies"], prior["has_external_links"]
            else:
                dependencies, external = _dependencies(
                    path, role, raw, all_paths, namespace if path in inner_paths else ""
                )
            records.append(
                {
                    "path": path,
                    "sha256": key,
                    "size_bytes": len(raw),
                    "media_type": media,
                    "role": role,
                    "dependencies": dependencies,
                    "has_external_links": external,
                }
            )
        manifest = {
            "schema": FORMAT,
            "layout": parsed["format"],
            "entry": entry,
            "files": records,
            "unresolved_assets": parsed["unresolved_prototype_assets"],
        }
        if parsed["format"] == "static-site":
            manifest["renderer"] = material_site.SITE_RENDERER
        yield manifest, pending, reusable


def install_manifest(store, session, prepared):
    from .storage import write_fence

    write_fence(session)
    manifest, pending, reusable = prepared
    for item in pending.values():
        store.install(session, item)
    for key in reusable.keys() - pending.keys():
        store.put(session, reusable[key])
    return StateTree(store, session).put_record(manifest, dependencies=pending.keys() | reusable.keys())


def manifest_from_record(tree, key):
    value = tree.record(key)
    if not isinstance(value, dict) or value.get("schema") != FORMAT:
        raise CorruptObject("Invalid prototype file inventory")
    return value


def read_file(store, session, file):
    raw = store.read(file["sha256"], session=session, limit=file["size_bytes"])
    if len(raw) != file["size_bytes"]:
        raise CorruptObject("Prototype file size differs from its manifest")
    return raw


def render_manifest(store, session, manifest):
    if manifest["layout"] == "static-site":
        if manifest.get("renderer") != material_site.SITE_RENDERER:
            return None
        files = manifest["files"]
        return material_site.site_html(
            manifest["entry"],
            [(item["path"], read_file(store, session, item)) for item in files],
            media_types={item["path"]: item["media_type"] for item in files},
        )
    return read_file(store, session, next(item for item in manifest["files"] if item["path"] == manifest["entry"]))



class PrototypeRuntimeCache:
    def __init__(self):
        self.entries = OrderedDict()
        self.bytes = 0
        self.lock = Lock()

    def read(self, store, session, artifact, *, limit=None):
        key = artifact.metadata_json.get(MANIFEST_FIELD)
        if not key or artifact.object_key != key or (limit is not None and artifact.size_bytes > limit):
            raise CorruptObject("Invalid prototype runtime recipe")
        identity = (key, artifact.sha256, artifact.size_bytes)
        with self.lock:
            if identity in self.entries:
                self.entries.move_to_end(identity)
                return self.entries[identity]
        manifest = manifest_from_record(StateTree(store, session), key)
        renderer = RENDERERS.get(manifest.get("renderer"))
        if manifest["layout"] != "static-site" or renderer is None:
            raise CorruptObject("Unavailable prototype runtime renderer")
        files = manifest["files"]
        raw = renderer(
            manifest["entry"],
            [(item["path"], read_file(store, session, item)) for item in files],
            media_types={item["path"]: item["media_type"] for item in files},
        )
        if len(raw) != artifact.size_bytes or hashlib.sha256(raw).hexdigest() != artifact.sha256:
            raise CorruptObject("Generated prototype runtime does not match its retained digest")
        if len(raw) <= RUNTIME_CACHE_BYTES:
            with self.lock:
                if identity not in self.entries:
                    while self.bytes + len(raw) > RUNTIME_CACHE_BYTES:
                        _, dropped = self.entries.popitem(last=False)
                        self.bytes -= len(dropped)
                    self.entries[identity] = raw
                    self.bytes += len(raw)
        return raw
