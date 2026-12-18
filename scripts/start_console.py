"""启动控制台（兼容入口）：转发到统一入口 app.py start。

实际逻辑在 `pipeline/lifecycle.py`：后台拉起 supervisor，由 supervisor 托管
控制台、独立托盘与临时隧道。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="启动或打开商品图控制台")
    parser.add_argument("--config", help="工作区 config.yaml；默认取工作区默认位置")
    parser.add_argument("--no-tray", action="store_true", help="不显示托盘图标")
    args = parser.parse_args(argv)
    from pipeline import lifecycle
    from pipeline.workspace import default_root

    path = Path(args.config).resolve() if args.config else default_root() / "config.yaml"
    code, _url = lifecycle.start(path, open_browser=True, no_tray=args.no_tray)
    return code


if __name__ == "__main__":
    sys.exit(main())
