"""Derive a split runtime for a recognised offline portal without changing its original bytes."""

import base64
import gzip
import json
import re
import zlib
from functools import lru_cache
from hashlib import sha256
from io import BytesIO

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


def _read_gzip(encoded, limit):
    with gzip.GzipFile(fileobj=BytesIO(base64.b64decode(encoded, validate=True))) as source:
        value = source.read(limit + 1)
    if len(value) > limit:
        raise ValueError("portal resource exceeds its derivative limit")
    return value


def split_portal(raw):
    if not (512 * 1024 <= len(raw) <= 24 * 1024 * 1024) or b'id="prototypePackPayload"' not in raw:
        return None
    return _split_portal(raw)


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
                "let content = decode(source ? source.textContent.trim() : await parent.__vksReadPortalResource(id));",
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
        ).encode()
        return shell, resources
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
