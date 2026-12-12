"""Derive a split runtime for a recognised offline portal without changing its original bytes."""

import base64
import gzip
import json
import re
import zlib
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from struct import pack

import brotli

from packages.analyzers.offline_prototype import PROTOTYPE, _scripts
from packages.analyzers.vks_ingest import BundleError

_BOOT_DIGEST = "d5abd0fa8cf4dc97c513b1cd71049a730c47f472ab221e2495596421591fc2ce"
_SCRIPT = re.compile(r"<script>(.*?)</script>", re.DOTALL)
_RESOURCE = re.compile(
    r'<script id="prototypePackResource-(\d+)" type="application/octet-stream">\s*([A-Za-z0-9+/=]+)\s*</script>',
    re.DOTALL,
)
_DEFAULT_TAB = "  select('actual/物业缴费/chargeItemMgnt.html');"
_CSS_ASSET = re.compile(rb"__PACK_DATA_(\d+)__")
_PAGE_ASSET = re.compile(r"__PACK_URL_(\d+)__")
ENTRY_SHELL = 65535
_BILLING_SOURCE = re.compile(r'window\.__REAL_SFC_BUNDLES__\["ui-billing"\]=')
_BILLING_ENTRY = re.compile(r'OfflinePrototype\.mount\("ui-billing",\{"entry":("(?:[^"\\]|\\.)+")')
_BILLING_DEFERRED = re.compile(
    r'<script\b[^>]*\bsrc=(["\x27])__PACK_URL_(?:34|35)__\1[^>]*>\s*</script>', re.IGNORECASE
)
# Imports alone cannot rule out a dynamic require. Restrict the adapter to the
# offline SFC code, host and fixture provider exercised by the regression.
_BILLING_CODE = {
    28: "2b03ec6ddfd8278de561592e748fc03053635009d1212f4d024d3493bd9e7a27",
    84: "18087014290e93628bfed72bd02e43ea567c1b05624ce093b9616695557e13b0",
    85: "ab7815bc539426fc74ba2e0ce6b9f2607ed9710c98f306db53ce2baf01ace2d2",
    135: "2aa7f9d53305efc691c663cc9a4f4d5b9badda386b123c083124c3863b3ecef6",
}
_BILLING_PAGES = {
    "actual/物业缴费/chargeStation.html": "2eb69a03c0c6460de65a197a6588e10e80c06fcfcf2eee946524c42a0073681b",
    "actual/物业缴费/rentalReceivables.html": "e8d4c564d8fbd07b0736bf30be3fb6cad2f4fb1fe9bedfed788ff273de5a0a26",
}


def _slim_billing(bundle, resources):
    if not all(
        i in resources and sha256(base64.b64decode(resources[i], validate=True)).hexdigest() == digest
        for i, digest in _BILLING_CODE.items()
    ):
        return False
    code = _read_gzip(resources[85], 8 * 1024 * 1024).decode()
    match = _BILLING_SOURCE.search(code)
    if not match:
        return False
    prefix = code[: match.end()]
    table, _ = json.JSONDecoder().raw_decode(code[match.end() :])
    modules = table["modules"]
    changed = False
    for route, digest in _BILLING_PAGES.items():
        page = bundle["pages"].get(route, {})
        original = page.get("html", "")
        if sha256(original.encode()).hexdigest() != digest:
            continue
        entry_match = _BILLING_ENTRY.search(original)
        if not entry_match or original.count("__PACK_URL_85__") != 1:
            continue
        entry = json.loads(entry_match[1])
        if entry not in modules:
            continue
        pending = [entry, *table["globals"]]
        closure = set()
        while pending:
            name = pending.pop()
            if name not in closure:
                closure.add(name)
                pending.extend(ref["resolved"] for ref in modules[name]["imports"] if ref.get("resolved") in modules)
        html, count = _BILLING_DEFERRED.subn("", original)
        if count != 2:
            continue
        subset = {
            **table,
            "entry": entry,
            "entries": [entry],
            "modules": {name: value for name, value in modules.items() if name in closure},
        }
        payload = prefix + json.dumps(subset, ensure_ascii=False, separators=(",", ":")) + ";\n"
        i = len(bundle["resources"])
        bundle["resources"].append(bundle["resources"][85])
        resources[i] = base64.b64encode(gzip.compress(payload.encode(), mtime=0)).decode()
        page["html"] = html.replace("__PACK_URL_85__", f"__PACK_URL_{i}__")
        changed = True
    return changed


