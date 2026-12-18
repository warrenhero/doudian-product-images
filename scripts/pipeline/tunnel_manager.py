"""公网隧道生命周期：控制台启动时自动拉起 scripts/tunnel.py，也可在面板手动开关。

隧道进程写成独立子进程，地址由 tunnel.py 写入 ``staging/review_public_url.txt``，
发卡时自动优先使用。PID 与日志放在 staging 下，控制台重启后能识别仍在运行的隧道。
"""

import os
import re
import subprocess
import sys
import time
from pathlib import Path

from .state_paths import PUBLIC_URL_FILE, TUNNEL_LOG, TUNNEL_PID_FILE, state_root
from .proc import no_window


def local_now() -> float:
    """本地时钟秒（与 orchestrator.local_now 一致）；保持 supervisor 导入链不加载图像依赖。"""
    return time.time() - time.timezone

ROOT = Path(__file__).resolve().parents[2]

# cloudflared 每次收到请求都会追加一行访问日志（形如 `[200 OK] GET /api/service ...`），
# 它不是隧道状态，取「最后一行」当说明时会把这种噪音显示给用户。
_ACCESS_LOG_RE = re.compile(r"\b(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+/\S")
# 只有疑似报错的行才值当展示；启动信息、分享提示对用户没有意义。
_PROBLEM_RE = re.compile(
    r"error|fail|warn|refus|denied|blocked|timeout|timed out|not found|invalid",
    re.IGNORECASE)
# `AggregateError:`、`at xxx (file:1:1)` 这类没有上下文的行，展示出来只会让人更困惑。
_NO_CONTEXT_RE = re.compile(r"^(?:[A-Za-z]*Error:?|at\s+\S.*)$")


def _pid_alive(pid: int | None) -> bool:
    """跨平台判断 PID 是否仍存活；Windows 用 OpenProcess + STILL_ACTIVE。"""
    if not pid or int(pid) <= 0:
        return False
    pid = int(pid)
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class TunnelManager:
    """启动/停止公网隧道，并读取当前公网地址。"""

    def __init__(self, cfg, config_path: Path, *, python: str | None = None,
                 clock=local_now):
        self.cfg = cfg
        self.config_path = Path(config_path).resolve()
        self.staging = state_root(cfg)
        self.python = python or sys.executable
        self.clock = clock

    def _path(self, name: str) -> Path:
        return self.staging / name

    def _read_pid(self) -> int | None:
        try:
            return int(self._path(TUNNEL_PID_FILE).read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None

    def _write_pid(self, pid: int) -> None:
        self.staging.mkdir(parents=True, exist_ok=True)
        self._path(TUNNEL_PID_FILE).write_text(str(int(pid)), encoding="utf-8")

    def _clear_pid(self) -> None:
        try:
            self._path(TUNNEL_PID_FILE).unlink(missing_ok=True)
        except OSError:
            pass

    def public_url(self) -> str:
        try:
            return self._path(PUBLIC_URL_FILE).read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def url_file(self) -> Path:
        return self._path(PUBLIC_URL_FILE)

    def status(self) -> dict:
        pid = self._read_pid()
        running = _pid_alive(pid)
        url = self.public_url() if running else ""
        detail = ""
        try:
            lines = [line.strip() for line in
                     self._path(TUNNEL_LOG).read_text(encoding="utf-8",
                                                      errors="replace").splitlines()
                     if line.strip()]
        except OSError:
            lines = []
        for line in reversed(lines):
            if _ACCESS_LOG_RE.search(line) or _NO_CONTEXT_RE.search(line):
                continue
            if _PROBLEM_RE.search(line):
                detail = line[:200]
                break
        return {
            "running": running,
            "starting": running and not url,
            "url": url,
            "pid": pid if running else None,
            "provider": self.cfg.review.tunnel_provider,
            "enabled": self.cfg.review.tunnel_enabled,
            "detail": detail,
        }

    def start(self) -> dict:
        if self.status()["running"]:
            return self.status()
        if not self.config_path.is_file():
            raise FileNotFoundError(f"配置文件不存在：{self.config_path}")
        self.staging.mkdir(parents=True, exist_ok=True)
        try:
            self._path(PUBLIC_URL_FILE).unlink(missing_ok=True)
        except OSError:
            pass
        command = [str(self.python), str(ROOT / "scripts" / "tunnel.py"),
                   "--config", str(self.config_path),
                   "--provider", self.cfg.review.tunnel_provider]
        flags = 0
        if os.name == "nt":
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        env = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")
        log = open(self._path(TUNNEL_LOG), "ab")
        try:
            proc = subprocess.Popen(
                command, cwd=str(ROOT), stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, env=env,
                creationflags=no_window(flags), close_fds=True,
            )
        finally:
            log.close()
        self._write_pid(proc.pid)
        return self.status()

    def stop(self) -> dict:
        pid = self._read_pid()
        if pid and _pid_alive(pid):
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                                   capture_output=True, timeout=15,
                                   creationflags=no_window())
                else:
                    os.kill(pid, 15)
            except (OSError, subprocess.SubprocessError):
                pass
        self._clear_pid()
        try:
            self._path(PUBLIC_URL_FILE).unlink(missing_ok=True)
        except OSError:
            pass
        return self.status()
