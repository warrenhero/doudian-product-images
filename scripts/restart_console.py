"""重启统一控制台：优雅停止执行器 → 结束旧控制台 → 拉起新控制台。

  python scripts/restart_console.py --config <工作区>/config.yaml

执行器正在处理商品时最多等待 --wait 秒（默认 30）；仍未退出则不重启，
避免中断当前款。重启前执行器在运行的话，重启后会调用 /api/service/start
恢复，继续处理队列。旧的 console.py 进程被强制结束后不会弹窗，新进程用
pythonw + DETACHED 启动，同样没有控制台窗口。
"""

import argparse
import json
import os
import subprocess
import sys
import time
import traceback
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from pipeline import console_launcher  # noqa: E402
from pipeline.config import UNIFIED_PORT, load_config, resolve_paths  # noqa: E402
from pipeline.proc import no_window  # noqa: E402
from pipeline.service_manager import _pid_alive  # noqa: E402
from pipeline.workspace import default_config_path  # noqa: E402

CONSOLE = ROOT / "scripts" / "console.py"
PID_FILE = "service.pid"
STOP_FLAG = "service_stop.flag"
HEARTBEAT_FILE = "heartbeat.json"
HEARTBEAT_MAX_AGE = 120
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
LOG_NAME = "restart.log"
_log_path: Path | None = None


def _log(message: str) -> None:
    """同时打印到本窗口并追加到 restart.log，出问题时可回看每一步。"""
    print(message, flush=True)
    if _log_path is None:
        return
    try:
        with open(_log_path, "a", encoding="utf-8") as handle:
            handle.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
    except OSError:
        pass


def _process_table() -> dict[int, tuple[int, str]]:
    """一次查询拿到 PID -> (父 PID, 进程名)；失败返回空表。"""
    script = ("Get-CimInstance Win32_Process | ForEach-Object { "
              "\"$($_.ProcessId) $($_.ParentProcessId) $($_.Name)\" }")
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=20, creationflags=no_window(),
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    table: dict[int, tuple[int, str]] = {}
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), parts[2])
    return table


def _ancestor_ids(pid: int, parents: dict[int, int]) -> set[int]:
    """沿父进程链一路往上；遇到环或根就停。"""
    out: set[int] = set()
    seen = {pid}
    current = parents.get(pid, 0)
    while current and current not in seen:
        out.add(current)
        seen.add(current)
        current = parents.get(current, 0)
    return out


def _filter_pids(pids: list[int], exclude: set[int]) -> list[int]:
    """剔除脚本自己及其启动链上的进程，避免「自杀式重启」。"""
    return [pid for pid in pids if pid not in exclude]


def _is_python(name: str) -> bool:
    return (name or "").lower() in {"python.exe", "pythonw.exe"}


def _port_owner(port: int) -> int | None:
    """8765 的监听进程 PID；取不到返回 None。"""
    script = (f"$c = Get-NetTCPConnection -LocalPort {port} -State Listen "
              "-ErrorAction SilentlyContinue | Select-Object -First 1; "
              "if ($c) { [string]$c.OwningProcess }")
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=20, creationflags=no_window(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for line in (proc.stdout or "").splitlines():
        if line.strip().isdigit():
            return int(line.strip())
    return None


def _console_pids(config_path: Path | None = None) -> list[int]:
    """列出本机在跑的 console.py 进程；PowerShell 查询带隐藏窗口。

    只匹配 python/pythonw，并排除当前进程，避免把执行查询的 PowerShell 本身也列进来。
    除本目录的 console.py 外，也认「console.py + 同一个 config.yaml」的进程：
    开发机与安装目录各有一份时，只杀自己那份会留下旧实例继续占着 8765。
    """
    escaped = str(CONSOLE).replace("'", "''")
    extra = ""
    if config_path is not None:
        cfg_escaped = str(Path(config_path)).replace("'", "''")
        extra = (f" -or ($_.CommandLine -match 'console\\.py' -and "
                 f"$_.CommandLine -match [regex]::Escape('{cfg_escaped}'))")
    script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.Name -match '^(python|pythonw)\\.exe$' -and "
        f"($_.CommandLine -match [regex]::Escape('{escaped}'){extra}) -and "
        f"$_.ProcessId -ne {os.getpid()} }} | "
        "ForEach-Object { $_.ProcessId }"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
            creationflags=no_window(),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(line) for line in (proc.stdout or "").splitlines() if line.strip().isdigit()]


