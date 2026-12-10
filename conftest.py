"""Keep configured local test runs on a dedicated scratch disk."""

import os
from pathlib import Path
import sys
import tempfile

import pytest


def _test_temp_root():
    configured = os.environ.get("VKS_TEST_TMPDIR")
    if configured is None and sys.platform == "darwin":
        settings = Path.home() / "Library/Application Support/VKS/test-tmpdir"
        if settings.is_file():
            configured = settings.read_text(encoding="utf-8").strip()
    if configured is None:
        return None
    root = Path(configured)
    if not root.is_absolute() or not root.is_dir():
        raise pytest.UsageError(f"VKS test scratch directory is unavailable: {configured!r}")
    return root


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    root = _test_temp_root()
    if root is None:
        return
    try:
        scratch = tempfile.TemporaryDirectory(prefix="vks-pytest-", dir=root)
    except OSError as exc:
        raise pytest.UsageError(f"Cannot write to VKS test scratch directory {root}: {exc}") from exc
    config.add_cleanup(scratch.cleanup)

    environment = pytest.MonkeyPatch()
    config.add_cleanup(environment.undo)
    for name in ("TMPDIR", "TMP", "TEMP"):
        environment.setenv(name, scratch.name)
    environment.setattr(tempfile, "tempdir", None)

    if config.option.basetemp is None:
        config.option.basetemp = str(Path(scratch.name) / "fixtures")
