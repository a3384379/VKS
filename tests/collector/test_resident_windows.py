"""Native-only checks. Never touch the user's login folder or live collector records."""

import os
from uuid import uuid4

import pytest

from packages.collector import resident_windows as windows
from packages.collector.snapshots import CollectionError
from packages.collector.windows_files import read_windows_html

pytestmark = pytest.mark.skipif(os.name != "nt", reason="requires Windows DPAPI and native file handles")


def test_windows_dpapi_profile_is_private_and_integrity_checked(tmp_path):
    import pywintypes

    data = {
        "source_id": str(uuid4()),
        "token": "vks_device_" + "a" * 64,
        "origin": "https://example.invalid",
        "kind": "handbook",
        "path": str(tmp_path / "内部手册.html"),
    }
    windows.save_profile(tmp_path, data)
    sealed = tmp_path / (data["source_id"] + ".dpapi")
    raw = sealed.read_bytes()
    assert data["token"].encode() not in raw and data["path"].encode() not in raw
    assert windows.load_profile(sealed) == data
    sealed.write_bytes(raw[:-10])
    with pytest.raises((ValueError, pywintypes.error)):
        windows.load_profile(sealed)


def test_windows_html_reader_rejects_links_and_oversize(tmp_path):
    source = tmp_path / "手册.html"
    source.write_bytes(b"abcd")
    assert read_windows_html(source, 4) == b"abcd"
    with pytest.raises(CollectionError):
        read_windows_html(source, 3)
    os.link(source, tmp_path / "other.html")
    with pytest.raises(CollectionError):
        read_windows_html(source, 4)


def test_native_tray_window_receives_show_and_removes_icon(monkeypatch):
    import win32gui

    calls = []
    monkeypatch.setattr(win32gui, "Shell_NotifyIcon", lambda action, data: calls.append(action))
    tray = windows.Tray(lambda: calls.append("show"))
    try:
        hwnd = win32gui.FindWindow(windows.WINDOW_CLASS, windows.TITLE)
        assert hwnd == tray.icon[0]
        win32gui.SendMessage(hwnd, tray.show_message, 0, 0)
    finally:
        tray.close()
    assert calls == [win32gui.NIM_ADD, "show", win32gui.NIM_DELETE]
