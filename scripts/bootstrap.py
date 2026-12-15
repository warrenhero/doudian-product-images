"""首次运行 / 补齐工作区：建目录、拷模板、装依赖、检查登录。

  python scripts/bootstrap.py                 # 默认位置（Windows D:\\，其他 ~）
  python scripts/bootstrap.py --root E:\\work\\ange_doubao_workspace
  python scripts/bootstrap.py --no-install    # 只建目录，不装依赖

幂等：重复执行只补缺失项，不覆盖已有文件与配置。
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from pipeline import workspace  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="商品图链路工作区初始化")
    parser.add_argument("--root", help="工作区目录；默认 D:\\ange_doubao_workspace 或 ~/ange_doubao_workspace")
    parser.add_argument("--no-install", action="store_true", help="只建目录与配置，不安装/检查依赖")
    args = parser.parse_args(argv)

    result = workspace.ensure_workspace(args.root, install_deps=not args.no_install)
    print(f"工作区：{result.root}" + ("（首次创建）" if result.first_run else "（已存在，已补齐缺失项）"))
    if result.created:
        print("新建目录：" + "、".join(result.created))
    if result.copied:
        print(f"复制模板文件：{len(result.copied)} 个")
    print(f"配置文件：{result.config_path}")
    print(f"Python：{result.python or '未确认'}" + ("（依赖可用）" if result.deps_ok else "（依赖不可用）"))
    if result.deps_installed:
        print(f"依赖：已安装（{result.python}）")
    for note in result.notes:
        print(f"- {note}")
    if not result.deps_ok:
        return 1
    print("\n下一步：把 ERP 表格与商品原图平铺放进")
    print(f"  {result.root / workspace.LIBRARY_DIR / '<商品编码>' / '01_原始资料'}")
    print("然后运行 python scripts/run_once.py 处理。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
