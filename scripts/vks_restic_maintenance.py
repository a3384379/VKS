"""Preview retention or reclamation for a configured VKS restic repository."""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import UUID

root = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(root / "services" / "api"), str(root)]

from vks_api.service import DomainError
from vks_api.versioning.backup import Restic, _regular

OUTPUT_LIMIT = 8 * 1024 * 1024


def preview(adapter, operation, owner, keep_last):
    retention = operation == "forget"
    args = [operation, "--dry-run"]
    if retention:
        args += ["--host", owner, "--tag", "vks-instance", "--group-by", "host,tags", "--keep-last", str(keep_last)]
    with tempfile.TemporaryFile() as output:
        result = subprocess.run(
            adapter.command(args, structured=retention),
            env=adapter.environment(),
            stdout=output,
            stderr=subprocess.STDOUT,
            timeout=2400,
            check=False,
        )
        output.seek(0)
        raw = output.read(OUTPUT_LIMIT + 1)
    if result.returncode or len(raw) > OUTPUT_LIMIT:
        raise DomainError("VKS_BACKUP_FAILED", "restic 维护预检未生成完整结果", 409)
    report = json.loads(raw) if retention else raw.decode("utf-8")
    return {
        "operation": operation,
        "dry_run": True,
        "scope": "instance" if retention else "repository",
        "report": report,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("forget", "prune"))
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--keep-last", type=int, help="保留此实例最近的快照数")
    args = parser.parse_args()
    if args.operation == "forget" and (args.keep_last is None or args.keep_last < 2):
        parser.error("forget 预检需要 --keep-last，至少保留两次备份")
    if args.operation == "prune" and args.keep_last is not None:
        parser.error("--keep-last 只用于 forget 预检")
    try:
        directory = args.data_dir.resolve(strict=True)
        owner = str(UUID(_regular(directory / "owner-id").read_text(encoding="utf-8").strip()))
        with tempfile.TemporaryDirectory(prefix="vks-restic-maintenance-") as cache:
            adapter = Restic.from_directory(directory, cache)
            report = preview(adapter, args.operation, owner, args.keep_last)
    except DomainError as exc:
        parser.exit(2, f"{exc.message}\n")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        parser.exit(2, "无法读取独立备份仓库的维护结果\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