@lru_cache(maxsize=4)
def resource_packet(rows, use_brotli):
    """A small JSON index followed by decoded resource bytes, with shared offsets."""
    index = []
    bodies = bytearray()
    offsets = {}
    limit = 16 * 1024 * 1024
    for i, encoded, compressed in rows:
        if encoded not in offsets:
            if isinstance(encoded, bytes):
                value = encoded  # The entry shell is already decoded.
            else:
                value = _read_gzip(encoded, limit) if compressed else base64.b64decode(encoded, validate=True)
            if len(bodies) + len(value) > limit:
                raise ValueError("portal packet exceeds its derivative limit")
            offsets[encoded] = (len(bodies), len(value))
            bodies.extend(value)
        index.append((i, *offsets[encoded]))
    header = json.dumps(index, separators=(",", ":")).encode()
    raw = pack(">I", len(header)) + header + bodies
    return sha256(raw).hexdigest(), brotli.compress(raw, quality=6) if use_brotli else raw


@lru_cache(maxsize=2)
def compressed_entry(packet: bytes) -> bytes | None:
    """Reuse only the encoding of identical, already authorized entry bytes."""
    encoded = gzip.compress(packet, compresslevel=1, mtime=0)
    return encoded if len(encoded) * 10 <= len(packet) * 9 else None


def _read_gzip(encoded, limit):
    try:
        with gzip.GzipFile(fileobj=BytesIO(base64.b64decode(encoded, validate=True))) as source:
            value = source.read(limit + 1)
    except zlib.error as exc:
        raise ValueError("invalid portal gzip resource") from exc
    if len(value) > limit:
        raise ValueError("portal resource exceeds its derivative limit")
    return value


def split_portal(raw):
    if not (512 * 1024 <= len(raw) <= 24 * 1024 * 1024) or b'id="prototypePackPayload"' not in raw:
        return None
    return _split_portal(raw)


def prepare_portal(raw):
    """Prepare the audited entry packets while importing, outside the write transaction."""
    projection = split_portal(raw)
    if projection is None:
        return
    shell, resources, gzip_ids, startup = projection
    for ids in startup.values():
        rows = ((ENTRY_SHELL, shell, False), *((i, resources[i], i in gzip_ids) for i in ids))
        for use_brotli in (False, True):
            try:
                resource_packet(rows, use_brotli)
            except (ValueError, OSError, EOFError, zlib.error):
                # Source import remains independent of the optional derivative.
                break


