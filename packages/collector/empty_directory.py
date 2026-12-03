"""Explicit receipt for a completed scan of a tracked but now empty directory."""

import json
import re
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from packages.analyzers.vks_ingest import BundleError, ParsedBundle, _json, source_digest

KIND = "tracked_empty_directory"
FIELDS = {"version", "kind", "project_key", "baseline_key", "source_key", "previous_snapshot_sha256"}
KEY = re.compile(r"[a-z][a-z0-9._-]{0,95}")
SHA = re.compile(r"[a-f0-9]{64}")


def empty_receipt(project, baseline, source, previous_snapshot):
    """The regular collector bundle intentionally requires material files."""
    manifest = {
        "version": 1,
        "kind": KIND,
        "project_key": project,
        "baseline_key": baseline,
        "source_key": source,
        "previous_snapshot_sha256": previous_snapshot,
    }
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    buffer = BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as package:
        info = ZipInfo("manifest.json", date_time=(2026, 1, 1, 0, 0, 0))
        info.compress_type = ZIP_DEFLATED
        info.external_attr = 0o100644 << 16
        package.writestr(info, raw)
    return buffer.getvalue()


def parse_empty_receipt(files, project, previous_snapshot):
    manifest = _json(files.get("manifest.json", b""))
    if (
        set(files) != {"manifest.json"}
        or set(manifest) != FIELDS
        or type(manifest["version"]) is not int
        or manifest["version"] != 1
        or manifest["kind"] != KIND
        or any(
            not isinstance(manifest[name], str) or not KEY.fullmatch(manifest[name])
            for name in ("project_key", "baseline_key", "source_key")
        )
        or not isinstance(manifest["previous_snapshot_sha256"], str)
        or not SHA.fullmatch(manifest["previous_snapshot_sha256"])
        or manifest["previous_snapshot_sha256"] != previous_snapshot
        or manifest["project_key"] != project
    ):
        raise BundleError("VKS_SYNC_SCOPE_CHANGED", "空目录回执与项目或前次成功快照不匹配")
    source = {
        "source_id": manifest["source_key"],
        "role": "backend",
        "provider": "local",
        "root": ".",
        "content_sha256": source_digest([]),
    }
    return ParsedBundle(
        manifest={
            "schema_version": "1.0",
            "project_key": manifest["project_key"],
            "baseline_key": manifest["baseline_key"],
            "import_key": manifest["baseline_key"] + "-snapshot",
            "sources": [source],
            "artifacts": [],
        },
        sources=[source],
    )
