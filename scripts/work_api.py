"""豆包工作侧薄封装：用命令行调用本机控制台 API。

  python scripts/work_api.py status                       # 控制台 / 执行器 / 队列概况
  python scripts/work_api.py progress                     # 今日进度
  python scripts/work_api.py start | stop | restart       # 启动 / 停止 / 重启自动处理
  python scripts/work_api.py settings                     # 查看水印与细节图设置
  python scripts/work_api.py set-detail --background "#EFEFEF" --top 10 --bottom 10
  python scripts/work_api.py set-watermark --text "某某旗舰店" --size 68 --color "#FFFFFF"
  python scripts/work_api.py update-check              # 检查 GitHub 是否有新版本
  python scripts/work_api.py update                     # 有更新时下载并等待当前款完成后重启
  python scripts/work_api.py api GET /api/summary       # 通用透传（GET/POST）

所有命令通过 `--config <工作区>/config.yaml` 指定工作区；默认取工作区默认位置。
`--json` 输出原始 JSON，方便豆包或脚本继续处理。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from pipeline import console_launcher, workspace  # noqa: E402
from pipeline.config import UNIFIED_PORT, load_config, resolve_paths  # noqa: E402


def _config_path(arg: str | None) -> Path:
    return Path(arg) if arg else workspace.default_config_path()


def _load_cfg(config_arg: str | None):
    path = _config_path(config_arg)
    if not path.is_file():
        raise RuntimeError(f"找不到工作区配置：{path}；请先运行 python scripts/app.py install")
    return resolve_paths(load_config(path), ROOT)


def _error_message(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        try:
            payload = json.loads(exc.read().decode("utf-8") or "{}")
        except Exception:
            payload = {}
        return str(payload.get("error") or f"控制台返回 HTTP {exc.code}")
    if isinstance(exc, urllib.error.URLError):
        return (f"无法连接控制台（127.0.0.1:{UNIFIED_PORT}），"
                "请先启动控制台：python scripts/app.py start")
    return str(exc)


def _call(cfg, method: str, path: str, body: dict | None = None, timeout: float = 30.0) -> dict:
    try:
        if method.upper() == "GET":
            return console_launcher.api_get(cfg, path, timeout=timeout)
        return console_launcher.api_post(cfg, path, body or {}, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - 统一转成可读中文提示
        raise RuntimeError(_error_message(exc)) from exc


def _today_start() -> float:
    now = time.localtime()
    return time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 0, 0, 0, 0, 0, -1))


def _group_counts(summary: dict) -> dict[str, int]:
    return {item["key"]: int(item.get("count", 0)) for item in summary.get("groups") or []}


def _service_text(service: dict) -> str:
    if not service:
        return "未知"
    if service.get("running"):
        return "运行中"
    return str(service.get("state_label") or service.get("state") or "未运行")


def _print_json(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------- 命令实现

def cmd_status(cfg, args) -> int:
    summary = _call(cfg, "GET", "/api/summary")
    counts = _group_counts(summary)
    running = summary.get("running_progress") or {}
    payload = {
        "service": summary.get("service") or {},
        "groups": counts,
        "queue_paused": bool(summary.get("queue_paused")),
        "running": running,
        "total": summary.get("total", 0),
    }
    if args.json:
        _print_json(payload)
        return 0
    print(f"执行器：{_service_text(payload['service'])}"
          + ("（队列已暂停）" if payload["queue_paused"] else ""))
    print(f"任务总数：{payload['total']}"
          f"｜待处理 {counts.get('pending', 0)}"
          f"｜处理中 {counts.get('running', 0)}"
          f"｜待审核 {counts.get('review', 0)}"
          f"｜待归档 {counts.get('archive', 0)}"
          f"｜已完成 {counts.get('done', 0)}"
          f"｜失败/人工 {counts.get('failed', 0)}")
    if running:
        product = running.get("product") or running.get("task_id") or ""
        stage = running.get("stage_label") or running.get("stage") or ""
        print(f"当前处理：{product}（{stage}）")
    return 0


def cmd_progress(cfg, args) -> int:
    summary = _call(cfg, "GET", "/api/summary")
    tasks = _call(cfg, "GET", "/api/tasks", timeout=60.0).get("items") or []
    counts = _group_counts(summary)
    today = _today_start()
    done_today = [row for row in tasks
                  if row.get("group") == "done" and float(row.get("updated_at") or 0) >= today]
    failed_today = [row for row in tasks
                    if row.get("group") == "failed" and float(row.get("updated_at") or 0) >= today]
    payload = {
        "today_done": len(done_today),
        "today_failed": len(failed_today),
        "groups": counts,
        "service": summary.get("service") or {},
        "running": summary.get("running_progress") or {},
        "done_today_items": [row.get("product") for row in done_today],
        "failed_today_items": [
            {"product": row.get("product"), "reason": row.get("reason") or ""}
            for row in failed_today],
    }
    if args.json:
        _print_json(payload)
        return 0
    print(f"今日完成 {payload['today_done']} 款｜今日失败/人工 {payload['today_failed']} 款")
    print(f"当前队列：待处理 {counts.get('pending', 0)}"
          f"｜处理中 {counts.get('running', 0)}"
          f"｜待审核 {counts.get('review', 0)}"
          f"｜待归档 {counts.get('archive', 0)}")
    print(f"执行器：{_service_text(payload['service'])}")
    running = payload["running"]
    if running:
        print(f"正在处理：{running.get('product') or running.get('task_id') or ''}"
              f"（{running.get('stage_label') or running.get('stage') or ''}）")
    for item in payload["failed_today_items"]:
        print(f"  失败：{item['product']} — {item['reason'] or '未知原因'}")
    return 0


def cmd_service(cfg, args, action: str) -> int:
    body = {"force": bool(getattr(args, "force", False))} if action == "stop" else {}
    out = _call(cfg, "POST", f"/api/service/{action}", body)
    if args.json:
        _print_json(out)
        return 0
    label = {"start": "启动", "stop": "停止", "restart": "重启"}[action]
    print(f"已请求{label}自动处理；当前状态：{_service_text(out)}")
    return 0


def cmd_settings(cfg, args) -> int:
    data = _call(cfg, "GET", "/api/settings")
    payload = {
        "detail": data.get("detail") or {},
        "watermark": data.get("watermark") or {},
        "chat_id": data.get("chat_id") or "",
        "service": data.get("service") or {},
    }
    if args.json:
        _print_json(payload)
        return 0
    dt = payload["detail"]
    wm = payload["watermark"]
    print(f"细节图：背景色 {dt.get('background', '')}"
          f"｜上留白 {dt.get('padding_top', 0)}px"
          f"｜下留白 {dt.get('padding_bottom', 0)}px（留白固定纯白）")
    text = wm.get("text") or ""
    print(f"水印：{text or '（未开启）'}"
          f"｜字号 {wm.get('size', 0)}｜颜色 {wm.get('color', '')}"
          f"｜字体 {wm.get('font', '')}｜纵向位置 {wm.get('position_y', 0.5)}")
    return 0


def cmd_set_detail(cfg, args) -> int:
    current = _call(cfg, "GET", "/api/settings").get("detail") or {}
    body = {
        "background": args.background if args.background is not None
        else current.get("background", "#EFEFEF"),
        "padding_top": args.top if args.top is not None else current.get("padding_top", 10),
        "padding_bottom": args.bottom if args.bottom is not None
        else current.get("padding_bottom", 10),
    }
    out = _call(cfg, "POST", "/api/settings/detail", body)
    if args.json:
        _print_json(out)
        return 0
    print(out.get("message") or "细节图设置已保存")
    return 0


def cmd_set_watermark(cfg, args) -> int:
    current = _call(cfg, "GET", "/api/settings").get("watermark") or {}
    body = {
        "text": args.text if args.text is not None else current.get("text", ""),
        "font": args.font if args.font is not None else current.get("font", "msyh.ttc"),
        "size": args.size if args.size is not None else current.get("size", 68),
        "color": args.color if args.color is not None else current.get("color", "#FFFFFF"),
        "position_y": args.position_y if args.position_y is not None
        else current.get("position_y", 0.5),
    }
    out = _call(cfg, "POST", "/api/settings/watermark", body)
    if args.json:
        _print_json(out)
        return 0
    print(out.get("message") or "水印设置已保存")
    return 0


def cmd_update_check(cfg, args) -> int:
    status = _call(cfg, "GET", "/api/update/status")
    out = _call(cfg, "POST", "/api/update/check", {})
    payload = {
        **out,
        "current_version": status.get("current_version") or out.get("current") or "",
        "repo": status.get("repo") or "",
        "repo_url": status.get("repo_url") or "",
    }
    if args.json:
        _print_json(payload)
        return 0
    print(f"当前版本：v{payload['current_version'] or '未知'}"
          f"｜GitHub 最新：v{payload['latest'] or '未知'}")
    if payload.get("available"):
        meta = []
        if payload.get("published_at"):
            meta.append(f"发布于 {str(payload['published_at'])[:10]}")
        if payload.get("size"):
            meta.append(f"{int(payload['size']) / 1024 / 1024:.1f} MB")
        suffix = f"（{'，'.join(meta)}）" if meta else ""
        print(f"发现新版本 v{payload['latest']}{suffix}")
        print("可执行：python scripts/work_api.py update")
    else:
        print("当前已是最新版本")
    if payload["repo_url"]:
        print(f"GitHub 仓库：{payload['repo_url']}")
    return 0


def cmd_update(cfg, args) -> int:
    out = _call(cfg, "POST", "/api/update/check", {})
    if not out.get("available"):
        payload = {"ok": True, "started": False,
                   "current": out.get("current") or "",
                   "latest": out.get("latest") or "",
                   "message": "当前已是最新版本"}
        if args.json:
            _print_json(payload)
        else:
            print(f"当前已是最新版本 v{payload['latest'] or payload['current'] or ''}")
        return 0
    latest = str(out.get("latest") or "")
    version = getattr(args, "version", None) or latest
    if str(version) != latest:
        raise RuntimeError(f"最新版本是 v{latest}，与指定版本 v{version} 不一致；请重新检查更新")
    result = _call(cfg, "POST", "/api/update/install", {"version": latest})
    message = result.get("message") or "开始下载更新…"
    payload = {"ok": True, "started": True, "version": latest, "message": message}
    if args.json:
        _print_json(payload)
        return 0
    print(f"开始更新到 v{latest}：{message}")
    print("下载并校验完成后，会等当前款处理完再自动重启控制台。")
    return 0


def cmd_api(cfg, args) -> int:
    body = {}
    if args.body:
        try:
            body = json.loads(args.body)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"--body 不是合法 JSON：{exc}") from exc
        if not isinstance(body, dict):
            raise RuntimeError("--body 必须是 JSON 对象")
    out = _call(cfg, args.method.upper(), args.path, body if args.method.upper() == "POST" else None,
                timeout=args.timeout)
    _print_json(out)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="work_api", description="豆包工作侧薄封装：调用本地控制台 API")
    parser.add_argument("--config", help="工作区 config.yaml；默认取工作区默认位置")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("status", help="查看执行器与队列概况")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("progress", help="查看今日进度")
    p.add_argument("--json", action="store_true")

    for name, help_text in (("start", "启动自动处理"), ("stop", "停止自动处理"),
                            ("restart", "重启自动处理")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--json", action="store_true")
        if name == "stop":
            p.add_argument("--force", action="store_true", help="立即停止，不等当前款")

    p = sub.add_parser("settings", help="查看细节图与水印设置")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("set-detail", help="修改细节图背景色与上下留白")
    p.add_argument("--background", help="背景色 #RRGGBB，例如 #EFEFEF")
    p.add_argument("--top", type=int, help="上留白像素 0–300")
    p.add_argument("--bottom", type=int, help="下留白像素 0–300")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("set-watermark", help="修改水印；--text 传空串表示关闭水印")
    p.add_argument("--text", help="水印文案，最多 60 字")
    p.add_argument("--font", help="字体文件名")
    p.add_argument("--size", type=int, help="字号 12–300")
    p.add_argument("--color", help="颜色 #RRGGBB")
    p.add_argument("--position-y", type=float, help="纵向位置 0–1")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("update-check", help="检查 GitHub 是否有新版本")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("update", help="下载并安装新版本（等当前款完成后自动重启）")
    p.add_argument("--version", help="仅当最新版本等于该版本号时才更新")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("api", help="通用透传：直接调用控制台 API")
    p.add_argument("method", choices=["GET", "POST", "get", "post"])
    p.add_argument("path", help="以 /api/ 开头的路径")
    p.add_argument("--body", help="POST 的 JSON 请求体")
    p.add_argument("--timeout", type=float, default=60.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    try:
        cfg = _load_cfg(args.config)
        if args.command == "status":
            return cmd_status(cfg, args)
        if args.command == "progress":
            return cmd_progress(cfg, args)
        if args.command in ("start", "stop", "restart"):
            return cmd_service(cfg, args, args.command)
        if args.command == "settings":
            return cmd_settings(cfg, args)
        if args.command == "set-detail":
            return cmd_set_detail(cfg, args)
        if args.command == "set-watermark":
            return cmd_set_watermark(cfg, args)
        if args.command == "update-check":
            return cmd_update_check(cfg, args)
        if args.command == "update":
            return cmd_update(cfg, args)
        if args.command == "api":
            return cmd_api(cfg, args)
    except (RuntimeError, ValueError) as exc:
        if getattr(args, "json", False):
            _print_json({"ok": False, "error": str(exc)})
        else:
            print(f"操作失败：{exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
