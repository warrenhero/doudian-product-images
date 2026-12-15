"""一键安装：Python 依赖 + 工作区模板 + 外部 CLI（Node / 豆包 / lark-cli 检测）。

  python scripts/install_all.py                       # 默认工作区
  python scripts/install_all.py --root D:\\ange_doubao_workspace

幂等：已就绪的项全部跳过，重复点击只补缺。输出逐行打印，供控制台任务日志回显。
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from pipeline import install_cli, workspace  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="商品图程序一键安装")
    parser.add_argument("--root", help="工作区目录；默认 D:\\ange_doubao_workspace 或用户目录")
    parser.add_argument("--no-cli", action="store_true", help="只装 Python 依赖，不处理外部 CLI")
    args = parser.parse_args(argv)

    print("[1/4] 准备工作区与 Python 依赖 …")
    result = workspace.ensure_workspace(args.root, install_deps=True)
    print(f"      工作区：{result.root}")
    print(f"      Python：{result.python or '未确认'}"
          + ("（依赖可用）" if result.deps_ok else "（依赖不可用）"))
    for note in result.notes:
        print(f"      - {note}")
    if args.no_cli:
        return 0 if result.deps_ok else 1

    print("[2/4] 检查 Node …")
    report = install_cli.CliReport()
    install_cli.ensure_node(report)
    print(f"      {install_cli.summary(report)}")
    print("[3/4] 检查豆包 CLI …")
    install_cli.ensure_doubao(report)
    print(f"      {install_cli.summary(report)}")
    print("[4/4] 检查 lark-cli …")
    install_cli.ensure_lark(report)
    print(f"结果：{install_cli.summary(report)}")
    # 第 1 步建工作区时 lark-cli 可能还没装；装好后在这里补一次建群尝试。
    if install_cli.has("lark-cli"):
        note = workspace.create_review_group(result.config_path, result.python)
        if note:
            print(f"- {note}")
    for note in report.notes:
        print(f"- {note}")
    if result.deps_ok:
        print("安装完成。若刚装了 CLI，请关闭并重新打开控制台，再点「重新检测」。")
        return 0
    print("Python 依赖仍不可用，请确认 Python ≥3.10 且能访问 pip 源。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
