"""商品图统一常驻控制台（唯一 Web 入口，固定端口 8765）。

  python scripts/console.py --config <工作区>/config.yaml
  python scripts/console.py --config <工作区>/config.yaml --host 127.0.0.1

页面内统一四个页签：队列、成品总览、逐图审核、系统设置。审核看板的路由
（/r/<token>、/api/r/<token>、/media/...）与控制台已合并到同一服务，
不再单独监听第二个端口，也不做端口重定向。

执行器由本进程内的 ServiceManager 按需启动后台线程（不再拉起 run.py 子进程、不再用
PID/心跳/停止标记文件）；默认不自动处理，只有 service.auto_enabled=true 且处于运行窗口内
才会自动启动。控制台自身始终常驻。
"""

import argparse
import dataclasses
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from pipeline import console_launcher  # noqa: E402
from pipeline import updater  # noqa: E402
from pipeline.config import UNIFIED_PORT, load_config, resolve_paths  # noqa: E402
from pipeline.logging_setup import is_interactive, setup_logging  # noqa: E402
from pipeline.state_paths import DB_FILE, state_file, state_root  # noqa: E402
from pipeline.workspace import default_root  # noqa: E402


def _prepare_streams(cfg) -> None:
    """统一日志：后台启动（pythonw、重定向、管道）时由进程内日志独占接管。

    pythonw 的 stdout 重定向到 NUL 时 isatty() 仍可能返回 True，必须用
    is_interactive() 识别真实终端，否则后台日志会全部丢失。
    """
    if is_interactive():
        return
    setup_logging(cfg)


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
    try:
        updater.run_pending_requirements(state_root(cfg), sys.executable, ROOT)
    except Exception as exc:
        sys.stderr.write(f"安装更新依赖失败：{type(exc).__name__}: {exc}\n")
        print(f"安装更新依赖失败：{exc}")
        # 失败时已回滚程序文件；退出码 42 让 supervisor 拉起回滚后的旧版本。
        return console_launcher.EXIT_RESTART
    from pipeline import prompts as prompt_store
    from pipeline.console_server import ConsoleServer
    from pipeline.orchestrator import build_deps
    from pipeline.rules import rules_fingerprint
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
    db = state_file(cfg, DB_FILE)
    if not db.exists():
        print(f"状态库尚未创建：{db}（控制台先启动，开始处理后自动出现任务）")

    server = ConsoleServer(
        cfg, db, build_deps(cfg), host=host, port=UNIFIED_PORT,
        rules_fp=rules_fingerprint(ROOT / "assets" / "rules", prompt_store.root_of(cfg)),
        config_path=path,
    )
    from pipeline.sanitize import redact_url
    print(f"统一控制台：{redact_url(console_launcher.access_url(cfg))}")

    try:
        server.serve_forever()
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
    if server.restart_requested:
        return console_launcher.EXIT_RESTART
    return 0


if __name__ == "__main__":
    sys.exit(main())
