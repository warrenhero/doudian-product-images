"""处理入口：确保工作区就绪，然后按队列跑一轮（供定时任务调用）。

  python scripts/run_once.py                  # 处理 1 款后退出
  python scripts/run_once.py --max-tasks 3    # 最多处理 3 款
  python scripts/run_once.py --open-console   # 交互调用：同时打开统一控制台
  python scripts/run_once.py --root D:\\ange_doubao_workspace

首次运行会先自动建工作区、拷模板、装依赖；之后每次只做就绪检查。
"""

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from pipeline import console_launcher, workspace  # noqa: E402
from pipeline.config import load_config  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="商品图链路单次处理")
    parser.add_argument("--root", help="工作区目录；默认 D:\\ange_doubao_workspace 或 ~/ange_doubao_workspace")
    parser.add_argument("--max-tasks", type=int, default=1, help="本次最多处理几款（默认 1）")
    parser.add_argument("--open-console", action="store_true",
                        help="在浏览器打开统一控制台（交互调用用，定时任务不要带）")
    parser.add_argument("--no-console", action="store_true",
                        help="不启动统一控制台")
    args = parser.parse_args(argv)

    result = workspace.ensure_workspace(args.root, install_deps=True)
    if result.first_run:
        print(f"首次运行：工作区已创建于 {result.root}")
        for note in result.notes:
            print(f"- {note}")
    if not result.deps_ok:
        if not result.first_run:
            for note in result.notes:
                print(f"- {note}")
        return 1

    if not args.no_console:
        cfg = load_config(Path(result.config_path))
        url, state_name = console_launcher.ensure(cfg, Path(result.config_path), result.python)
        if url:
            note = "（端口被占用或启动失败）" if state_name == "unavailable" else ""
            print(f"统一控制台：{url}{note}")
            if args.open_console and state_name in ("running", "started"):
                marker = Path(result.config_path).parent / ".tmp" / ".console_opened"
                console_launcher.open_page(url, marker)

    command = [str(result.python or sys.executable), str(ROOT / "scripts" / "run.py"),
               "--config", str(result.config_path), "--once"]
    if args.max_tasks > 1:
        command += ["--max-tasks", str(args.max_tasks)]
    return subprocess.call(command)


if __name__ == "__main__":
    sys.exit(main())
