"""独立托盘进程入口：由 supervisor / 启动器后台拉起，退出托盘不影响控制台服务。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from pipeline import tray  # noqa: E402
from pipeline.config import load_config, resolve_paths  # noqa: E402
from pipeline.workspace import default_config_path  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="商品图控制台托盘")
    parser.add_argument("--config", help="工作区 config.yaml")
    args = parser.parse_args(argv)
    path = (Path(args.config).resolve() if args.config else default_config_path())
    if not path.exists():
        return 1
    try:
        cfg = resolve_paths(load_config(path), ROOT)
    except Exception:
        return 1
    return tray.run_app(cfg, path)


if __name__ == "__main__":
    sys.exit(main())
