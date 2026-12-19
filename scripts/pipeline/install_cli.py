"""外部 CLI 安装：Node → 豆包 CLI → lark-cli。

安装命令以官网为准：
  豆包 CLI  https://www.doubao.com/work/docs/zh-cn/doubao-cli
           npm install -g @bytedance/doubao-cli --registry=https://registry.npmjs.org/
  lark-cli  https://www.feishu.cn/feishu-cli
           npx @larksuite/cli@latest install

豆包优先走官方源，失败回退国内镜像；lark-cli 用 npx 安装，装好后要重开窗口
才能在新的 PATH 里看到，因此会额外检查 ~/.lark-cli/bin 下的可执行文件。
所有外部调用经 run_fn 注入，命令一律走参数列表，不拼 shell 字符串。
"""

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from pipeline.proc import find_cli, no_window, portable_node_dirs, resolve_cli

RunFn = Callable[[list[str], int], tuple[int, str]]

SKILL_ROOT = Path(__file__).resolve().parents[2]
NODE_SCRIPT = SKILL_ROOT / "scripts" / "install_node.ps1"
NPM_LOG_RE = re.compile(r"([A-Za-z]:\\[^\r\n]*?npm-cache\\_logs\\[^\r\n]+?\.log)")

NPM_MIRROR = "https://registry.npmmirror.com"
NPM_OFFICIAL = "https://registry.npmjs.org/"
DOUBAO_PACKAGE = "@bytedance/doubao-cli"
LARK_PACKAGE = "@larksuite/cli@latest"
NODE_WINGET_ID = "OpenJS.NodeJS.LTS"


@dataclass
class CliReport:
    """安装结果：installed 新装的、ok 已可用的、failed 失败的、notes 给用户看的提示。"""

    installed: list[str] = field(default_factory=list)
    ok: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _run(cmd: list[str], timeout: int = 900) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout,
                              creationflags=no_window())
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except OSError as exc:
        return 127, str(exc)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def has(name: str) -> bool:
    return find_cli(name) is not None


def _cli(*names: str) -> str | None:
    """按候选名查找已安装的命令（Windows 上 npm 装出来的是 .cmd）。"""
    for name in names:
        found = find_cli(name)
        if found:
            return found
    return None


def _prepend_node_path() -> None:
    """便携 Node 装到 LOCALAPPDATA 后，让当前进程里的 npm/doubao 子进程也能找到 node。"""
    folder = next((item for item in portable_node_dirs()
                   if (item / "node.exe").is_file()), None)
    if folder is None:
        return
    current = os.environ.get("PATH", "")
    if str(folder).lower() not in current.lower():
        os.environ["PATH"] = str(folder) + os.pathsep + current


def ensure_node(report: CliReport, run: RunFn = _run) -> None:
    """缺 Node 时先装便携版（免管理员、国内镜像），失败再退回 winget。"""
    _prepend_node_path()
    if has("node") and has("npm"):
        report.ok.append("Node")
        return
    last = ""
    if NODE_SCRIPT.is_file():
        code, output = run([
            resolve_cli("powershell"), "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(NODE_SCRIPT),
        ], 1800)
        last = output.strip()[-200:]
        _prepend_node_path()
        if code == 0 and has("node") and has("npm"):
            report.installed.append("Node")
            return
    if not has("winget"):
        report.failed.append("Node")
        report.notes.append("Node 自动安装未成功；请点「一键安装」重试，或让豆包工作修复安装环境。"
                            + (f"（{last}）" if last else ""))
        return
    code, output = run([
        resolve_cli("winget"), "install", "--id", NODE_WINGET_ID, "-e", "--silent",
        "--accept-source-agreements", "--accept-package-agreements",
    ], 1800)
    if code == 0 and (has("node") or has("npm")):
        report.installed.append("Node")
    else:
        report.failed.append("Node")
        report.notes.append(f"Node 安装未成功：{output.strip()[-200:]}")


def _runs(path: str, run: RunFn) -> bool:
    """命令能实际启动才算装好：只看 shim 存在会漏掉没落盘的包。"""
    code, _ = run([path, "--version"], 60)
    return code == 0


