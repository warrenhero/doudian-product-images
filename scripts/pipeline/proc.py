"""隐藏子进程控制台窗口。

控制台与执行器以 pythonw / DETACHED_PROCESS 运行，本身没有控制台；此时再启动
lark-cli、doubao、npm 这类控制台程序，Windows 会为子进程新建一个黑窗。
所有这类调用统一叠加 CREATE_NO_WINDOW，子进程复用父进程的隐藏状态。
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def no_window(flags: int = 0) -> int:
    """在 Windows 上叠加 CREATE_NO_WINDOW；其他平台原样返回 flags。"""
    if sys.platform == "win32":
        return flags | _CREATE_NO_WINDOW
    return flags


def _extra_cli_dirs() -> list[Path]:
    """npm 全局目录、lark-cli 与便携 Node 安装目录：装完还没刷新 PATH 时也能找到。"""
    appdata = os.environ.get("LOCALAPPDATA")
    dirs = [Path(appdata) / "ange_node" / "node"] if appdata else []
    roaming = os.environ.get("APPDATA")
    if roaming:
        dirs.append(Path(roaming) / "npm")
    return dirs + [Path.home() / ".lark-cli" / "bin"]


def find_cli(name: str) -> str | None:
    """查找命令行可执行文件：先 PATH，再查上面的固定目录。"""
    found = shutil.which(name)
    if found:
        return found
    # npm 全局目录同时生成无扩展名的 sh 脚本与 .cmd；Windows 上无扩展名文件
    # 不能直接执行，必须让 .exe/.cmd/.bat 优先。
    suffixes = (".exe", ".cmd", ".bat", "") if os.name == "nt" else ("",)
    for folder in _extra_cli_dirs():
        for suffix in suffixes:
            candidate = folder / f"{name}{suffix}"
            if candidate.is_file():
                return str(candidate)
    return None


def resolve_cli(name: str) -> str:
    """把命令名换成可直接执行的真实路径；找不到时原样返回。

    Windows 上 npm/npx 只有 .CMD shim，subprocess 传裸名会报 WinError 2。
    """
    return find_cli(name) or name
