"""Inspect storage on an existing VKS instance or an isolated copy."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "api"))
from vks_api.storage_audit import summarize  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--sqlite-database", type=Path)
    parser.add_argument("--graph-dir", type=Path)
    for area in ("backups", "development", "caches", "staging"):
        parser.add_argument(f"--{area}", type=Path, action="append", default=[])
    args = parser.parse_args()
    try:
        report = summarize(
            args.data_dir,
            database=args.sqlite_database,
            graph_dir=args.graph_dir,
            backups=args.backups,
            development=args.development,
            caches=args.caches,
            staging=args.staging,
        )
    except (OSError, ValueError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
