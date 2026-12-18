"""商品图自动处理执行器命令行入口（调试/单次运行用）。

常驻运行由统一控制台进程内托管（`scripts/console.py`），不再单独拉起执行器子进程。
本脚本保留用于单次处理、单独调试或维护操作：

  python scripts/run.py --once            扫描+入队+执行一轮后退出
  python scripts/run.py --once --max-tasks 3
  python scripts/run.py --scan-only       只扫描入队，不执行
  python scripts/run.py                   单独常驻（调试用，Ctrl+C 停止）
  python scripts/run.py --requeue TASK    failed 的款重新排队后退出
  python scripts/run.py --reopen TASK     manual_required/handed_off 的款重新排队后退出
  python scripts/run.py --resume-queue    清除连续失败暂停后退出
"""

from __future__ import annotations

import argparse
import dataclasses
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from pipeline import state  # noqa: E402
from pipeline.config import Config, load_config  # noqa: E402
from pipeline.exec_lock import ExecutorBusy  # noqa: E402
from pipeline.executor import Service  # noqa: E402
from pipeline.orchestrator import build_deps  # noqa: E402
from pipeline.workspace import default_config_path  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="商品图自动处理执行器")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="跑一轮后退出")
    mode.add_argument("--scan-only", action="store_true", help="只扫描与入队，不执行")
    mode.add_argument("--requeue", metavar="TASK", help="failed 的款重新排队后退出")
    mode.add_argument("--reopen", metavar="TASK", help="manual_required/handed_off 的款重新排队后退出")
    mode.add_argument("--resume-queue", action="store_true", help="清除连续失败暂停后退出")
    parser.add_argument("--config", help="配置文件路径；默认工作区的 config.yaml")
    parser.add_argument("--max-tasks", type=int, default=1,
                        help="与 --once 同用：最多处理几款（默认 1）")
    return parser


def resolve_paths(cfg: Config) -> Config:
    """相对路径以仓库根解析。"""
    def absolute(path: Path) -> Path:
        return path if path.is_absolute() else REPO_ROOT / path

    return dataclasses.replace(
        cfg,
        watch_root=absolute(cfg.watch_root),
        staging_root=absolute(cfg.staging_root),
        reference=dataclasses.replace(cfg.reference, archive_root=absolute(cfg.reference.archive_root)),
    )


def run_cli(argv: list[str], svc: Service) -> int:
    args = build_parser().parse_args(argv)
    svc.init_store()
    if args.requeue is not None or args.reopen is not None:
        task_id = args.requeue if args.requeue is not None else args.reopen
        with svc._open() as orch:
            try:
                if args.requeue is not None:
                    orch.requeue(task_id)
                else:
                    orch.reopen(task_id)
            except state.IllegalTransition as exc:
                print(f"无法重新排队 {task_id}：{exc}")
                return 1
        print(f"已重新排队 {task_id}")
        return 0
    if args.resume_queue:
        with svc._open() as orch:
            resumed = orch.resume_queue()
        print("队列已恢复" if resumed else "队列未处于暂停状态，无需恢复")
        return 0
    if args.once:
        for _ in range(max(1, args.max_tasks)):
            task_id = svc.run_once()
            print(f"本轮执行：{task_id or '（无可执行的款）'}")
            if not task_id:
                break
        return 0
    svc.serve(worker=not args.scan_only)
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = build_parser().parse_args(argv)
    config_path = Path(args.config) if args.config else default_config_path()
    cfg = resolve_paths(load_config(config_path))
    # 执行窗口以 service.run_window 为准；旧配置没有 service 段时它回退到 watch.run_window。
    cfg = dataclasses.replace(cfg, run_window=cfg.service.run_window)
    from pipeline.state_paths import DB_FILE, state_file
    maintenance = bool(args.requeue or args.reopen or args.resume_queue)
    deps = None if maintenance else build_deps(cfg)
    svc = Service(cfg, state_file(cfg, DB_FILE), deps,
                  scan_seconds=cfg.service.scan_seconds)
    try:
        return run_cli(argv, svc)
    except ExecutorBusy as exc:
        print(f"无法执行：{exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
