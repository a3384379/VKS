"""Read the first-level sidebar of a selected charge prototype as data."""

import gzip
import re
import zlib
from collections import OrderedDict
from functools import cache
from hashlib import sha256
from html.parser import HTMLParser
from io import BytesIO
from threading import Lock

from packages.analyzers.offline_prototype import PROTOTYPE, _base64, _inflate, _scripts
from packages.analyzers.vks_ingest import MAX_FILE_BYTES, _json, safe_path

from .models import Artifact
from .prototype_previews import _checked_object
from .service import DomainError

_BOOTSTRAP_MARKER = "(async function boot(portalResources, childBootstrap)"
_BOOTSTRAP = re.compile(
    r"\s*" + re.escape(_BOOTSTRAP_MARKER)
    + r'\s*\{.{0,16384}?\}\s*\)\s*\(\s*(\{[^{}]{1,4096}\})\s*,\s*"function\(page, assets\)',
    re.DOTALL,
)
_GROUPS = re.compile(r"\s*window\.PROTOTYPE_ROUTE_GROUPS\s*=\s*(.*?)\s*;\s*", re.DOTALL)
_SCRIPT_LIMIT = 256 * 1024
_MENU_LIMIT = 512
_CACHE_LOCK = Lock()
_POSITION_CACHE = OrderedDict()


