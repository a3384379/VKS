"""Windows standalone application entry point."""

import sys
from pathlib import Path

from packages.collector import resident_gui, resident_windows


def smoke():
    import tkinter as tk
    from tempfile import TemporaryDirectory
    from uuid import uuid4

    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        root = tk.Tk()
        root.withdraw()
        link = folder / "test.lnk"
        app = resident_gui.Window(root, folder, link)
        root.update()
        assert app.port is None
        app.use_proxy.set(True)
        app.save_network()
        assert app.port == resident_gui.load_port(folder) == "7897"
        app.use_proxy.set(False)
        app.save_network()
        assert app.port is None and resident_gui.load_port(folder) is None
        resident_windows.startup(True, link)
        assert link.exists()
        resident_windows.startup(False, link)
        profile = {"source_id": str(uuid4()), "token": "test"}
        resident_windows.save_profile(folder, profile)
        assert resident_windows.load_profile(next(folder.glob("*.dpapi"))) == profile
        app.exit()


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        smoke()
    else:
        resident_gui.main()
