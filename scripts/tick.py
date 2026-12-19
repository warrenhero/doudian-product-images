"""一次巡视：读表决策 → 推进 ≤N 款 → 把状态写回审核表。

供豆包工作定时任务（建议每 30 分钟一次）或对话里的「跑一轮」调用，跑完即退出，
不需要常驻执行器或控制台：

  python scripts/tick.py                    # 默认读 config.board.max_tasks（2）款，遵守运行窗口
  python scripts/tick.py --max-tasks 3
  python scripts/tick.py --max-tasks 0      # 只同步表（拉决策 + 推状态），不跑新图
  python scripts/tick.py --force            # 忽略 run_window，白天也跑（用户明确要求时）
  python scripts/tick.py --json

首次运行会自动建工作区、拷模板、装依赖；审核表未初始化时返回码 2 并提示先跑 setup_board.py。
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from datetime import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from pipeline import board as board_mod  # noqa: E402
from pipeline import board_sync, prompt_board, workspace  # noqa: E402
from pipeline.config import load_config, resolve_paths  # noqa: E402
from pipeline.exec_lock import ExecutorBusy  # noqa: E402
from pipeline.executor import Service  # noqa: E402
from pipeline.orchestrator import build_deps  # noqa: E402
from pipeline.state_paths import DB_FILE, state_file  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="商品图一次巡视：表决策 → 跑几款 → 写回表")
    parser.add_argument("--root", help="工作区目录；默认 D:\\ange_doubao_workspace 或 ~/ange_doubao_workspace")
    parser.add_argument("--config", help="配置文件路径；默认工作区的 config.yaml")
    parser.add_argument("--max-tasks", type=int, default=None,
                        help="本轮最多处理几款（默认 config.board.max_tasks 或 2；0=只同步表）")
    parser.add_argument("--force", action="store_true",
                        help="忽略运行窗口（run_window），白天也直接处理")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    return parser


def run_tick(cfg, *, max_tasks: int, board, log=print, svc: Service | None = None) -> dict:
    """纯流程：同步品类提示词 → pull → 循环 run_once ≤max_tasks → push。返回汇总字典。"""
    summary = {"prompts": {}, "pulled": {}, "ran": [], "pushed": {}, "busy": False}
    summary["prompts"] = prompt_board.sync_from_board(cfg, board, log=log)
    if svc is None:
        deps = build_deps(cfg)
        svc = Service(cfg, state_file(cfg, DB_FILE), deps, scan_seconds=cfg.service.scan_seconds)
    svc.init_store()

    with svc._open() as orch:
        summary["pulled"] = board_sync.pull(cfg, orch.store, orch, board, log=log)

    for _ in range(max(0, max_tasks)):
        try:
            tid = svc.run_once()
        except ExecutorBusy as exc:
            log(f"已有执行器在运行，本轮跳过：{exc}")
            summary["busy"] = True
            break
        if not tid:
            break
        summary["ran"].append(tid)
        log(f"本轮执行：{tid}")

    with svc._open() as orch:
        summary["pushed"] = board_sync.push(cfg, orch.store, board, log=log)
    return summary


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)

    result = workspace.ensure_workspace(args.root, install_deps=True)
    if not result.deps_ok:
        for note in result.notes:
            print(f"- {note}")
        return 1

    config_path = (Path(args.config) if args.config
                   else Path(result.config_path or workspace.default_config_path()))
    cfg = resolve_paths(load_config(config_path), ROOT)
    if not board_mod.configured(cfg):
        message = ("审核表尚未初始化：先运行 python scripts/setup_board.py "
                   "（或检查 config.yaml 的 board 段）")
        if args.json:
            print(json.dumps({"ok": False, "error": message}, ensure_ascii=False))
        else:
            print(message)
        return 2

    # 执行窗口以 service.run_window 为准（与 run.py 一致）；--force 时全天放行
    cfg = dataclasses.replace(cfg, run_window=cfg.service.run_window)
    if args.force:
        cfg = dataclasses.replace(cfg, run_window=(time(0, 0), time(23, 59, 59)))
    max_tasks = cfg.board.max_tasks if args.max_tasks is None else max(0, int(args.max_tasks))

    board = board_mod.Board.from_config(cfg)
    try:
        summary = run_tick(cfg, max_tasks=max_tasks, board=board)
    except board_mod.BoardError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"审核表访问失败：{exc}")
        return 1

    if args.json:
        print(json.dumps({"ok": True, **summary}, ensure_ascii=False))
    else:
        updated = summary["prompts"].get("updated") or []
        if updated:
            print("品类提示词已从表同步：" +
                  "、".join(prompt_board.label_of(k) for k in updated))
        pulled = summary["pulled"]
        print(f"表决策：生效 {pulled.get('accepted', 0)}，补偿重放 {pulled.get('replayed', 0)}，"
              f"缺理由未提交 {pulled.get('missing_reason', 0)}")
        print("本轮执行：" + ("、".join(summary["ran"]) if summary["ran"] else "（无可执行的款）"))
        if summary["busy"]:
            print("已有执行器在运行，本轮跳过")
    return 0


if __name__ == "__main__":
    sys.exit(main())