@lru_cache(maxsize=1)
def _split_portal(raw):
    try:
        html = raw.decode("utf-8")
        boots = [m for m in _SCRIPT.finditer(html) if sha256(m[1].encode()).hexdigest() == _BOOT_DIGEST]
        if len(boots) != 1:
            return None
        # Read the original resource table as data. Its indexes are also the
        # only names the runtime can ask for.
        payload = _scripts(raw, {PROTOTYPE: "application/octet-stream"}).get(PROTOTYPE, "")
        bundle = json.loads(_read_gzip(payload, 16 * 1024 * 1024))
        entries = [(int(m[1]), m[2]) for m in _RESOURCE.finditer(html)]
        resources = dict(entries)
        if len(entries) != len(resources) or set(resources) != set(range(len(bundle["resources"]))):
            return None
        if any(type(i) is not int or i not in resources for i in bundle["repoAssets"].values()):
            return None
        if any(not isinstance(page, dict) for page in bundle["pages"].values()):
            return None
        # Portal chrome is needed immediately. Preserve its real menu code and
        # use Studio's authorised target to choose its initial tab.
        chrome = {i: resources.pop(i) for i in (2, 3, 4)}
        script = _read_gzip(chrome[4], 65536).decode("utf-8")
        if script.count(_DEFAULT_TAB) != 1:
            return None
        script = script.replace(
            _DEFAULT_TAB, "  select(window.__vksPortalStart || 'actual/物业缴费/chargeItemMgnt.html');"
        )
        chrome[4] = base64.b64encode(gzip.compress(script.encode(), mtime=0)).decode()
        slim = _slim_billing(bundle, resources)
        # Download fonts and icons in the page's first batch instead of
        # discovering them after the page's stylesheets reach the browser.
        css_assets = {}
        for i, entry in enumerate(bundle["resources"]):
            if i not in resources or entry["type"] != "text/css":
                continue
            css = (
                _read_gzip(resources[i], 4 * 1024 * 1024)
                if entry.get("gzip")
                else base64.b64decode(
                    resources[i],
                    validate=True,
                )
            )
            ids = sorted({int(match) for match in _CSS_ASSET.findall(css)})
            if ids:
                css_assets[i] = ids
        boot = boots[0][1]
        boot = (
            boot.replace(
                "if (!source) throw Error('缺少内嵌资源：' + id);\n        let content = decode(source.textContent.trim());",
                "const payload = source ? source.textContent.trim() : await parent.__vksReadPortalResource(id);\n"
                "        let content = typeof payload === 'string' ? decode(payload) : payload;",
            )
            .replace(
                "if (r.gzip) content = await",
                "if (r.gzip && typeof payload === 'string') content = await",
            )
            .replace(
                "urls.set(id, result); source.remove(); metrics.loaded.push(id);",
                "urls.set(id, result); source?.remove(); metrics.loaded.push(id);",
            )
            .replace(
                "const imageUrls = Object.fromEntries(await Promise.all(Object.entries(repoAssets).map(async ([name, id]) => [name, await url(id)])));",
                "const imageUrls = Object.fromEntries(Object.entries(repoAssets).map(([name, id]) => [name, 'data:,vks-portal-resource-' + id + ';']));\n"
                "    window.__vksPortalAssetURL = url;",
            )
        )
        boot = boot.replace(
            "try { await Promise.all(ids.map(url)); }",
            "try {\n"
            f"        const cssAssets = {json.dumps(css_assets, separators=(',', ':'))};\n"
            "        await Promise.all([...new Set(ids.flatMap(id => [id, ...(cssAssets[id] || [])]))].map(url));\n"
            "      }",
        )
        if any(marker not in boot for marker in ("__vksReadPortalResource", "__vksPortalAssetURL", "const cssAssets")):
            return None
        html = html[: boots[0].start(1)] + boot + html[boots[0].end(1) :]
        shell = _RESOURCE.sub(
            lambda m: (
                f'<script type="application/octet-stream" id="prototypePackResource-{m[1]}">{chrome[int(m[1])]}</script>'
                if int(m[1]) in chrome
                else ""
            ),
            html,
        )
        if slim:
            manifest = json.dumps(bundle, ensure_ascii=False, separators=(",", ":")).encode()
            shell = shell.replace(payload, base64.b64encode(gzip.compress(manifest, mtime=0)).decode(), 1)
        startup = {}
        if slim:
            for route, page in bundle["pages"].items():
                ids = {int(i) for i in _PAGE_ASSET.findall(page.get("html", ""))}
                if not any(i >= len(entries) for i in ids):
                    continue
                ids.update(asset for i in list(ids) for asset in css_assets.get(i, ()))
                startup["/" + route] = tuple(sorted(ids & resources.keys()))
        return (
            shell.encode(),
            resources,
            frozenset(i for i, item in enumerate(bundle["resources"]) if item.get("gzip")),
            startup,
        )
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        EOFError,
        RecursionError,
        AttributeError,
        zlib.error,
        BundleError,
    ):
        return None