class _PortalBootstrap(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.inert_depth = 0
        self.inline_script = False
        self.indexes = []

    def handle_starttag(self, tag, attrs):
        if tag in ("template", "noscript"):
            self.inert_depth += 1
        if tag == "script":
            self.inline_script = not self.inert_depth and not attrs

    def handle_endtag(self, tag):
        if tag in ("template", "noscript") and self.inert_depth:
            self.inert_depth -= 1
        if tag == "script":
            self.inline_script = False

    def handle_data(self, data):
        if self.inline_script and (match := _BOOTSTRAP.match(data)):
            self.indexes.append(match[1])


def _bootstrap_scripts(index):
    javascript = index.get("js")
    if (
        set(index) != {"css", "js"} or not isinstance(index["css"], list)
        or not isinstance(javascript, list) or not 1 <= len(javascript) <= 16
        or any(type(i) is not int or not 0 <= i < 4999 for i in javascript)
        or len(set(javascript)) != len(javascript)
    ):
        return {}
    return {f"prototypePackResource-{i}": i for i in javascript}


def _resource_script(meta, data):
    if not isinstance(meta, dict) or meta.get("type") != "text/javascript" or type(meta.get("gzip")) is not bool:
        return ""
    encoded = _base64(data, _SCRIPT_LIMIT)
    if meta["gzip"]:
        with gzip.GzipFile(fileobj=BytesIO(encoded)) as source:
            encoded = source.read(_SCRIPT_LIMIT + 1)
    return encoded.decode("utf-8-sig") if len(encoded) <= _SCRIPT_LIMIT else ""


def _positions(groups, routes, pages):
    positions = {}
    ambiguous = set()
    leaf_count = 0
    for order, group in enumerate(groups):
        if not isinstance(group, list) or len(group) != 2:
            return {}
        name, children = group
        if not isinstance(name, str) or not isinstance(children, list):
            return {}
        label = name.strip()
        if not 1 <= len(label) <= 200 or not label.isprintable():
            return {}
        leaf_count += len(children)
        if leaf_count > _MENU_LIMIT:
            return {}
        for menu_order, leaf in enumerate(children):
            if not isinstance(leaf, list) or len(leaf) != 4:
                continue
            _, _, path, alias = leaf
            if not isinstance(path, str) or not isinstance(alias, str) or routes.get(alias) != path:
                continue
            if not path.isprintable() or safe_path(path) != path or path not in pages:
                continue
            route = "/" + path
            if route in positions:
                ambiguous.add(route)
            positions[route] = (label, order, menu_order)
    return {route: position for route, position in positions.items() if route not in ambiguous}


def read_menu_positions(raw):
    """Return physical iframe routes proven by the declared portal sidebar and route map."""
    if _BOOTSTRAP_MARKER.encode() not in raw:
        return {}
    try:
        parser = _PortalBootstrap()
        # Preserve parser state while avoiding a wide Unicode copy of all packed assets.
        start = 0
        for match in re.finditer(br"</script\s*>", raw, re.I):
            if match.end() - start >= 262144:
                parser.feed(raw[start:match.end()].decode("utf-8" if start else "utf-8-sig"))
                start = match.end()
        parser.feed(raw[start:].decode("utf-8" if start else "utf-8-sig"))
        parser.close()
        if len(parser.indexes) != 1:
            return {}
        javascript = _bootstrap_scripts(_json(parser.indexes[0].encode()))
        if not javascript:
            return {}
        scripts = _scripts(raw, dict.fromkeys((PROTOTYPE, *javascript), "application/octet-stream"), large_scripts=[])
        packed = _json(_inflate(scripts.get(PROTOTYPE, "")))
        resources, routes, pages = (packed.get(key) for key in ("resources", "routeMap", "pages"))
        if not isinstance(resources, list) or not isinstance(routes, dict) or not isinstance(pages, dict):
            return {}
        groups = None
        for name, index in javascript.items():
            if index >= len(resources) or name not in scripts:
                continue
            script = _resource_script(resources[index], scripts[name])
            assignment = _GROUPS.fullmatch(script)
            if assignment:
                if groups is not None:
                    return {}
                groups = _json(b'{"groups":' + assignment[1].encode("utf-8") + b"}")["groups"]
        if not isinstance(groups, list) or not 1 <= len(groups) <= _MENU_LIMIT:
            return {}
        return _positions(groups, routes, pages)
    except (ValueError, RecursionError, OSError, EOFError, zlib.error):
        return {}


def _cached_positions(service, artifact):
    # The bounded cache holds positions for immutable bytes and stores no authorization state.
    key = (service.data_dir, artifact.sha256)
    with _CACHE_LOCK:
        if key not in _POSITION_CACHE:
            cache = getattr(service, "projections", None)
            positions = cache.get("prototype-menu", artifact.sha256) if cache else None
            if positions is None:
                raw = _checked_object(service, artifact, MAX_FILE_BYTES)
                positions = read_menu_positions(raw)
                if cache:
                    cache.put("prototype-menu", artifact.sha256, positions)
            else:
                # Validate immutable bytes on a disk hit without joining a
                # potentially large prototype into another in-memory copy.
                try:
                    chunks = service.objects.iter_bytes(artifact.sha256, limit=artifact.size_bytes)
                    if sum(map(len, chunks)) != artifact.size_bytes:
                        return {}
                except (OSError, ValueError):
                    return {}
                positions = {path: tuple(value) for path, value in positions.items()}
            _POSITION_CACHE[key] = positions
            if len(_POSITION_CACHE) > 8:
                _POSITION_CACHE.popitem(last=False)
        else:
            _POSITION_CACHE.move_to_end(key)
        return _POSITION_CACHE[key]


def menu_position_lookup(service, session):
    """Return a request-scoped lookup for already authorized, selected prototype pages."""

    @cache
    def selected_positions(artifact_id, digest):
        artifact = session.get(Artifact, artifact_id)
        if (
            not artifact or artifact.sha256 != digest or artifact.object_key != digest
            or not 0 < artifact.size_bytes <= MAX_FILE_BYTES
        ):
            return {}
        try:
            return _cached_positions(service, artifact)
        except DomainError:
            return {}

    def position_for(target):
        package, page = target.package, target.page
        if package["format"] != "charge-prototype" or not page or page["frame_path"] != ["actualPage"]:
            return {}
        positions = selected_positions(package["id"], package["sha256"])
        position = positions.get(page["route"])
        if position is None:
            return {}
        label, order, index = position
        package_key = package.get("package_key") or package["id"]
        key = sha256(f"{package_key}:{order}:{label}".encode()).hexdigest()[:24]
        return {"menu_group": {"key": f"prototype-menu-{key}", "label": label, "order": order}, "menu_order": index}

    return position_for
