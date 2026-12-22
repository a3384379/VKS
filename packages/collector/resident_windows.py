"""User-owned Windows integration. Only explicit UI actions change login startup."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from uuid import UUID

from .sync import atomic_private

TITLE = "知境 Studio · 常驻采集"
WINDOW_CLASS = "VKS.Resident.Collector.2"


def profile(origin, code, path):
    """The user supplies the trusted server independently of the pairing text."""
    from .resident import ResidentClient

    data = json.loads(code)
    sid = str(UUID(data["source_id"]))
    token = data["token"]
    if (
        data["kind"] not in ("handbook", "prototype")
        or not re.fullmatch("vks_device_[0-9a-f]{64}", token)
        or not path.is_absolute()
        or path.name[:64] != data["label"]
        or path.suffix.lower() not in (".html", ".htm")
    ):
        raise ValueError("请核对配对信息和文件名")
    ResidentClient(origin, sid, token).close()
    return {"origin": origin, "source_id": sid, "token": token, "kind": data["kind"], "path": str(path)}


def save_profile(directory, data):
    import win32crypt

    raw = json.dumps(data, ensure_ascii=False).encode()
    sealed = win32crypt.CryptProtectData(raw, TITLE, None, None, None, 1)
    atomic_private(directory / (str(UUID(data["source_id"])) + ".dpapi"), sealed)


def load_profile(path):
    import win32crypt

    _, raw = win32crypt.CryptUnprotectData(path.read_bytes(), None, None, None, 1)
    value = json.loads(raw)
    if value["source_id"] != path.stem:
        raise ValueError("设备记录不匹配")
    return value


def data_directory():
    return Path(os.environ["LOCALAPPDATA"]) / "VKS" / "Resident"


def startup_path():
    from win32com.shell import shell, shellcon

    return Path(shell.SHGetFolderPath(0, shellcon.CSIDL_STARTUP, 0, 0)) / "VKS Resident Collector.lnk"


def startup(enabled, target):
    """A visible per-user shortcut pointing to this package, never carrying credentials."""
    import pythoncom
    from win32com.shell import shell

    if not enabled:
        target.unlink(missing_ok=True)
        return
    frozen = getattr(sys, "frozen", False)
    pythonw = Path(sys.executable) if frozen else Path(sys.executable).with_name("pythonw.exe")
    start = Path(__file__).absolute().parents[2] / "resident.pyw"
    if not pythonw.is_file() or (not frozen and not start.is_file()):
        raise FileNotFoundError("请从解压后的采集器目录启动")
    link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink)
    link.SetPath(str(pythonw))
    link.SetArguments("--background" if frozen else subprocess.list2cmdline(["-I", str(start), "--background"]))
    link.SetWorkingDirectory(str(pythonw.parent if frozen else start.parent))
    link.SetDescription(TITLE)
    link.QueryInterface(pythoncom.IID_IPersistFile).Save(str(target), True)


class Tray:
    def __init__(self, show):
        import win32api
        import win32con as con
        import win32gui as gui

        self.gui = gui
        message = con.WM_APP + 1
        self.show_message = con.WM_APP + 2
        created = gui.RegisterWindowMessage("TaskbarCreated")

        def handle(hwnd, msg, wparam, lparam):
            if msg == created:
                self.add()
            elif msg == self.show_message or (msg == message and lparam in (con.WM_LBUTTONUP, con.WM_RBUTTONUP)):
                show()
            else:
                return gui.DefWindowProc(hwnd, msg, wparam, lparam)
            return 0

        cls = gui.WNDCLASS()
        cls.hInstance = win32api.GetModuleHandle(None)
        cls.lpszClassName = WINDOW_CLASS
        cls.lpfnWndProc = handle
        atom = gui.RegisterClass(cls)
        hwnd = gui.CreateWindow(atom, TITLE, 0, 0, 0, 0, 0, 0, 0, cls.hInstance, None)
        self.icon = (
            hwnd,
            1,
            gui.NIF_ICON | gui.NIF_MESSAGE | gui.NIF_TIP,
            message,
            gui.LoadIcon(0, con.IDI_APPLICATION),
            TITLE,
        )
        self.add()

    def add(self):
        self.gui.Shell_NotifyIcon(self.gui.NIM_ADD, self.icon)

    def close(self):
        self.gui.Shell_NotifyIcon(self.gui.NIM_DELETE, self.icon)
        self.gui.DestroyWindow(self.icon[0])
