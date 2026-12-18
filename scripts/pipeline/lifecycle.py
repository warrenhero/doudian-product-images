"""控制台生命周期操作：启动 / 停止 / 重启 / 状态 / 日志 / 打开页面。

启动统一经 supervisor 托管（控制台、托盘、临时隧道），重启通过控制台 HTTP 接口
请求自退出（约定退出码 42），由 supervisor 重新拉起，不再由外部脚本轮询拼装。
"""

from __future__ import annotations

import time
from pathlib import Path

from . import console_launcher, tray
from .config import load_config, resolve_paths
from .state_paths import CONSOLE_LOG, SUPERVISOR_LOG, state_file
from .workspace import default_config_path

ROOT = Path(__file__).resolve().parents[2]
START_TIMEOUT = 25.0
RESTART_WAIT = 30.0
STOP_WAIT = 10.0


def load_resolved(path: Path):
    return resolve_paths(load_config(Path(path)), ROOT)


def _up(cfg) -> bool:
    return any(console_launcher.is_up(url) for url in console_launcher.probe_urls(cfg))


def start(config_path: Path, *, open_browser: bool = True, no_tray: bool = False,
          python: str | None = None) -> tuple[int, str]:
    """启动或打开控制台；已在运行则只补托盘并打开页面。返回 (退出码, 链接)。"""
    path = Path(config_path).resolve()
    if not path.exists():
        print(f"配置文件不存在：{path}")
        return 1, ""
    cfg = load_resolved(path)
    url = console_launcher.access_url(cfg)
    marker = path.parent / ".tmp" / ".console_opened"
    if _up(cfg):
        if not no_tray:
            tray.ensure_running(cfg, path, python)
        if open_browser:
            console_launcher.open_page(url, marker, cooldown=0)
        print(f"控制台已经在运行，已打开页面：{url}")
        return 0, url

    if not console_launcher.spawn_supervisor(path, python):
        print("控制台启动失败：无法拉起后台进程")
        return 1, url
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        if _up(cfg):
            if not no_tray:
                tray.ensure_running(cfg, path, python)
            if open_browser:
                console_launcher.open_page(url, marker, cooldown=0)
            print(f"控制台已在后台启动，可以关闭这个窗口。\n页面：{url}")
            return 0, url
        time.sleep(0.3)
    log = state_file(cfg, CONSOLE_LOG)
    print(f"控制台启动失败，请查看日志：{log}")
    return 1, url


def stop(config_path: Path, *, wait: float = STOP_WAIT) -> int:
    """请求控制台优雅退出（当前款完成后退出）。"""
    path = Path(config_path).resolve()
    if not path.exists():
        print(f"配置文件不存在：{path}")
        return 1
    cfg = load_resolved(path)
    if not _up(cfg):
        print("控制台未运行。")
        return 0
    try:
        console_launcher.api_post(cfg, "/api/console/stop")
    except Exception as exc:
        print(f"请求停止失败：{exc}")
        return 1
    deadline = time.monotonic() + max(0.0, wait)
    while time.monotonic() < deadline:
        if not _up(cfg):
            print("控制台已退出。")
            return 0
        time.sleep(0.3)
    print("已请求控制台退出：当前款完成后自动退出。")
    return 0


