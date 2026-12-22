"""Windows resident collector. Tk and the notification icon live on the main thread."""

import sys
import tkinter as tk
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread
from tkinter import filedialog, messagebox, ttk

import httpx
import pywintypes

from . import resident_windows as windows
from .pairing import parse_code, redeem
from .resident import ResidentClient
from .resident_watch import Watch

PROFILE_ERRORS = (OSError, ValueError, KeyError, TypeError, pywintypes.error)


class Window:
    def __init__(self, root, directory, shortcut):
        self.root, self.directory, self.shortcut = root, directory, shortcut
        self.workers = {}
        self.messages = SimpleQueue()
        root.title(windows.TITLE)
        root.minsize(680, 370)
        root.protocol("WM_DELETE_WINDOW", root.withdraw)
        frame = ttk.Frame(root, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="手册和原型", font=("Microsoft YaHei UI", 14, "bold")).pack(anchor="w")
        ttk.Label(frame, text="沿用 Studio 中各来源的同步计划。关闭窗口后继续运行，点击托盘图标可重新打开。").pack(
            anchor="w", pady=8
        )
        self.table = ttk.Treeview(
            frame, columns=("kind", "path", "status"), show="headings", selectmode="browse", height=7
        )
        for name, label, width in [("kind", "类型", 70), ("path", "授权文件", 300), ("status", "运行状态", 245)]:
            self.table.heading(name, text=label)
            self.table.column(name, width=width, stretch=name != "kind")
        self.table.pack(fill="both", expand=True)
        actions = ttk.Frame(frame)
        actions.pack(fill="x", pady=12)
        for title, fn in [("添加文件", self.add), ("立即检查", self.check), ("移除本机连接", self.remove)]:
            ttk.Button(actions, text=title, command=fn).pack(side="left", padx=3)
        ttk.Button(actions, text="退出采集器", command=self.exit).pack(side="right")
        self.auto = tk.BooleanVar(value=shortcut.is_file())
        ttk.Checkbutton(frame, text="登录 Windows 后自动启动", variable=self.auto, command=self.toggle).pack(anchor="w")
        for path in directory.glob("*.dpapi"):
            try:
                self.start(windows.load_profile(path))
            except PROFILE_ERRORS:
                self.table.insert("", "end", iid=path.stem, values=("—", path.stem, "记录无法读取，请重新配对"))
        root.after(300, self.refresh)

    def toggle(self):
        try:
            windows.startup(self.auto.get(), self.shortcut)
        except (OSError, pywintypes.error, pywintypes.com_error):
            self.auto.set(self.shortcut.is_file())
            messagebox.showerror("自启设置失败", "请核对采集器目录及启动文件夹权限。")

    def show(self):
        self.root.deiconify()
        self.root.lift()

    def refresh(self):
        try:
            while True:
                sid, msg = self.messages.get_nowait()
                if self.table.exists(sid):
                    self.table.set(sid, "status", msg)
        except Empty:
            self.root.after(300, self.refresh)

    def start(self, data):
        sid = data["source_id"]
        client = ResidentClient(data["origin"], sid, data["token"])
        worker = Watch(
            client, data["path"], data["kind"], self.directory / sid, lambda msg: self.messages.put((sid, msg))
        )
        thread = Thread(target=worker.run, daemon=True)
        self.workers[sid] = (worker, thread)
        if not self.table.exists(sid):
            self.table.insert(
                "", "end", iid=sid, values=("手册" if data["kind"] == "handbook" else "原型", data["path"], "正在连接")
            )
        thread.start()

    def check(self):
        for sid in self.table.selection():
            if sid in self.workers and not self.workers[sid][1].is_alive():
                self.start(windows.load_profile(self.directory / (sid + ".dpapi")))
            if sid in self.workers:
                self.workers[sid][0].scan()

    def remove(self):
        for sid in self.table.selection():
            if not messagebox.askyesno(
                "移除本机连接", "将停止此文件的监测并删除本机密钥。请在 Studio 的设备与记录中停止采集以撤销服务端授权。"
            ):
                return
            worker = self.workers.pop(sid, None)
            if worker:
                worker[0].close()
            (self.directory / (sid + ".dpapi")).unlink(missing_ok=True)
            self.table.delete(sid)

    def add(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("添加常驻采集文件")
        dialog.transient(self.root)
        dialog.grab_set()
        frame = ttk.Frame(dialog, padding=18)
        frame.pack()
        code, path = tk.StringVar(), tk.StringVar()
        for label, value in [
            ("Studio 一次性配对码（5 分钟内有效）", code),
            ("本机 HTML 文件", path),
        ]:
            ttk.Label(frame, text=label).pack(anchor="w", pady=4)
            ttk.Entry(
                frame,
                width=62,
                textvariable=value,
                show="*" if value is code else "",
                state="readonly" if value is path else "normal",
            ).pack()

        def choose():
            name = filedialog.askopenfilename(parent=dialog, filetypes=[("HTML", "*.html *.htm")])
            if name:
                path.set(name)

        ttk.Button(frame, text="选择文件…", command=choose).pack(anchor="w", pady=7)
        consent = tk.BooleanVar()
        ttk.Checkbutton(frame, text="我授权将此文件的变化同步到对应草稿", variable=consent).pack(anchor="w")

        def save():
            if not consent.get():
                messagebox.showerror("需要授权", "请先核对并授权此文件。", parent=dialog)
                return
            try:
                text = code.get().strip()
                origin, sid, _ = parse_code(text)
                file = Path(path.get())
                if not file.is_absolute():
                    raise ValueError
                if self.table.exists(sid):
                    messagebox.showerror("来源已连接", "请先移除该来源的本机连接。", parent=dialog)
                    return
            except PROFILE_ERRORS:
                messagebox.showerror("信息不完整", "请粘贴从 Studio 复制的完整配对码并选择文件。", parent=dialog)
                return
            if not messagebox.askyesno(
                "核对连接",
                f"请确认此地址与 Studio 显示的一致，且来自可信的配对页面。\n{origin}\n\n同步文件：{file.name}\n连接成功后原浏览器将停止采集此来源。",
                parent=dialog,
            ):
                return
            result = SimpleQueue()

            def prepare():
                try:
                    result.put(redeem(text, file))
                except (httpx.HTTPError, *PROFILE_ERRORS):
                    result.put(None)

            def finish():
                try:
                    data = result.get_nowait()
                except Empty:
                    dialog.after(150, finish)
                    return
                button.configure(state="normal", text="配对并开始同步")
                dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
                if not data:
                    messagebox.showerror(
                        "配对未完成", "请检查连接、文件名和配对码有效期。原配对未切换。", parent=dialog
                    )
                    return
                try:
                    windows.save_profile(self.directory, data)
                    restored = windows.load_profile(self.directory / (sid + ".dpapi"))
                    if restored != data:
                        raise ValueError
                    self.start(restored)
                except PROFILE_ERRORS:
                    messagebox.showerror("凭据保存失败", "请核对当前用户的凭据保护和目录权限。", parent=dialog)
                    return
                code.set("")
                dialog.destroy()

            button.configure(state="disabled", text="正在验证文件和配对码…")
            dialog.protocol("WM_DELETE_WINDOW", lambda: None)
            Thread(target=prepare, daemon=True).start()
            dialog.after(150, finish)

        button = ttk.Button(frame, text="配对并开始同步", command=save)
        button.pack(anchor="e", pady=8)

    def exit(self):
        for worker, _ in self.workers.values():
            worker.close()
        self.root.destroy()


def main():
    import win32con
    import win32gui

    try:
        existing = win32gui.FindWindow(windows.WINDOW_CLASS, windows.TITLE)
    except pywintypes.error:
        existing = 0
    if existing:
        win32gui.PostMessage(existing, win32con.WM_APP + 2, 0, 0)
        return
    root = tk.Tk()
    root.withdraw()
    directory = windows.data_directory()
    directory.mkdir(parents=True, exist_ok=True)
    window = Window(root, directory, windows.startup_path())
    try:
        tray = windows.Tray(window.show)
    except (OSError, pywintypes.error):
        tray = None
        root.protocol("WM_DELETE_WINDOW", root.iconify)
        messagebox.showwarning("托盘不可用", "关闭窗口将最小化到任务栏，仍会按计划检查。", parent=root)
    if not tray or "--background" not in sys.argv or not window.workers:
        window.show()
    try:
        root.mainloop()
    finally:
        if tray:
            tray.close()
