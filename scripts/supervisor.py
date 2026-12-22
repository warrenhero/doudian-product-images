"""极简 supervisor：拉起并守护控制台进程，同时管理临时隧道与托盘。

- 控制台以退出码 42 请求重启时重新拉起；其他退出码（含正常停止 0）直接结束。
- 临时隧道按 config.yaml 的 review.tunnel_enabled 期望状态启停；配置固定域名
  review.base_url 时自动停止临时隧道。控制台重启期间隧道保持运行，地址不变。
- 自身不写 PID/心跳文件，只持有子进程句柄。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SKILL_ROOT = ROOT.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import tray  # noqa: E402
from pipeline.config import load_config as load_config_file, resolve_paths  # noqa: E402
from pipeline.console_launcher import EXIT_RESTART  # noqa: E402
from pipeline.logging_setup import is_interactive, setup_logging  # noqa: E402
from pipeline.state_paths import SUPERVISOR_LOG  # noqa: E402
from pipeline.tunnel_manager import TunnelManager  # noqa: E402

POLL_SECONDS = 0.5
TUNNEL_RETRY_SECONDS = 5.0


def _log(text: str) -> None:
    print(f"[supervisor {time.strftime('%H:%M:%S')}] {text}", flush=True)


def _default_spawn(python: str | None, config_path: Path):
    exe = python or sys.executable
    env = os.environ.copy()
    env["PRODUCT_IMAGE_SUPERVISED"] = "1"
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return subprocess.Popen(
        [str(exe), str(ROOT / "console.py"), "--config", str(config_path)],
        cwd=str(SKILL_ROOT), stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
        close_fds=True,
    )


def _sync_tunnel(tunnel, cfg, now: float, state: dict) -> None:
    """按配置的期望状态维护临时隧道进程。"""
    if tunnel is None:
        return
    if hasattr(tunnel, "cfg"):
        tunnel.cfg = cfg
    review = getattr(cfg, "review", None)
    enabled = bool(getattr(review, "tunnel_enabled", False))
    fixed = str(getattr(review, "base_url", "") or "").strip()
    desired = enabled and not fixed
    try:
        running = bool(tunnel.status().get("running"))
    except Exception:
        return
    if desired and not running:
        if now - state["last_attempt"] >= TUNNEL_RETRY_SECONDS:
            state["last_attempt"] = now
            try:
                tunnel.start()
            except Exception as exc:
                _log(f"启动临时隧道失败：{exc!r}")
    elif not desired and running:
        try:
            tunnel.stop()
        except Exception as exc:
            _log(f"停止临时隧道失败：{exc!r}")


def run(config_path: Path, *, python: str | None = None, no_tray: bool = False,
        spawn_console=None, ensure_tray=None, make_tunnel=None,
        load_config=None, sleep=time.sleep, clock=time.monotonic,
        console_up=None) -> int:
    """supervisor 主循环；参数可注入便于测试。返回控制台最终退出码。"""
    config_path = Path(config_path).resolve()
    spawn_console = spawn_console or _default_spawn
    if load_config is None:
        load_config = lambda p: resolve_paths(load_config_file(p), SKILL_ROOT)
    cfg = load_config(config_path)
    if ensure_tray is None:
        ensure_tray = lambda c, p: tray.ensure_running(c, p, python)
    if make_tunnel is None:
        make_tunnel = lambda c, p: TunnelManager(c, p, python=python)
    if console_up is None:
        console_up = tray._console_up
    tunnel = make_tunnel(cfg, config_path)
    state = {"last_attempt": float("-inf")}
    try:
        while True:
            try:
                proc = spawn_console(python, config_path)
            except OSError as exc:
                _log(f"拉起控制台失败：{exc}")
                return 1
            tray_ensured = False
            while True:
                try:
                    cfg = load_config(config_path)
                except Exception:
                    pass  # 配置正在保存/暂时不可读时沿用上一份
                _sync_tunnel(tunnel, cfg, clock(), state)
                code = proc.poll()
                if code is not None:
                    break
                # 控制台可访问后再确保托盘：启动/重启较慢时旧托盘会被看门狗停掉，
                # 过早拉起会误以为已有托盘而不再补，最终一个图标都没有。
                if not no_tray and not tray_ensured and console_up(cfg):
                    tray_ensured = True
                    try:
                        ok = ensure_tray(cfg, config_path)
                        if ok is False:
                            _log("拉起托盘失败：无法启动托盘进程")
                    except Exception as exc:
                        _log(f"拉起托盘失败：{exc!r}")
                sleep(POLL_SECONDS)
            if code == EXIT_RESTART:
                _log("控制台请求重启，重新拉起")
                continue
            _log(f"控制台已退出（退出码 {code}）")
            return code
    finally:
        if tunnel is not None:
            try:
                if tunnel.status().get("running"):
                    tunnel.stop()
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="商品图控制台 supervisor")
    parser.add_argument("--config", required=True, help="工作区 config.yaml")
    parser.add_argument("--no-tray", action="store_true", help="不显示托盘图标")
    parser.add_argument("--python", help="拉起控制台使用的 Python 可执行文件")
    args = parser.parse_args(argv)
    config_path = Path(args.config).resolve()
    try:
        cfg = resolve_paths(load_config_file(config_path), SKILL_ROOT)
    except Exception as exc:
        sys.stderr.write(f"读取配置失败：{exc}\n")
        return 1
    if not is_interactive():
        setup_logging(cfg, log_name=SUPERVISOR_LOG)
    try:
        return run(config_path, python=args.python, no_tray=args.no_tray)
    except Exception:
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
