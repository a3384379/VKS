"""Read supported offline HTML envelopes as data and emit a normal VKS bundle."""

import base64
import gzip
import re
import zlib
from hashlib import sha256
from html.parser import HTMLParser
from io import BytesIO
from pathlib import PurePosixPath
from urllib.parse import unquote_to_bytes
from zipfile import ZipFile

from .cancellation import checkpoint
from .vks_ingest import (
    MAX_BUNDLE_BYTES,
    MAX_FILE_BYTES,
    MAX_TRANSPORT_BYTES,
    BundleError,
    _fail,
    _json,
    canonical_json,
    safe_path,
    source_digest,
)

HANDBOOK = "fh-pack-data"
PROTOTYPE = "prototypePackPayload"
MAX_INFLATED = 80 * 1024 * 1024
# Handbooks include both rendered pages and base64-encoded originals.
HANDBOOK_EXPANSION = 2 * MAX_TRANSPORT_BYTES


class _ScriptData(HTMLParser):
    def __init__(self, wanted, large_scripts=None):
        super().__init__(convert_charrefs=False)
        self.wanted = wanted
        self.large_scripts = large_scripts
        self.active = None
        self.records = {}

    def handle_starttag(self, tag, attrs):
        if tag != "script":
            return
        attrs_dict = dict(attrs)
        key = attrs_dict.get("id")
        if key not in self.wanted:
            return
        if key in self.records or len(attrs_dict) != len(attrs) or "src" in attrs_dict:
            _fail("VKS_INVALID_ARCHIVE", "离线包的数据节点有重复或外部引用")
        if attrs_dict.get("type") != self.wanted[key]:
            _fail("VKS_INVALID_ARCHIVE", "离线包的数据节点类型不匹配")
        self.active = key
        self.records[key] = []

    def handle_data(self, data):
        if self.large_scripts is not None and self.cdata_elem == "script" and len(data) >= 1024 * 1024:
            self.large_scripts.append(data)
        if self.active:
            self.records[self.active].append(data)

    def handle_endtag(self, tag):
        if tag == "script":
            self.active = None


def _scripts(raw, wanted, *, large_scripts=None):
    parser = _ScriptData(wanted, large_scripts)
    try:
        # Split only at ASCII boundaries. HTMLParser retains its state across
        # feeds, even when a candidate closing tag occurs in another context.
        # Avoid widening the whole handbook to the widest character in it.
        start = 0
        if large_scripts is not None:
            for match in re.finditer(br"</script\s*>", raw, re.I):
                if match.end() - start >= 262144:
                    parser.feed(raw[start:match.end()].decode("utf-8" if start else "utf-8-sig"))
                    start = match.end()
        parser.feed(raw[start:].decode("utf-8" if start else "utf-8-sig"))
        parser.close()
    except UnicodeError:
        _fail("VKS_ENCODING_INVALID", "离线包必须使用 UTF-8")
    if parser.active:
        _fail("VKS_INVALID_ARCHIVE", "离线包的数据节点未闭合")
    return {key: "".join(parts).strip() for key, parts in parser.records.items()}


def _base64(text, limit):
    if not isinstance(text, str) or len(text) > (limit + 2) // 3 * 4:
        _fail("VKS_ARTIFACT_TOO_LARGE", "离线包的数据项超过容量限制")
    try:
        return base64.b64decode(text, validate=True)
    except (ValueError, TypeError):
        _fail("VKS_INVALID_ARCHIVE", "离线包含无效的 Base64 数据")


def _inflate(text, *, handbook=False):
    budget = HANDBOOK_EXPANSION if handbook else MAX_INFLATED
    raw = _base64(text, MAX_TRANSPORT_BYTES if handbook else MAX_INFLATED)
    result = BytesIO()
    try:
        with gzip.GzipFile(fileobj=BytesIO(raw)) as source:
            while chunk := source.read(1024 * 1024):
                checkpoint()
                if result.tell() + len(chunk) > budget:
                    _fail("VKS_BUNDLE_TOO_LARGE", f"离线包解压后超过 {budget // 1048576} MiB")
                result.write(chunk)
    except (OSError, EOFError, zlib.error):
        _fail("VKS_INVALID_ARCHIVE", "离线包 gzip 数据损坏")
    return result.getvalue()


