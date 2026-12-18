"""统一命令行入口：安装、启动/停止/重启、状态、日志、自检、单次处理。

  python scripts/app.py install [--root <工作区>]
  python scripts/app.py start [--config <工作区>/config.yaml] [--no-tray] [--no-open]
  python scripts/app.py stop [--config ...]
  python scripts/app.py restart [--config ...] [--wait 30]
  python scripts/app.py status [--config ...]
  python scripts/app.py open [--config ...]
  python scripts/app.py logs [--config ...] [--lines 50]
  python scripts/app.py doctor [--root ...] [--json]
  python scripts/app.py run-once [--root ...] [--max-tasks 1] [--open-console]

日常快捷方式由根目录 bat 转发到这里，bat 只负责找到 Python。
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))


def _install(args) -> int:
    import console_url
    import install_all
    from pipeline import workspace

    argv: list[str] = []
    if args.root:
        argv += ["--root", args.root]
    if args.no_cli:
        argv += ["--no-cli"]
    code = install_all.main(argv)
    if code != 0:
        return code

    root = Path(args.root).resolve() if args.root else workspace.default_root()
    script = ROOT / "scripts" / "install_tasks.ps1"
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
           "-File", str(script), "-Apply", "-Workspace", str(root)]
    try:
        rc = subprocess.call(cmd)
    except OSError as exc:
        print(f"[!] 无法执行计划任务脚本：{exc}")
        rc = 1
    if rc != 0:
        print("[!] 计划任务注册失败，程序仍可手动启动。")
    print()
    print("控制台地址（手机和电脑连同一 Wi-Fi 可直接打开）：")
    config = root / "config.yaml"
    console_url.main(["--config", str(config)])
    print("安装完成。以后双击「启动控制台.bat」打开控制台。")
    return 0


def _doctor(args) -> int:
    import check_env

    argv = ["--no-install"]
    if args.root:
        argv += ["--root", args.root]
    if args.json:
        argv.append("--json")
    return check_env.main(argv)


def _run_once(args) -> int:
    import run_once

    argv: list[str] = ["--max-tasks", str(args.max_tasks)]
    if args.root:
        argv += ["--root", args.root]
    if args.open_console:
        argv.append("--open-console")
    if args.no_console:
        argv.append("--no-console")
    return run_once.main(argv)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="app", description="商品图自动处理统一入口")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("install", help="安装依赖、生成工作区并注册登录自启")
    p.add_argument("--root", help="工作区目录")
    p.add_argument("--no-cli", action="store_true", help="只装 Python 依赖，不处理外部 CLI")

    p = sub.add_parser("start", help="启动控制台（或打开已在运行的控制台）")
    p.add_argument("--config", help="工作区 config.yaml")
    p.add_argument("--no-tray", action="store_true", help="不显示托盘图标")
    p.add_argument("--no-open", action="store_true", help="只启动/检查，不打开浏览器")

    for name, help_text in (("stop", "退出控制台（当前款完成后退出）"),
                            ("restart", "重启控制台（当前款完成后重启）")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--config", help="工作区 config.yaml")
        p.add_argument("--wait", type=float, default=30.0,
                       help="等待操作完成的秒数（默认 30）")

    p = sub.add_parser("status", help="查看控制台、执行器与公网访问状态")
    p.add_argument("--config", help="工作区 config.yaml")

    p = sub.add_parser("open", help="在浏览器打开控制台")
    p.add_argument("--config", help="工作区 config.yaml")

    p = sub.add_parser("logs", help="查看控制台日志路径与最近内容")
    p.add_argument("--config", help="工作区 config.yaml")
    p.add_argument("--lines", type=int, default=50, help="显示最近多少行（0 只看路径）")

    p = sub.add_parser("doctor", help="环境自检")
    p.add_argument("--root", help="工作区目录")
    p.add_argument("--json", action="store_true", help="输出 JSON")

    p = sub.add_parser("run-once", help="单次处理（与控制台执行器互斥）")
    p.add_argument("--root", help="工作区目录")
    p.add_argument("--max-tasks", type=int, default=1, help="本次最多处理几款")
    p.add_argument("--open-console", action="store_true", help="同时打开控制台页面")
    p.add_argument("--no-console", action="store_true", help="不启动控制台")
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    if args.command == "install":
        return _install(args)
    if args.command == "doctor":
        return _doctor(args)
    if args.command == "run-once":
        return _run_once(args)

    from pipeline import lifecycle

    path = lifecycle.default_path(getattr(args, "config", None))
    if args.command == "start":
        code, _url = lifecycle.start(path, open_browser=not args.no_open,
                                     no_tray=args.no_tray)
        return code
    if args.command == "stop":
        return lifecycle.stop(path, wait=args.wait)
    if args.command == "restart":
        return lifecycle.restart(path, wait=args.wait)
    if args.command == "status":
        return lifecycle.status(path)
    if args.command == "open":
        return lifecycle.open_console(path)
    if args.command == "logs":
        return lifecycle.logs(path, lines=args.lines)
    return 1


if __name__ == "__main__":
    sys.exit(main())
