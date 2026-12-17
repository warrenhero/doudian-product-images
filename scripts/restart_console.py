"""重启统一控制台：优雅停止执行器 → 让旧控制台退出 → 拉起新进程并恢复执行器。

执行器现在运行在控制台进程内，不再需要枚举/强杀后台进程，全部通过控制台自己的
HTTP 接口完成：
  1. GET  /api/service          看执行器是否在跑（以及当前队列状态）
  2. POST /api/service/stop     请求优雅停止，等待当前款处理完成（最多 --wait 秒）
  3. POST /api/console/shutdown 让旧控制台退出
  4. 用 console_launcher.ensure 启动新控制台，并按需恢复执行器

  python scripts/restart_console.py --config <工作区>/config.yaml
"""

import argparse
import json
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

from pipeline import console_launcher, logging_setup  # noqa: E402
from pipeline.state_paths import CONSOLE_LOG, RESTART_LOG, state_file  # noqa: E402
from pipeline.config import UNIFIED_PORT, load_config  # noqa: E402
from pipeline.config import resolve_paths as resolve_config_paths  # noqa: E402
from pipeline.workspace import default_config_path  # noqa: E402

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


def _api(cfg, path: str, body: dict | None = None, timeout: float = 10.0) -> dict:
    """调用控制台本机接口；返回响应的 JSON（空响应按空字典处理）。"""
    url = f"http://127.0.0.1:{UNIFIED_PORT}{path}"
    if console_launcher.token_required(cfg):
        token = console_launcher.console_token(cfg)
        if token:
            url += "?token=" + urllib.parse.quote(token)
    data = json.dumps(body if body is not None else {}).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"},
        method="POST")
    with _OPENER.open(request, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8") or "{}"
    return json.loads(raw)


def _service_status(cfg) -> dict:
    """读取执行器状态；GET /api/service 直接返回状态字典。"""
    url = f"http://127.0.0.1:{UNIFIED_PORT}/api/service"
    if console_launcher.token_required(cfg):
        token = console_launcher.console_token(cfg)
        if token:
            url += "?token=" + urllib.parse.quote(token)
    with _OPENER.open(url, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def _wait_until(predicate, timeout: float, interval: float = 0.3) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(interval)
    try:
        return bool(predicate())
    except Exception:
        return False


def _stop_executor(cfg, wait: float) -> tuple[bool, bool]:
    """请求执行器优雅停止。返回 (是否仍在运行, 停止前是否在运行)。"""
    was_running = bool(_service_status(cfg).get("running"))
    if not was_running:
        return False, False
    _api(cfg, "/api/service/stop", {})
    _log("已请求执行器在当前款完成后停止，等待退出…")
    still_running = not _wait_until(
        lambda: not _service_status(cfg).get("running"), timeout=wait)
    if still_running:
        return True, True
    _log("执行器已退出。")
    return False, True


def _shutdown_console(cfg) -> bool:
    """让旧控制台退出；返回是否已确认端口释放。"""
    try:
        _api(cfg, "/api/console/shutdown", {})
    except Exception:
        pass
    _log("正在等待旧控制台退出…")
    down = _wait_until(
        lambda: not any(console_launcher.is_up(url) for url in console_launcher.probe_urls(cfg)),
        timeout=15)
    if down:
        _log("旧控制台已退出。")
    return down


def _start_executor(cfg) -> bool:
    """通过控制台接口恢复执行器；失败只提示，不影响重启结果。"""
    try:
        data = _api(cfg, "/api/service/start", {})
    except Exception as exc:
        _log(f"执行器未能自动恢复：{exc}")
        _log("请在控制台页面点「启动执行器」。")
        return False
    return bool(data.get("ok"))


def _run(cfg, config_path: Path, staging: Path, wait: float) -> int:
    _log(f"开始重启：配置 {config_path}")
    if not any(console_launcher.is_up(url) for url in console_launcher.probe_urls(cfg)):
        _log("控制台当前未运行，直接启动新控制台…")
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        python = str(pythonw if pythonw.exists() else Path(sys.executable))
        url, state = console_launcher.ensure(cfg, config_path, python)
        if state not in ("started", "running"):
            _log(f"控制台启动失败（{state}）；详见 {state_file(cfg, CONSOLE_LOG)}")
            return 1
        _log(f"控制台已启动：{url}")
        return 0

    try:
        still_running, was_running = _stop_executor(cfg, wait)
    except Exception as exc:
        _log(f"停止执行器失败：{exc}")
        return 1
    if still_running:
        _log(f"执行器 {wait:g} 秒内未退出，仍在处理商品。")
        _log("为避免中断当前款，本次不重启；处理完成后重新运行本脚本即可。")
        return 2

    if not _shutdown_console(cfg):
        _log("旧控制台未能退出，请手动结束后再运行本脚本。")
        return 1

    _log("正在启动新控制台…")
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    python = str(pythonw if pythonw.exists() else Path(sys.executable))
    url, state = console_launcher.ensure(cfg, config_path, python)
    if state not in ("started", "running"):
        _log(f"控制台启动失败（{state}）；详见 {state_file(cfg, CONSOLE_LOG)}")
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
        cfg = resolve_config_paths(load_config(config_path), REPO_ROOT)
    except Exception as exc:
        print(f"读取配置失败：{exc}", flush=True)
        return 1
    staging = Path(cfg.staging_root)
    try:
        staging.mkdir(parents=True, exist_ok=True)
        _log_path = state_file(cfg, RESTART_LOG)
        logging_setup.rotate_log(_log_path, 512 * 1024)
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
