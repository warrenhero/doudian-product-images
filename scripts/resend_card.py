"""按当前轮次重发审核卡片（含审核链接，不重新生成图片）。

  python scripts/resend_card.py wt26101392
  python scripts/resend_card.py wt26101392 --config D:\\ange_doubao_workspace\\config.yaml
"""

import argparse
import dataclasses
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from pipeline import state  # noqa: E402
from pipeline.config import load_config  # noqa: E402
from pipeline.feishu import build_review_card  # noqa: E402
from pipeline.orchestrator import (IMAGE_SUFFIXES, Orchestrator, _size_status,  # noqa: E402
                                   build_deps)
from pipeline.settle import input_root  # noqa: E402
from pipeline.store import Store  # noqa: E402
from pipeline.versioning import version_label  # noqa: E402
from pipeline.workspace import default_root  # noqa: E402


def resolve_paths(cfg):
    def absolute(path: Path) -> Path:
        return path if path.is_absolute() else REPO_ROOT / path

    return dataclasses.replace(
        cfg,
        watch_root=absolute(cfg.watch_root),
        staging_root=absolute(cfg.staging_root),
        state_root=absolute(cfg.state_root) if getattr(cfg, "state_root", None) else None,
        reference=dataclasses.replace(cfg.reference,
                                      archive_root=absolute(cfg.reference.archive_root)),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="重发审核通知")
    parser.add_argument("product", help="商品编码或 task_id")
    parser.add_argument("--config", default=str(default_root() / "config.yaml"),
                        help="pipeline 配置；须与执行器 --config 一致")
    args = parser.parse_args(argv)

    cfg = resolve_paths(load_config(Path(args.config)))
    from pipeline.state_paths import DB_FILE, state_file
    store = Store(state_file(cfg, DB_FILE))
    store.init()
    try:
        task = next((t for t in store.list_tasks()
                     if args.product in (t.product, t.task_id)), None)
        if task is None:
            print(f"找不到任务：{args.product}")
            return 1
        if task.status not in (state.AWAITING_REVIEW, state.REMINDED, state.ARCHIVED):
            print(f"{task.product} 当前状态 {task.status}，不在待审核")
            return 1
        orch = Orchestrator(cfg, store, build_deps(cfg))
        url = orch._review_url(task, task.review_round)
        product_dir = Path(task.dir)
        vdir = orch._version_dir(product_dir, task.version)
        source = input_root(product_dir, cfg.input_dir)

        def count_images(folder: Path, images_only: bool = False) -> int:
            if not folder.is_dir():
                return 0
            return sum(1 for path in folder.iterdir()
                       if path.is_file() and
                       (not images_only or path.suffix.lower() in IMAGE_SUFFIXES))

        size_dir = vdir / "size"
        has_size = size_dir.is_dir() and any(
            path.suffix.lower() in IMAGE_SUFFIXES for path in size_dir.iterdir()
            if path.is_file())
        stats = {"orig": count_images(source, True),
                 "refined": count_images(vdir / "refined"),
                 "douyin": count_images(vdir / "layout", True),
                 "size": _size_status(vdir, has_size, "") if has_size else ""}
        card = build_review_card(
            task.product, task.version, stats, "",
            review_url=url, console_url=orch._console_url(),
            archived=task.status == state.ARCHIVED)
        message_id = orch._call(orch.deps.notify_fn, card)
        print(f"已重发：{task.product} {version_label(task.version)} "
              f"round={task.review_round} msg={message_id}")
        print(f"看板：{url}")
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
