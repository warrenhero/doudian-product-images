"""打印控制台访问链接（带访问口令），供安装脚本最后一步直接发给用户。

  python scripts/console_url.py
  python scripts/console_url.py --config D:\\ange_doubao_workspace\\config.yaml
  python scripts/console_url.py --open   # 控制台已在运行时直接打开页面，退出码 2
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="打印控制台链接")
    parser.add_argument("--config", help="工作区 config.yaml；默认取工作区默认位置")
    parser.add_argument("--open", action="store_true",
                        help="控制台已在运行时直接在浏览器打开；退出码 2 表示已在运行")
    args = parser.parse_args(argv)

    from pipeline.config import load_config, resolve_paths
    from pipeline.console_launcher import access_url, is_up, open_page, probe_urls
    from pipeline.workspace import default_root

    path = Path(args.config) if args.config else default_root() / "config.yaml"
    if not path.exists():
        print(f"配置文件不存在：{path}")
        return 1
    cfg = resolve_paths(load_config(path), ROOT.parent)
    url = access_url(cfg)
    if args.open:
        running = any(is_up(probe) for probe in probe_urls(cfg))
        if running:
            open_page(url, path.parent / ".tmp" / ".console_opened", cooldown=0)
            print(f"控制台已在运行，已在浏览器打开：{url}")
            return 2
    print(url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
