"""Deterministic source distribution. A fixed allowlist excludes instance data."""

import json
import zipfile
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from . import COLLECTOR_VERSION

LAUNCHER = """@echo off
setlocal
set PYTHONUTF8=1
cd /d "%~dp0"
py -3.12 --version >nul 2>nul
if errorlevel 1 (
  echo Install official Python 3.12 for Windows with Tcl/Tk and the Python launcher.
  pause
  exit /b 1
)
if not exist .venv\\Scripts\\python.exe py -3.12 -m venv .venv
if errorlevel 1 exit /b 1
.venv\\Scripts\\python.exe -m pip install --require-hashes -r requirements.lock.txt
if errorlevel 1 (
  echo Dependency setup failed. No source folder has been collected.
  pause
  exit /b 1
)
.venv\\Scripts\\pythonw.exe -m packages.collector.agent_gui
"""
RESIDENT_LAUNCHER = LAUNCHER.replace(
    ".venv\\Scripts\\python.exe -m pip install",
    r"""if exist .venv\resident.lock (
  fc /b requirements.lock.txt .venv\resident.lock >nul
  if not errorlevel 1 goto resident
)
.venv\Scripts\python.exe -m pip install""",
).replace(
    ".venv\\Scripts\\pythonw.exe -m packages.collector.agent_gui",
    r"""copy /y requirements.lock.txt .venv\resident.lock >nul
:resident
.venv\Scripts\pythonw.exe -I resident.pyw""",
)
RESIDENT_ENTRY = """import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from packages.collector.resident_gui import main

if __name__ == "__main__":
    main()
"""

README = f"""# VKS {COLLECTOR_VERSION} 本机只读采集 Agent

## Windows 常驻采集

安装官方 Python 3.12（含 Tcl/Tk 和 py 启动器），解压到本人可写且不会移动的目录。双击 start-resident.cmd，首次安装需要网络。
先确认已配置固定 HTTPS 设备入口并启用 VKS_RESIDENT_SYNC。私有 Site 登录地址不能代替设备入口。
在 Studio 的资料同步中选择未配对的手册或原型来源，打开 Windows 常驻采集。输入 HTML 文件名并生成配对信息。
在客户端点“添加文件”，单独填写可信采集地址，粘贴配对信息并选择同名文件。设备密钥仅存于本机当前用户的加密记录，请及时清除剪贴板。
可勾选登录自启。关闭窗口后从托盘重新打开。移除本机连接前请在 Studio 的设备与记录中解绑。卸载前取消自启并退出。

## 原有手动采集器

1. 在个人安装目录解压，不要覆盖业务仓库。安装官方 Python 3.12（包含 Tcl/Tk 与 py 启动器）。
2. 双击 start-windows.cmd；首次按带哈希的锁文件安装依赖。支持目录、本机 Git ref、SVN 固定数字 revision；Git/SVN 客户端由用户预先安装。
3. 在 VKS 项目设置创建仅有本项目 knowledge:read、source:read、source:import 的专用令牌。填写站点、项目与稳定来源，选择目录并勾选本次授权。
4. 可先预览，再同步。每次固定内容/版本，忽略链接、目录联接、秘密与构建目录；不执行资料中的脚本或 hooks。待服务器任务成功才推进游标，断网按原回执恢复。
5. 周期检查只在本程序打开且本会话明确勾选时运行，关闭后停止；下次打开需重新输入令牌并授权。凭据只在内存，授权配置、原始待上传包与回执位于用户目录 .vks/collector/。
6. 空目标会建立独立草稿；合入既有草稿需选择该草稿，已发布版本不可写入。流程、关系与文档直接保存在目标版本。

源码清单和 SHA-256 在 distribution-manifest.json。Mac/Linux 可在相同依赖环境运行 python -m packages.collector.agent_gui；Windows 原生文件句柄测试与跨平台核心测试分别执行，不能互相替代。
"""


def distribution(root=None):
    root = Path(root or Path(__file__).resolve().parents[2]).resolve()
    files = {"start-windows.cmd": LAUNCHER.replace("\n", "\r\n").encode(), "README.md": README.encode()}
    files["start-resident.cmd"] = RESIDENT_LAUNCHER.replace("\n", "\r\n").encode()
    files["resident.pyw"] = RESIDENT_ENTRY.encode()
    paths = [
        *root.joinpath("packages").rglob("*.py"),
        *root.joinpath("packages/contracts").glob("*.json"),
        root / "deploy/requirements.lock.txt",
    ]
    for path in sorted(paths):
        relative = path.relative_to(root)
        if (
            path.is_symlink()
            or not path.resolve().is_relative_to(root)
            or any(part.startswith(".") or part == "__pycache__" for part in relative.parts)
        ):
            continue
        name = "requirements.lock.txt" if path.name == "requirements.lock.txt" else relative.as_posix()
        files[name] = path.read_bytes()
    manifest = {
        "version": COLLECTOR_VERSION,
        "files": [
            {"path": name, "size_bytes": len(raw), "sha256": sha256(raw).hexdigest()}
            for name, raw in sorted(files.items())
        ],
    }
    files["distribution-manifest.json"] = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
    output = BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as z:
        for name, raw in sorted(files.items()):
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            z.writestr(info, raw)
    return output.getvalue()