def handbook_toc(raw, paths, *, placement=None):
    from bs4 import BeautifulSoup, SoupStrainer

    soup = BeautifulSoup(raw.decode("utf-8-sig"), "html.parser", parse_only=SoupStrainer("nav"))
    categories, ordered, seen = [], [], set()
    if placement is not None and soup.select_one("nav.toc") is not None:
        placement.update({path: {"group": 0} for path in paths.values()})
    for number, group in enumerate(soup.select("nav.toc .toc-group[data-name]"), 1):
        name = " ".join(str(group.get("data-name", "")).split())[:160]
        members = []
        for entry in group.select(".toc-doc[data-doc]"):
            path = paths.get(entry.get("data-doc"))
            if path and path not in seen:
                seen.add(path)
                ordered.append(path)
                members.append(path)
                if placement is not None and name:
                    placement[path] = {"group": number, "category": name}
        if name and members:
            categories.append({"name": name, "paths": members, "flat": True})
    ordered.extend(path for path in paths.values() if path not in seen)
    return {"order": ordered, "categories": categories}


def _handbook(data, meta, *, paths=None):
    if (
        meta.get("format") != "fh-gzip-html-1"
        or len(data) != meta.get("bytes")
        or sha256(data).hexdigest() != meta.get("sha256")
    ):
        _fail("VKS_HASH_MISMATCH", "离线手册解压后的字节与清单不一致")
    scripts = _scripts(data, {"source-data": "application/json"})
    docs = _json(scripts.get("source-data", "").encode())
    if not 1 <= len(docs) <= 4999:
        _fail("VKS_BUNDLE_TOO_LARGE", "离线手册文档数量超出支持范围")
    for key, row in docs.items():
        checkpoint()
        if not isinstance(row, dict):
            _fail("VKS_REFERENCE_INVALID", "离线手册原文索引无效")
        path = safe_path(row.get("path"))
        if PurePosixPath(path).suffix.lower() not in {".md", ".markdown"}:
            _fail("VKS_MEDIA_TYPE_INVALID", "离线手册原文必须是 Markdown")
        content = _base64(row.get("base64"), MAX_FILE_BYTES)
        if sha256(content).hexdigest() != row.get("sha256"):
            _fail("VKS_HASH_MISMATCH", "离线手册内的原文摘要不一致")
        if paths is not None:
            paths[key] = f"handbook/{path}"
        yield f"handbook/{path}", content


def _prototype(data):
    routes, pages, resources, assets = (data.get(key) for key in ("routeMap", "pages", "resources", "repoAssets"))
    if (
        not isinstance(routes, dict)
        or not 1 <= len(routes) <= 512
        or not isinstance(pages, dict)
        or not isinstance(resources, list)
        or not isinstance(assets, dict)
        or any(len(items) > 4999 for items in (pages, resources, assets))
    ):
        _fail("VKS_REFERENCE_INVALID", "离线原型包的路由、页面或资源索引无效")
    for name, index in assets.items():
        safe_path(name)
        if type(index) is not int or not 0 <= index < len(resources):
            _fail("VKS_REFERENCE_INVALID", "离线原型资源索引越界")
    grouped, aliases_seen = {}, set()
    for route, target in routes.items():
        checkpoint()
        route = "/" + route.removeprefix("/")
        if not re.fullmatch(r"/[A-Za-z0-9_./-]{1,255}", route) or route in aliases_seen:
            _fail("VKS_REFERENCE_INVALID", "离线原型含无效路由")
        aliases_seen.add(route)
        safe_path(route[1:])
        target = safe_path(target)
        page = pages.get(target)
        if (
            not isinstance(page, dict)
            or not isinstance(page.get("html"), str)
            or not isinstance(page.get("title"), str)
        ):
            _fail("VKS_REFERENCE_INVALID", "离线原型路由缺少声明页面")
        grouped.setdefault(target, []).append(route)
    for target, aliases in grouped.items():
        checkpoint()
        name = pages[target]["title"].strip() or PurePosixPath(target).stem
        yield {
            "pageKey": "charge-offline." + sha256(target.encode()).hexdigest()[:24],
            "name": name[:160],
            "routeAliases": sorted(aliases),
            "defaultStateKey": "default",
            "states": [
                {
                    "stateKey": "default",
                    "name": "默认状态",
                    "origin": "declared",
                    "anchors": [],
                }
            ],
            "actions": [],
        }


