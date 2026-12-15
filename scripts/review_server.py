"""单独启动逐图审核看板（常驻服务已内置时无需运行）。

  python tools/ange-pipeline/scripts/review_server.py
  python tools/ange-pipeline/scripts/review_server.py --port 8766

看板只读 staging 与原始资料；提交动作需要常驻服务消费重做任务，因此通常应让
scripts/run.py 常驻运行。本脚本主要用于查看现有版本、或常驻服务未启用看板时补齐。
"""

import argparse
import dataclasses
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from pipeline.config import load_config  # noqa: E402
from pipeline.orchestrator import build_deps  # noqa: E402
from pipeline.review_dashboard import ReviewServer, resolve_token, review_base_url  # noqa: E402
from pipeline.store import Store  # noqa: E402
from pipeline.workspace import default_config_path  # noqa: E402
from pipeline.versioning import version_label  # noqa: E402


def resolve_paths(cfg):
    def absolute(path: Path) -> Path:
        return path if path.is_absolute() else REPO_ROOT / path

    return dataclasses.replace(
        cfg,
        watch_root=absolute(cfg.watch_root),
        staging_root=absolute(cfg.staging_root),
        reference=dataclasses.replace(cfg.reference,
                                      archive_root=absolute(cfg.reference.archive_root)),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="逐图审核看板")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--token", help="打印指定 token 对应的任务后退出")
    args = parser.parse_args(argv)

    cfg = resolve_paths(load_config(default_config_path()))
    store = Store(cfg.staging_root / "state.db")
    try:
        store.init()
        if args.token:
            task, payload, error = resolve_token(store, args.token)
            if task is None:
                print(f"token 不可用：{error}")
                return 1
            print(f"{task.product} {version_label(task.version)} "
                  f"round={payload.get('round')} status={task.status}")
            return 0
    finally:
        store.close()

    port = args.port if args.port is not None else cfg.review.port
    print(f"审核看板：{review_base_url(cfg)}（端口 {port}）")
    print("链接需从飞书审核通知进入；Ctrl+C 停止。")
    server = ReviewServer(cfg, cfg.staging_root / "state.db", build_deps(cfg), port=port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
