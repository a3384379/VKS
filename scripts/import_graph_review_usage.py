"""Preview or import one signed metering statement, without replaying a model request."""

import argparse
import json
import sys
from pathlib import Path
from uuid import UUID


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--project-id", required=True, type=UUID)
    parser.add_argument("--statement", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    data = args.data_dir.resolve(strict=True)
    for name in ("owner-id", "vks.db", "bootstrap-token"):
        if not (data / name).is_file() or (data / name).is_symlink() or not (data / name).stat().st_size:
            parser.error("Expected an existing Studio data directory")
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root), str(root / "services/api")]
    from vks_api.graph_review_accounting import import_usage
    from vks_api.service import DomainError, Service

    from packages.private_files import read_private_file

    mode = "rw" if args.apply else "ro"
    service = Service(data, database_url=f"sqlite:///{(data / 'vks.db').as_uri()}?mode={mode}&uri=true", initialize=False)
    try:
        raw = read_private_file(args.statement, 16384).strip()
        print(json.dumps(import_usage(service, str(args.project_id), raw, apply=args.apply)))
        return 0
    except (DomainError, OSError, ValueError):
        parser.error("无法验证对账凭据、项目权限或请求关联，未写入。")
    finally:
        service.engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
