"""Restore a verified restic snapshot into a new VKS data directory."""

import argparse
import json
import os
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(root / "services" / "api"), str(root)]

from vks_api.service import DomainError  # noqa: E402
from vks_api.versioning.backup import Restic, restore_new  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, help="准确的 restic 快照 ID")
    parser.add_argument("--expected-manifest-sha256", required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--restic", type=Path, default=os.getenv("VKS_RESTIC_EXECUTABLE"))
    parser.add_argument("--restic-sha256", default=os.getenv("VKS_RESTIC_SHA256"))
    parser.add_argument("--repository", type=Path, default=os.getenv("VKS_RESTIC_REPOSITORY"))
    parser.add_argument("--password-file", type=Path, default=os.getenv("VKS_RESTIC_PASSWORD_FILE"))
    parser.add_argument("--cache-dir", type=Path, required=True)
    args = parser.parse_args()
    if None in (args.restic, args.restic_sha256, args.repository, args.password_file):
        parser.error("请配置 restic 路径、校验值、仓库位置与密码文件")
    try:
        restic = Restic(args.restic, args.repository, args.password_file, args.cache_dir, args.restic_sha256)
        report = restore_new(
            restic,
            args.snapshot,
            args.destination,
            args.expected_manifest_sha256,
            database_url=os.getenv("VKS_RESTORE_DATABASE_URL"),
        )
    except DomainError as exc:
        parser.exit(2, f"{exc.message}\n")
    except (OSError, ValueError):
        parser.exit(2, "灾备文件或恢复配置不可用\n")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