def restart(config_path: Path, *, wait: float = RESTART_WAIT,
            python: str | None = None) -> int:
    """请求控制台重启，并等待新进程（boot_id 变化）确认重启完成。"""
    path = Path(config_path).resolve()
    if not path.exists():
        print(f"配置文件不存在：{path}")
        return 1
    cfg = load_resolved(path)
    if not _up(cfg):
        print("控制台当前未运行，直接启动…")
        code, _url = start(path, open_browser=False, python=python)
        return code
    try:
        info = console_launcher.api_get(cfg, "/api/console/info")
    except Exception:
        info = {}
    old_boot = str(info.get("boot_id") or "")
    supervised = bool(info.get("supervised"))
    try:
        console_launcher.api_post(cfg, "/api/console/restart")
    except Exception as exc:
        print(f"请求重启失败：{exc}")
        return 1
    print("已请求重启：当前款完成后旧控制台会退出并自动拉起新进程…")

    saw_down = False
    deadline = time.monotonic() + max(0.0, wait)
    while time.monotonic() < deadline:
        time.sleep(0.3)
        up = _up(cfg)
        if not up:
            saw_down = True
            continue
        try:
            cur = console_launcher.api_get(cfg, "/api/console/info")
        except Exception:
            cur = {}
        new_boot = str(cur.get("boot_id") or "")
        if old_boot and new_boot and new_boot != old_boot:
            print("控制台已重启。")
            return 0
        if not old_boot and saw_down:
            print("控制台已重启。")
            return 0
        if not supervised and saw_down:
            # 非托管启动的控制台退出后不会有人拉起，这里补启 supervisor
            console_launcher.spawn_supervisor(path, python)
            if not old_boot:
                print("控制台已重启。")
                return 0
            old_boot = ""
            continue

    print(f"已安排重启：当前款完成后旧控制台退出并自动拉起。日志：{state_file(cfg, CONSOLE_LOG)}")
    return 0


def status(config_path: Path) -> int:
    path = Path(config_path).resolve()
    if not path.exists():
        print(f"配置文件不存在：{path}")
        return 1
    cfg = load_resolved(path)
    url = console_launcher.access_url(cfg)
    if not _up(cfg):
        print("控制台：未运行")
        print(f"链接：{url}")
        return 1
    print(f"控制台：运行中 {url}")
    try:
        info = console_launcher.api_get(cfg, "/api/console/info")
        print(f"进程：{info.get('pid')}（{'supervisor 托管' if info.get('supervised') else '独立运行'}）")
        if info.get("restarting"):
            print("状态：正在重启")
    except Exception:
        pass
    try:
        svc = console_launcher.api_get(cfg, "/api/service")
        running = "运行中" if svc.get("running") else "未运行（按需启动）"
        print(f"执行器：{running}；自动处理：{'开' if svc.get('auto_enabled') else '关'}；"
              f"队列：{svc.get('queue')}；当前：{svc.get('current') or '空闲'}")
    except Exception as exc:
        print(f"执行器状态读取失败：{exc}")
    try:
        tun = console_launcher.api_get(cfg, "/api/tunnel")
        state = "运行中" if tun.get("running") else ("已开启（启动中）" if tun.get("starting") else "未开启")
        print(f"公网访问：{state}；固定域名：{cfg.review.base_url or '未配置'}；"
              f"临时隧道：{tun.get('url') or '无'}")
    except Exception:
        pass
    return 0


def open_console(config_path: Path) -> int:
    path = Path(config_path).resolve()
    if not path.exists():
        print(f"配置文件不存在：{path}")
        return 1
    cfg = load_resolved(path)
    if not _up(cfg):
        print("控制台未运行，请先执行 start。")
        return 1
    url = console_launcher.access_url(cfg)
    marker = path.parent / ".tmp" / ".console_opened"
    console_launcher.open_page(url, marker, cooldown=0)
    print(url)
    return 0


def logs(config_path: Path, lines: int = 50) -> int:
    path = Path(config_path).resolve()
    if not path.exists():
        print(f"配置文件不存在：{path}")
        return 1
    cfg = load_resolved(path)
    log = state_file(cfg, CONSOLE_LOG)
    print(f"控制台日志：{log}")
    sup = state_file(cfg, SUPERVISOR_LOG)
    if sup.exists():
        print(f"supervisor 日志：{sup}")
    if log.exists() and lines > 0:
        try:
            text = log.read_text(encoding="utf-8", errors="replace").splitlines()
            for line in text[-lines:]:
                print(line)
        except OSError as exc:
            print(f"读取日志失败：{exc}")
    return 0


def default_path(config: str | None = None) -> Path:
    return Path(config).resolve() if config else default_config_path()
