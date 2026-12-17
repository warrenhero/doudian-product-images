"""双击「启动控制台」的入口：控制台已在跑就开页面，否则后台拉起再开页面。

后台启动用 `pythonw`（无黑窗口），输出写到 `<staging>/console.log`。
启动完成后本脚本立即退出，不需要一直开着命令行窗口；之后用右下角托盘图标操作。

  python scripts/start_console.py --config <工作区>/config.yaml
"""

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from pipeline import console_launcher, logging_setup  # noqa: E402
from pipeline.state_paths import CONSOLE_LOG, state_file  # noqa: E402
from pipeline.config import load_config, resolve_paths  # noqa: E402
from pipeline.workspace import default_root  # noqa: E402

START_TIMEOUT = 25.0


def _spawn(cfg, config_path: Path) -> Path:
    """用 pythonw 后台拉起控制台，输出追加到 console.log；返回日志路径。"""
    python = Path(sys.executable)
    pythonw = python.with_name("pythonw.exe")
    exe = pythonw if pythonw.exists() else python
    log = state_file(cfg, CONSOLE_LOG)
    log.parent.mkdir(parents=True, exist_ok=True)
    logging_setup.rotate_log(log)
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    with open(log, "ab") as handle:
        subprocess.Popen(
            [str(exe), str(ROOT / "scripts" / "console.py"),
             "--config", str(config_path)],
            cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=handle,
            stderr=subprocess.STDOUT, creationflags=flags, close_fds=True)
    return log


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="启动或打开商品图控制台")
    parser.add_argument("--config", help="工作区 config.yaml；默认取工作区默认位置")
    args = parser.parse_args(argv)

    path = (Path(args.config).resolve() if args.config
            else default_root() / "config.yaml")
    if not path.exists():
        print(f"配置文件不存在：{path}")
        return 1
    cfg = resolve_paths(load_config(path), REPO_ROOT)
    url = console_launcher.access_url(cfg)
    marker = path.parent / ".tmp" / ".console_opened"

    if any(console_launcher.is_up(probe) for probe in console_launcher.probe_urls(cfg)):
        console_launcher.open_page(url, marker, cooldown=0)
        print(f"控制台已经在运行，已打开页面：{url}")
        return 0

    log = _spawn(cfg, path)
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        if any(console_launcher.is_up(probe) for probe in console_launcher.probe_urls(cfg)):
            console_launcher.open_page(url, marker, cooldown=0)
            print(f"控制台已在后台启动，可以关闭这个窗口。\n页面：{url}")
            return 0
        time.sleep(0.3)

    print(f"控制台启动失败，请查看日志：{log}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
