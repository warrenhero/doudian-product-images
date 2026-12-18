"""重启控制台（兼容入口）：转发到统一入口 app.py restart。

通过控制台 HTTP 接口请求自退出（退出码 42），由 supervisor 重新拉起；
不再由本脚本轮询拼装停执行器、关服务、等端口、拉起新进程。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="重启商品图统一控制台")
    parser.add_argument("--config", help="工作区 config.yaml")
    parser.add_argument("--wait", type=float, default=30.0,
                        help="等待新控制台确认重启完成的秒数（默认 30）")
    args = parser.parse_args(argv)
    from pipeline import lifecycle

    path = lifecycle.default_path(args.config)
    return lifecycle.restart(path, wait=args.wait)


if __name__ == "__main__":
    sys.exit(main())