def _npm_log_tail(output: str) -> str:
    """npm 把细节写在 debug 日志里；失败时取日志末尾几行，便于定位 errno。"""
    match = NPM_LOG_RE.search(output)
    if not match:
        return ""
    try:
        lines = Path(match.group(1)).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-12:])[-600:]


def _low_disk() -> bool:
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return False
    try:
        return shutil.disk_usage(local).free < 3 * 1024 ** 3
    except OSError:
        return False


def ensure_doubao(report: CliReport, run: RunFn = _run) -> None:
    """缺豆包 CLI 时按官网命令安装：官方源优先，失败回退国内镜像。

    已存在 shim 但跑不起来（包文件缺失）时先卸载再重装。
    """
    doubao = _cli("doubao", "doubao.cmd")
    if doubao and _runs(doubao, run):
        report.ok.append("豆包 CLI")
        return
    npm = _cli("npm", "npm.cmd")
    if npm is None:
        report.failed.append("豆包 CLI")
        report.notes.append("Node.js / npm 尚未就绪，无法自动安装豆包 CLI；请点「一键安装」重试，或让豆包工作修复安装环境。")
        return
    if doubao:
        run([npm, "uninstall", "-g", DOUBAO_PACKAGE], 600)
    if _low_disk():
        report.notes.append("注意：C 盘可用空间不足 3GB，豆包 CLI 下载约 214MB、解压后需要 2GB 左右。")
    last = ""
    detail = ""
    for registry in (NPM_OFFICIAL, NPM_MIRROR):
        code, output = run([
            npm, "install", "-g", DOUBAO_PACKAGE, f"--registry={registry}",
            "--no-audit", "--no-fund", "--foreground-scripts",
        ], 1800)
        doubao = _cli("doubao", "doubao.cmd")
        if code == 0 and doubao and _runs(doubao, run):
            report.installed.append("豆包 CLI")
            return
        last = output.strip()[-600:]
        detail = _npm_log_tail(output) or last
    report.failed.append("豆包 CLI")
    report.notes.append(f"豆包 CLI 安装未成功：{detail}")


def _lark_binary() -> Path | None:
    """npx 装完后常见位置是 ~/.lark-cli/bin，直接查文件，绕开 PATH 未刷新。"""
    for name in ("lark-cli.exe", "lark-cli"):
        path = Path.home() / ".lark-cli" / "bin" / name
        if path.exists():
            return path
    return None


def ensure_lark(report: CliReport, run: RunFn = _run) -> None:
    """缺 lark-cli 时按官网命令安装；装好后需重开窗口才能进入 PATH。"""
    if _cli("lark-cli", "lark-cli.cmd"):
        report.ok.append("lark-cli")
        return
    npx = _cli("npx", "npx.cmd")
    if npx is None:
        report.failed.append("lark-cli")
        report.notes.append("Node.js / npx 尚未就绪，无法自动安装 lark-cli；请点「一键安装」重试，或让豆包工作修复安装环境。")
        return
    code, output = run([npx, "--yes", LARK_PACKAGE, "install"], 1800)
    binary = _lark_binary()
    if code == 0 and (_cli("lark-cli", "lark-cli.cmd") or binary):
        report.installed.append("lark-cli")
        if not _cli("lark-cli", "lark-cli.cmd"):
            report.notes.append("lark-cli 已装好，但当前窗口还看不到；关闭并重新打开控制台后生效。")
        return
    report.failed.append("lark-cli")
    report.notes.append(f"lark-cli 安装未成功：{output.strip()[-200:]}"
                        "（官方说明：https://www.feishu.cn/feishu-cli）")


def ensure_all(run: RunFn = _run) -> CliReport:
    """按 Node → 豆包 → lark-cli 顺序补齐；单步失败不阻断后续。"""
    report = CliReport()
    ensure_node(report, run)
    ensure_doubao(report, run)
    ensure_lark(report, run)
    return report


def summary(report: CliReport) -> str:
    """一行结论，供控制台任务输出与日志使用。"""
    parts: list[str] = []
    if report.installed:
        parts.append("已安装：" + "、".join(report.installed))
    if report.ok:
        parts.append("已就绪：" + "、".join(report.ok))
    if report.failed:
        parts.append("未就绪：" + "、".join(report.failed))
    return "；".join(parts) if parts else "无需安装"
