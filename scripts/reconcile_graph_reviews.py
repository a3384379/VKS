"""Scan an existing local Studio SQLite workspace and optionally restore exact review matches."""

import argparse
import json
import os
import re
import sys
from pathlib import Path
from uuid import UUID


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--project-id", type=UUID)
    parser.add_argument("--apply", action="store_true", help="Write verified recoveries. Defaults to a scan.")
    parser.add_argument("--repair-identities", action="store_true", help="Scan only missing graph question IDs")
    parser.add_argument("--expect-plan", help="Apply only if the freshly computed preview digest matches.")
    parser.add_argument("--report", type=Path, help="Create an owner-only JSON report in a private directory.")
    parser.add_argument("--compare", action="store_true", help="Include authorized coverage, existing evidence locators and receipt comparisons in --report")
    parser.add_argument("--isolated-history", action="store_true", help="Only validate proven history for isolated questions")
    args = parser.parse_args()
    if args.isolated_history and (not args.project_id or args.repair_identities or (args.apply and not args.expect_plan)):
        parser.error("--isolated-history requires --project-id and --expect-plan when applying")
    if args.compare and (not args.report or args.apply or args.repair_identities):
        parser.error("--compare requires --report and a read-only scan")
    if args.expect_plan is not None and (not args.apply or not re.fullmatch("[a-f0-9]{64}", args.expect_plan)):
        parser.error("--expect-plan requires --apply and the SHA-256 digest from a preview")
    if args.report:
        parent = args.report.parent.stat()
        if (parent.st_mode & 0o077 or (hasattr(os, "getuid") and parent.st_uid != os.getuid())
                or args.report.exists() or args.report.is_symlink()):
            parser.error("--report requires a new file in an owner-only directory")
    data = args.data_dir.resolve(strict=True)
    for name in ("owner-id", "vks.db", "bootstrap-token"):
        path = data / name
        if not path.is_file() or path.is_symlink() or not path.stat().st_size:
            parser.error(f"Expected an existing local Studio data directory with {name}")
    if not (data / "objects").is_dir():
        parser.error("Missing Studio object store")

    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root), str(root / "services/api")]
    from vks_api.graph_review_maintenance import reconcile_reviews
    from vks_api.service import Service

    mode = "rw" if args.apply else "ro"
    uri = (data / "vks.db").as_uri()
    service = Service(data, database_url=f"sqlite:///{uri}?mode={mode}&uri=true", initialize=False)
    try:
        result = reconcile_reviews(service, apply=args.apply, project_id=str(args.project_id) if args.project_id else None,
                                   expect_plan=args.expect_plan, repair_identities=args.repair_identities, compare=args.compare,
                                   isolated_history=args.isolated_history)
        payload = json.dumps(result, sort_keys=True)
        print(json.dumps({k: v for k, v in result.items() if k not in ("comparisons", "coverage")}, sort_keys=True))
        if args.report:
            with os.fdopen(os.open(args.report, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as output:
                output.write(payload + "\n")
        if result["errors"]:
            return 1
        return 3 if result["incomplete"] or result["deferred"] else 0
    finally:
        service.engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
