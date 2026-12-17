"""兼容入口：逐图审核已并入统一控制台（固定 8765），这里直接启动控制台。

旧版单独审核看板与重复的 HTTP 路由已移除，避免两套实现行为漂移。
  python scripts/review_server.py [--config <工作区>/config.yaml]
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import console  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="审核页已并入统一控制台")
    parser.add_argument("--config", help="工作区 config.yaml")
    parser.add_argument("--port", type=int, help="已弃用：控制台固定使用 8765")
    parser.add_argument("--token", help="已弃用：审核走控制台访问口令")
    args, _unknown = parser.parse_known_args(argv)
    if args.token:
        print("审核链接已并入统一控制台，请直接打开控制台「逐图审核」页。")
        return 1
    print("逐图审核已并入统一控制台（固定 8765），正在启动控制台…")
    forwarded = ["--no-tray"]
    if args.config:
        forwarded += ["--config", args.config]
    return console.main(forwarded)


if __name__ == "__main__":
    sys.exit(main())
