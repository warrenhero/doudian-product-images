"""首启建群入口：被 bootstrap 用虚拟环境解释器调用，避免系统 Python 缺 PyYAML。

  python scripts/ensure_group.py --config <工作区>/config.yaml

成功或有提示时向 stdout 打一行中文说明，供 bootstrap 汇总；无事可做则不打任何内容。
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="首次运行创建飞书审核群")
    parser.add_argument("--config", required=True, help="工作区 config.yaml")
    args = parser.parse_args(argv)

    from pipeline.config import load_config
    from pipeline.feishu_group import ensure_group

    path = Path(args.config)
    cfg = load_config(path)
    result = ensure_group(cfg, path)
    if result.note:
        print(result.note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
