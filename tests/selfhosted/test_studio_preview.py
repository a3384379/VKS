from scripts.dev_studio import keep_previous_preview_assets


def test_previous_studio_chunks_remain_available_without_replacing_current_files(tmp_path):
    previous = tmp_path / "previous"
    current = tmp_path / "current"
    for folder in (previous, current):
        (folder / "assets").mkdir(parents=True)
        (folder / "index.html").write_text(folder.name)
    (previous / "assets/Workspace-12345678.js").write_bytes(b"previous workspace")
    (previous / "assets/shared-12345678.css").write_bytes(b"previous CSS")
    (previous / "assets/settings.json").write_bytes(b"previous settings")
    (current / "assets/shared-12345678.css").write_bytes(b"current CSS")

    keep_previous_preview_assets(previous, current)

    assert (current / "assets/Workspace-12345678.js").read_bytes() == b"previous workspace"
    assert (current / "assets/shared-12345678.css").read_bytes() == b"current CSS"
    assert (current / "index.html").read_text() == "current"
    assert not (current / "assets/settings.json").exists()
