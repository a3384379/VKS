"""Verify legacy release hashes and readable object content in an isolated instance directory."""

import argparse
import json
import os
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(root / "services" / "api"), str(root)]

from vks_api.service import DomainError
from vks_api.versioning.migrate import verify_directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--postgres", action="store_true", help="从 VKS_MIGRATION_TARGET_DATABASE_URL 读取连接")
    args = parser.parse_args()
    database_url = os.getenv("VKS_MIGRATION_TARGET_DATABASE_URL") if args.postgres else None
    if args.postgres and not database_url:
        parser.error("请设置 VKS_MIGRATION_TARGET_DATABASE_URL")
    try:
        report = verify_directory(args.data_dir, database_url)
    except DomainError as exc:
        parser.exit(2, f"{exc.message}\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
