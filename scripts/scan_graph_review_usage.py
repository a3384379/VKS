"""Scan local Studio graph review usage and unresolved dispatches without modifying or retrying them."""

import argparse
import json
import os
import sys
from pathlib import Path
from uuid import UUID


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--project-id", type=UUID)
    parser.add_argument("--report", type=Path, help="New JSON file in an owner-only directory")
    args = parser.parse_args(argv)
    data = args.data_dir.resolve(strict=True)
    for name in ("vks.db", "owner-id", "bootstrap-token"):
        path = data / name
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            parser.error("Expected an existing Studio data directory")
    if args.report:
        folder = args.report.parent
        if (folder.resolve() != folder.absolute() or folder.stat().st_mode & 0o077
                or (hasattr(os, "getuid") and folder.stat().st_uid != os.getuid())
                or args.report.exists() or args.report.is_symlink()):
            parser.error("--report requires a new file in an owner-only directory")
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root), str(root / "services/api")]
    from vks_api.graph_review_scan import scan_usage
    from vks_api.service import Service

    from packages.private_files import write_private_file

    service = Service(data, database_url=f"sqlite:///{(data / 'vks.db').as_uri()}?mode=ro&uri=true", initialize=False)
    try:
        payload = scan_usage(service, str(args.project_id) if args.project_id else None)
        if args.report:
            write_private_file(args.report, json.dumps(payload, sort_keys=True, indent=2).encode(), create_only=True)
        print(json.dumps({k: v for k, v in payload.items() if k != "findings"}, sort_keys=True))
        return 3 if payload["incomplete"] else 0
    finally:
        service.engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
