"""Audit or migrate an existing VKS instance into a separate 5.0 directory."""

import argparse
import json
import os
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(root / "services" / "api"), str(root)]

from vks_api.service import DomainError
from vks_api.versioning.migrate import migrate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--graph-dir", type=Path)
    parser.add_argument("--snapshot-dir", type=Path, help="建立源数据库快照的目录")
    parser.add_argument("--staging-dir", type=Path, help="与目标同卷的独立暂存目录")
    parser.add_argument("--postgres", action="store_true", help="使用独立 PostgreSQL 源与目标")
    parser.add_argument("--pg-tools-container", help="可选 PostgreSQL 客户端容器")
    parser.add_argument("--apply", action="store_true", help="转换至独立目录，默认只读预检")
    args = parser.parse_args()
    source_url = os.getenv("VKS_MIGRATION_SOURCE_DATABASE_URL") if args.postgres else None
    target_url = os.getenv("VKS_MIGRATION_TARGET_DATABASE_URL") if args.postgres else None
    if args.postgres and (not source_url or args.apply and not target_url):
        parser.error("请设置 VKS_MIGRATION_SOURCE_DATABASE_URL；实际迁移也需要 VKS_MIGRATION_TARGET_DATABASE_URL")
    try:
        report = migrate(
            args.source,
            args.destination,
            dry_run=not args.apply,
            graph_dir=args.graph_dir,
            snapshot_dir=args.snapshot_dir,
            staging_dir=args.staging_dir,
            source_database_url=source_url,
            target_database_url=target_url,
            pg_tools_container=args.pg_tools_container,
        )
    except DomainError as exc:
        parser.exit(2, f"{exc.message}\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
