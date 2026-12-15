"""看门狗：计划任务每 2 分钟跑一次，控制台不响应就重新拉起。

计划任务不可用时也能用 `--loop 120` 常驻运行（供注册表开机自启使用）。

只做一件事——保证 8765 上的控制台进程活着。执行器由控制台自己的 ServiceManager
按运行窗口拉起，这里不越权。启动带防抖：120 秒内已经拉起过就不再重复启动，
避免控制台启动慢时被连续拉起多个实例。
"""

import argparse
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

START_COOLDOWN = 120
HEALTH_TIMEOUT = 3


def _health_ok(url: str) -> bool:
    """/healthz 免鉴权；连不上、超时、非 2xx 都算不健康。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"{url}/healthz", timeout=HEALTH_TIMEOUT) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def _log(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"{stamp} {text}\n")


def _start(console: Path, config: Path, log_path: Path) -> None:
    """以脱离进程的方式拉起控制台，输出追加到 watch.log，不继承当前控制台。"""
    # 优先用 pythonw：看门狗被 python.exe 手动拉起时，控制台也不该弹黑窗口
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    if exe.name.lower() != "pythonw.exe" and pythonw.exists():
        exe = pythonw
    try:
        if log_path.exists() and log_path.stat().st_size > 2 * 1024 * 1024:
            log_path.replace(log_path.with_name(log_path.name + ".1"))
    except OSError:
        pass
    stdout = open(log_path, "a", encoding="utf-8")
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(
        [str(exe), str(console), "--config", str(config)],
        cwd=str(console.parents[1]),
        stdin=subprocess.DEVNULL, stdout=stdout, stderr=stdout,
        creationflags=flags, close_fds=True,
    )


def _tick(config: Path) -> int:
    """检查一次并视情况拉起控制台；计划任务每次调用、常驻模式循环调用。"""
    from pipeline import console_launcher
    from pipeline.config import load_config, resolve_paths

    if not config.exists():
        return 0
    cfg = resolve_paths(load_config(config), ROOT.parent)
    port = cfg.console.port
    log_path = Path(cfg.staging_root) / "watchdog.log"
    # 监听具体局域网 IP 时 127.0.0.1 上并没有服务，必须按配置地址探活
    if any(_health_ok(url) for url in console_launcher.probe_urls(cfg)):
        return 0

    stale = log_path.with_name("watchdog.start")
    now = time.time()
    try:
        last = float(stale.read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        last = 0.0
    if now - last < START_COOLDOWN:
        return 0

    _log(log_path, f"控制台 {port} 无响应，重新拉起")
    stale.write_text(str(now), encoding="utf-8")
    _start(ROOT / "scripts" / "console.py", config, Path(cfg.staging_root) / "console.log")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="控制台看门狗")
    parser.add_argument("--config", help="工作区 config.yaml；默认取工作区默认位置")
    parser.add_argument("--loop", type=int, metavar="SECONDS",
                        help="常驻运行：每隔 N 秒检查一次（注册表开机自启用）")
    args = parser.parse_args(argv)

    from pipeline.workspace import default_root

    config = Path(args.config) if args.config else default_root() / "config.yaml"
    if args.loop:
        while True:
            try:
                _tick(config)
            except Exception:  # 常驻模式不能因单次异常退出
                pass
            time.sleep(max(args.loop, 30))
    return _tick(config)


if __name__ == "__main__":
    raise SystemExit(main())