def _read_pid(staging: Path) -> int | None:
    try:
        return int((staging / PID_FILE).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _heartbeat_fresh(staging: Path) -> bool:
    try:
        return time.time() - (staging / HEARTBEAT_FILE).stat().st_mtime <= HEARTBEAT_MAX_AGE
    except OSError:
        return False


def _stop_executor(staging: Path, wait: float) -> tuple[bool, bool]:
    """请求执行器优雅停止。返回 (是否仍在运行, 停止前是否在运行)。"""
    pid = _read_pid(staging)
    if pid is None:
        if _heartbeat_fresh(staging):
            _log("检测到执行器心跳但找不到 PID 文件（可能是在终端里手动启动的）。")
            _log("请先结束该进程后再运行本脚本，避免重启后重复启动执行器。")
            return True, True
        return False, False
    if not _pid_alive(pid):
        return False, False
    try:
        (staging / STOP_FLAG).touch()
    except OSError as exc:
        raise RuntimeError(f"写入停止标记失败：{exc}") from exc
    _log("已请求执行器在当前款完成后停止，等待退出…")
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            _log("执行器已退出。")
            return False, True
        time.sleep(0.5)
    return True, True


def _stop_consoles(config_path: Path | None = None) -> list[int]:
    """结束所有旧控制台进程；返回仍未退出的 PID。"""
    table = _process_table()
    parents = {pid: ppid for pid, (ppid, _name) in table.items()}
    exclude = {os.getpid()} | _ancestor_ids(os.getpid(), parents)
    pids = _filter_pids(_console_pids(config_path), exclude)
    # 命令行匹配不到的旧实例（换了目录、相对路径启动等）：按 8765 端口占用者补上
    owner = _port_owner(UNIFIED_PORT)
    if owner and owner not in exclude and owner not in pids:
        name = table.get(owner, (0, ""))[1]
        if _is_python(name):
            pids.append(owner)
    if not pids:
        return []
    _log("正在结束旧控制台进程：" + "、".join(str(pid) for pid in pids))
    script = ("Stop-Process -Id " + ",".join(str(pid) for pid in pids)
              + " -Force -ErrorAction SilentlyContinue")
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                       capture_output=True, timeout=20, creationflags=no_window())
    except (OSError, subprocess.SubprocessError):
        pass
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        left = [pid for pid in pids if _pid_alive(pid)]
        if not left:
            _log("旧控制台已退出。")
            return []
        time.sleep(0.3)
    return [pid for pid in pids if _pid_alive(pid)]


def _start_executor(cfg) -> bool:
    """通过控制台接口恢复执行器；失败只提示，不影响重启结果。"""
    url = f"http://127.0.0.1:{UNIFIED_PORT}/api/service/start"
    if console_launcher.token_required(cfg):
        token = console_launcher.console_token(cfg)
        if token:
            url += "?token=" + urllib.parse.quote(token)
    request = urllib.request.Request(
        url, data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
    try:
        with _OPENER.open(request, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
    except Exception as exc:
        _log(f"执行器未能自动恢复：{exc}")
        _log("请在控制台页面点「启动执行器」。")
        return False
    return bool(data.get("ok"))


def _run(cfg, config_path: Path, staging: Path, wait: float) -> int:
    _log(f"开始重启：配置 {config_path}")
    still_running, was_running = _stop_executor(staging, wait)
    if still_running:
        _log(f"执行器 {wait:g} 秒内未退出，仍在处理商品。")
        _log("为避免中断当前款，本次不重启；处理完成后重新运行本脚本即可。")
        return 2

    left = _stop_consoles(config_path)
    if left:
        _log("未能结束控制台进程：" + "、".join(str(pid) for pid in left))
        _log("请手动结束后再运行本脚本。")
        return 1

    _log("正在启动新控制台…")
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    python = str(pythonw if pythonw.exists() else Path(sys.executable))
    url, state = console_launcher.ensure(cfg, config_path, python)
    if state not in ("started", "running"):
        owner = _port_owner(UNIFIED_PORT)
        _log(f"控制台启动失败（{state}）：8765 可能被其它程序占用"
             + (f"（占用 PID {owner}）" if owner else "")
             + f"；详见 {staging / 'console.log'}")
        return 1
    _log(f"控制台已重启：{url}")

    if was_running:
        if _start_executor(cfg):
            _log("执行器已恢复运行。")
        else:
            _log("执行器未恢复；需要继续处理请在控制台页面点「启动执行器」。")
    else:
        _log("执行器重启前未在运行，未自动启动。")
    _log("重启完成。")
    return 0


def main(argv: list[str] | None = None) -> int:
    global _log_path
    parser = argparse.ArgumentParser(description="重启商品图统一控制台")
    parser.add_argument("--config", help="工作区 config.yaml")
    parser.add_argument("--wait", type=float, default=30.0,
                        help="等待执行器退出当前款的秒数（默认 30）")
    args = parser.parse_args(argv)

    config_path = (Path(args.config) if args.config else default_config_path()).resolve()
    try:
        cfg = resolve_paths(load_config(config_path), REPO_ROOT)
    except Exception as exc:
        print(f"读取配置失败：{exc}", flush=True)
        return 1
    staging = Path(cfg.staging_root)
    try:
        staging.mkdir(parents=True, exist_ok=True)
        _log_path = staging / LOG_NAME
        if _log_path.exists() and _log_path.stat().st_size > 512 * 1024:
            _log_path.replace(_log_path.with_name(LOG_NAME + ".1"))
    except OSError:
        _log_path = None
    try:
        return _run(cfg, config_path, staging, args.wait)
    except Exception:
        traceback.print_exc()
        _log("重启失败（异常）：\n" + traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
