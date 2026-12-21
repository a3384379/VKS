from hashlib import sha256
from io import BytesIO
import json, zipfile
from pathlib import Path

from packages.collector import ARCHIVE_NAME, COLLECTOR_VERSION
from packages.collector.distribution import distribution
from test_journeys import store as store  # pytest fixture registration
from fastapi.testclient import TestClient


def test_distribution_is_deterministic_self_verified_and_contains_no_instance_data():
    raw = distribution()
    assert raw == distribution()
    with zipfile.ZipFile(BytesIO(raw)) as z:
        manifest = json.loads(z.read("distribution-manifest.json"))
        studio = json.loads((Path(__file__).resolve().parents[2] / "apps/studio/package.json").read_text())
        assert manifest["version"] == COLLECTOR_VERSION == studio["version"]
        assert COLLECTOR_VERSION in z.read("README.md").decode().splitlines()[0]
        assert "packages/collector/windows_files.py" in z.namelist()
        assert "packages/collector/agent_gui.py" in z.namelist()
        assert b"-m packages.collector.agent_gui" in z.read("start-windows.cmd")
        assert b"-I resident.pyw" in z.read("start-resident.cmd")
        assert b"packages.collector.resident_gui" in z.read("resident.pyw")
        for module in ("resident", "resident_windows", "resident_watch", "resident_gui"):
            assert f"packages/collector/{module}.py" in z.namelist()
        assert not [
            p
            for p in z.namelist()
            if any(part in (".vks", ".env", "__pycache__", "node_modules") for part in p.split("/"))
        ]
        for item in manifest["files"]:
            content = z.read(item["path"])
            assert len(content) == item["size_bytes"] and sha256(content).hexdigest() == item["sha256"]


def test_download_requires_session_and_returns_same_distribution_and_hash(store):
    service, actor, pid, w, app, token = store
    with TestClient(app) as c:
        assert c.get("/api/v2/collector-agent").status_code == 401
        c.cookies.set("vks_session", token)
        result = c.get("/api/v2/collector-agent")
        assert result.status_code == 200 and result.content == distribution()
        assert result.headers["x-content-sha256"] == sha256(result.content).hexdigest()
        assert result.headers["content-disposition"] == f'attachment; filename="{ARCHIVE_NAME}"'
        assert result.headers["cache-control"] == "no-store"