def prototype_members(data):
    """Extract files from validated routed pages and explicit data URL resources."""
    members = {path: data["pages"][path]["html"].encode("utf-8") for path in sorted(set(data["routeMap"].values()))}
    unresolved = 0
    for path, index in sorted(data["repoAssets"].items()):
        checkpoint()
        resource = data["resources"][index]
        if isinstance(resource, dict):
            resource = resource.get("dataURL") or resource.get("dataUrl")
        if not isinstance(resource, str) or resource[:5].lower() != "data:" or path in members:
            unresolved += 1
            continue
        header, delimiter, payload = resource.partition(",")
        if not delimiter:
            unresolved += 1
            continue
        try:
            raw = unquote_to_bytes(payload)
            if header.lower().endswith(";base64"):
                raw = _base64(raw.decode("ascii"), MAX_FILE_BYTES)
        except (BundleError, UnicodeError):
            unresolved += 1
            continue
        if len(raw) > MAX_FILE_BYTES:
            unresolved += 1
            continue
        members[path] = raw
    return list(members.items()), unresolved


def offline_bundle(raw, project_key, baseline_key, *, include_original=True):
    """The general importer needs the original. Studio stores it separately from extracted members."""
    if not any(marker.encode() in raw for marker in (HANDBOOK, PROTOTYPE, "fh-pack-meta")):
        return None
    data = _scripts(
        raw,
        {
            HANDBOOK: "application/octet-stream",
            PROTOTYPE: "application/octet-stream",
            "fh-pack-meta": "application/json",
        },
    )
    if not data:
        return None
    if (HANDBOOK in data) == (PROTOTYPE in data) or (("fh-pack-meta" in data) != (HANDBOOK in data)):
        _fail("VKS_INVALID_ARCHIVE", "离线包签名不完整或有冲突")
    is_handbook = HANDBOOK in data
    role = "documentation" if is_handbook else "prototype"
    source = "charge-offline-handbook" if is_handbook else "charge-offline-prototype"
    records, names, total = [], set(), 0
    identity = {"schema_version": "1.0", "project_key": project_key, "baseline_key": baseline_key}
    output = BytesIO()
    with ZipFile(output, "w") as archive:

        def add(path, content, kind, media):
            nonlocal total
            path = safe_path(path)
            total += len(content)
            if total > MAX_BUNDLE_BYTES or len(content) > MAX_FILE_BYTES:
                _fail("VKS_BUNDLE_TOO_LARGE", "离线包制品超出容量限制")
            if path.casefold() in names:
                _fail("VKS_DUPLICATE_PATH", "离线包包含重复或大小写歧义路径")
            names.add(path.casefold())
            digest = sha256(content).hexdigest()
            records.append(
                {
                    "path": path,
                    "kind": kind,
                    "media_type": media,
                    "source_id": source,
                    "size_bytes": len(content),
                    "sensitivity": "internal",
                    "sha256": digest,
                }
            )
            archive.writestr(path, content)
            return {"path": path, "sha256": digest}

        if include_original:
            add("offline/original.html", raw, "fixture", "text/html")
        if is_handbook:
            for path, content in _handbook(_inflate(data[HANDBOOK], handbook=True), _json(data["fh-pack-meta"].encode())):
                add(path, content, "markdown", "text/markdown")
            report = {"format": "charge-handbook", "documents": len(records) - int(include_original)}
        else:
            decoded = _json(_inflate(data[PROTOTYPE]))
            pages = list(_prototype(decoded))
            sidecar = {
                "schemaVersion": "1.0",
                "projectKey": project_key,
                "baselineKey": baseline_key,
                "sourceKey": source,
                "pages": pages,
            }
            identity["prototypeManifest"] = add(
                "offline/prototype.json", canonical_json(sidecar), "fixture", "application/json"
            )
            report = {
                "format": "charge-prototype",
                "routes": len(decoded["routeMap"]),
                "resources": len(decoded["resources"]),
                "pages": len(pages),
                "missing_surfaces": len(pages),
            }
        archive.writestr(
            "manifest.json",
            canonical_json(
                {
                    **identity,
                    "import_key": sha256(raw).hexdigest(),
                    "artifacts": records,
                    "sources": [
                        {
                            "source_id": source,
                            "role": role,
                            "provider": "local",
                            "root": ".",
                            "content_sha256": source_digest(records),
                        }
                    ],
                }
            ),
        )
    return output.getvalue(), report
