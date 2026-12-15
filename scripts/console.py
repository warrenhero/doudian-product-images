"""商品图统一常驻控制台（唯一 Web 入口，固定端口 8765）。

  python scripts/console.py --config <工作区>/config.yaml
  python scripts/console.py --config <工作区>/config.yaml --host 127.0.0.1

页面内统一四个页签：队列、成品总览、逐图审核、系统设置。审核看板的路由
（/r/<token>、/api/r/<token>、/media/...）与控制台已合并到同一服务，
不再单独监听第二个端口，也不做端口重定向。

执行器（scripts/run.py）由本进程按需以 detached 子进程拉起；默认不自动处理，
只有 service.auto_enabled=true 且处于运行窗口内才会自动启动。控制台自身始终常驻。
"""

import argparse
import dataclasses
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from pipeline import console_launcher  # noqa: E402
from pipeline import prompts as prompt_store  # noqa: E402
from pipeline.config import UNIFIED_PORT, load_config, resolve_paths  # noqa: E402
from pipeline.console_server import ConsoleServer  # noqa: E402
from pipeline.orchestrator import build_deps  # noqa: E402
from pipeline.rules import rules_fingerprint  # noqa: E402
from pipeline.workspace import default_root  # noqa: E402


def _prepare_streams(cfg) -> None:
    """pythonw（没有控制台窗口）时 sys.stdout/stderr 是 None，统一改写到日志文件。"""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        log = Path(cfg.staging_root) / "console.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        console_launcher.rotate_log(log)
        stream = open(log, "a", encoding="utf-8", buffering=1)
    except OSError:
        return
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="商品图统一控制台")
    parser.add_argument("--config", help="工作区 config.yaml；默认取工作区默认位置")
    parser.add_argument("--host", default=None, help="监听地址；默认取 config.console.host")
    parser.add_argument("--no-tray", action="store_true", help="不显示右下角托盘图标")
    args = parser.parse_args(argv)

    path = (Path(args.config).resolve() if args.config
            else default_root() / "config.yaml")
    cfg = resolve_paths(load_config(path), REPO_ROOT)
    _prepare_streams(cfg)
    host = args.host if args.host is not None else cfg.console.host
    # 端口强制统一 8765：审核链接与面板链接必须落在同一个应用上。
    cfg = dataclasses.replace(
        cfg,
        console=dataclasses.replace(cfg.console, host=host, port=UNIFIED_PORT),
        review=dataclasses.replace(cfg.review, host=host, port=UNIFIED_PORT),
    )
    # 口令固定进 config.yaml：暂存目录被清空后链接也不会失效
    token = console_launcher.persist_token(cfg, path)
    if token and not cfg.console.token:
        cfg = dataclasses.replace(
            cfg, console=dataclasses.replace(cfg.console, token=token))
    db = cfg.staging_root / "state.db"
    if not db.exists():
        print(f"状态库尚未创建：{db}（控制台先启动，开始处理后自动出现任务）")

    server = ConsoleServer(
        cfg, db, build_deps(cfg), host=host, port=UNIFIED_PORT,
        rules_fp=rules_fingerprint(ROOT / "assets" / "rules", prompt_store.root_of(cfg)),
        config_path=path,
    )
    print(f"统一控制台：{console_launcher.access_url(cfg)}")

    def _on_ready() -> None:
        # 托盘图标只在端口真的绑上之后才拉，避免和另一个实例抢端口时残留图标
        if not args.no_tray:
            from pipeline import tray
            tray.start(cfg, path)

    try:
        server.serve_forever(on_ready=_on_ready)
    except KeyboardInterrupt:
        print("已停止")
    except OSError as exc:
        if any(console_launcher.is_up(url) for url in console_launcher.probe_urls(cfg)):
            # 已经有一个控制台在跑：直接帮忙打开页面，不再当成错误
            url = console_launcher.access_url(cfg)
            print("控制台已经在运行，已尝试在浏览器中打开页面。")
            console_launcher.open_page(url, path.parent / ".tmp" / ".console_opened")
            return 0
        print(f"控制台启动失败：{exc}（8765 可能已被另一个实例占用）")
        return 1
    finally:
        server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
