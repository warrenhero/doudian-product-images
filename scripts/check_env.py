"""环境自检：工作区、依赖、豆包/飞书登录与可选组件。

  python scripts/check_env.py               # 人读摘要；未就绪退出码 1
  python scripts/check_env.py --json        # 机器可读
  python scripts/check_env.py --no-install  # 只检查，不安装依赖

首次运行会自动建工作区、拷模板；系统 Python 缺包时建 .venv 安装。
豆包 / 飞书登录状态分别用 `doubao auth status`、`lark-cli auth status` 探测；
旧版 lark-cli 没有该子命令时按「CLI 可用、登录状态未验证」处理，不误报不可用。
"""

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from pipeline import workspace  # noqa: E402
from pipeline.proc import find_cli, no_window  # noqa: E402


def _run(cmd, timeout=60):
    """返回 (退出码, 文本)；启动失败时退出码为 None。"""
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout,
                              creationflags=no_window())
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    out = (proc.stdout or b"").decode("utf-8", "replace").strip()
    err = (proc.stderr or b"").decode("utf-8", "replace").strip()
    return proc.returncode, out or err


def _lark_detail(text):
    """从 lark-cli auth status 的 JSON 里取 user/bot 身份状态。"""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return "已登录"
    parts = []
    for key in ("user", "bot"):
        item = (data.get("identities") or {}).get(key) or {}
        if item.get("status"):
            parts.append(f"{key}:{item['status']}")
    return "，".join(parts) or "已登录"


def _check_cli(name, label, args, hint, *, parse=None, required=True, kind="connector"):
    path = None
    for candidate in name:
        path = find_cli(candidate)
        if path:
            break
    if not path:
        return {"name": label, "kind": kind, "required": required, "ok": False,
                "detail": "未安装", "hint": hint}
    code, text = _run([path, *args])
    if code is None:
        return {"name": label, "kind": kind, "required": required, "ok": False,
                "detail": f"检查失败：{text}", "hint": hint}
    if code == 0:
        detail = parse(text) if parse else "已登录"
    else:
        detail = (text.splitlines() or ["未登录或会话过期"])[0]
    return {"name": label, "kind": kind, "required": required, "ok": code == 0,
            "detail": detail, "hint": "" if code == 0 else hint}


def _check_feishu():
    """lark-cli 可用性；旧版没有 `auth status` 时不再误判为未登录。"""
    path = None
    for candidate in ("lark-cli", "lark-cli.cmd"):
        path = find_cli(candidate)
        if path:
            break
    hint = "执行 lark-cli auth login 登录飞书"
    if not path:
        return {"name": "feishu", "kind": "connector", "required": True, "ok": False,
                "detail": "未安装", "hint": hint}
    code, text = _run([path, "auth", "status"])
    if code is None:
        return {"name": "feishu", "kind": "connector", "required": True, "ok": False,
                "detail": f"检查失败：{text}", "hint": hint}
    if code == 0:
        return {"name": "feishu", "kind": "connector", "required": True, "ok": True,
                "detail": _lark_detail(text), "hint": ""}
    lowered = text.lower()
    if "unknown command" in lowered or "未知命令" in text or "unknown flag" in lowered:
        return {"name": "feishu", "kind": "connector", "required": True, "ok": True,
                "detail": "CLI 可用（当前版本不支持 auth status，登录状态未验证）",
                "hint": ""}
    detail = (text.splitlines() or ["未登录或会话过期"])[0]
    return {"name": "feishu", "kind": "connector", "required": True, "ok": False,
            "detail": detail, "hint": hint}


def _check_node():
    node = shutil.which("node")
    npx = shutil.which("npx")
    if not node:
        return {"name": "node", "kind": "optional", "required": False, "ok": False,
                "detail": "未安装（仅公网隧道需要）", "hint": "需要手机远程审核时再装 Node.js"}
    _, version = _run([node, "--version"], timeout=30)
    detail = f"node {version}"
    if npx:
        _, npx_version = _run([npx, "--version"], timeout=60)
        detail += f"，npx {npx_version}"
    return {"name": "node", "kind": "optional", "required": False, "ok": bool(npx),
            "detail": detail, "hint": "" if npx else "缺 npx，公网隧道不可用"}


def _console_service(staging: Path):
    """执行器运行在控制台进程内：优先查询控制台 HTTP 接口获取实时状态。"""
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = "http://127.0.0.1:8765"
    try:
        with opener.open(f"{base}/healthz", timeout=1.5) as resp:
            if resp.status != 200:
                return None
    except Exception:
        return None
    token = ""
    try:
        token = (staging / "console_token.txt").read_text(encoding="utf-8").strip()
    except OSError:
        pass
    url = f"{base}/api/service" + (f"?token={token}" if token else "")
    try:
        with opener.open(url, timeout=2) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
    except Exception:
        return {"running": True, "heartbeat_age_seconds": 0, "queue": None, "current": None}
    running = bool(data.get("running"))
    return {"running": running, "heartbeat_age_seconds": 0 if running else None,
            "queue": data.get("queue"), "current": data.get("current") or ""}


def _service(staging):
    live = _console_service(Path(staging))
    if live is not None:
        return live
    # 兼容旧版本留下的心跳文件（新版执行器在控制台进程内，不再写心跳）
    path = Path(staging) / "heartbeat.json"
    if not path.exists():
        return {"running": False, "heartbeat_age_seconds": None, "queue": None, "current": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        age = max(0, round(time.time() - float(data.get("at", 0))))
    except (OSError, ValueError, TypeError):
        return {"running": False, "heartbeat_age_seconds": None, "queue": None, "current": None}
    return {"running": age <= 120, "heartbeat_age_seconds": age,
            "queue": data.get("queue"), "current": data.get("current") or ""}


def _check_board(config_path):
    """审核表（飞书多维表格）是否已初始化并能连通；未启用 board 段时不出现该项。"""
    if not config_path or not Path(config_path).exists():
        return None
    try:
        from pipeline.config import load_config
        cfg = load_config(Path(config_path))
    except Exception:
        return None
    board = getattr(cfg, "board", None)
    if board is None or not getattr(board, "enabled", False):
        return None
    if not (board.base_token and board.task_table_id):
        return {"name": "board", "kind": "connector", "required": False, "ok": False,
                "detail": "工作台未初始化", "hint": "运行 python scripts/setup_board.py 建表"}
    cli = find_cli(board.lark_cli) or board.lark_cli
    cmd = [cli, "base", "+base-get", "--base-token", board.base_token]
    if board.identity:
        cmd += ["--as", board.identity]
    code, text = _run(cmd)
    if code == 0:
        if not getattr(board, "prompt_table_id", ""):
            return {"name": "board", "kind": "connector", "required": True, "ok": True,
                    "detail": "工作台已连接；品类提示词表未初始化",
                    "hint": "运行 python scripts/setup_board.py 建立品类提示词表"}
        return {"name": "board", "kind": "connector", "required": True, "ok": True,
                "detail": "工作台与品类提示词表已连接", "hint": ""}
    detail = (text.splitlines() or ["访问失败"])[0]
    return {"name": "board", "kind": "connector", "required": True, "ok": False,
            "detail": detail, "hint": "检查 lark-cli 登录，或重跑 python scripts/setup_board.py"}


def _state_dir(result) -> Path:
    """按工作区 config.yaml 解析状态目录；旧配置没有 state.root 时沿用旧 staging 目录。"""
    if result.config_path:
        try:
            from pipeline.config import load_config, resolve_paths
            from pipeline.state_paths import state_root
            cfg = resolve_paths(load_config(Path(result.config_path)), workspace.SKILL_ROOT)
            return state_root(cfg)
        except Exception:
            pass
    return result.root / workspace.STATE_SUBDIR


def inspect(root=None, *, install=True):
    result = workspace.ensure_workspace(root, install_deps=install)
    checks = [
        {"name": "python", "kind": "runtime", "required": True, "ok": result.deps_ok,
         "detail": f"{result.python or '未确认'} · "
                   + ("Pillow/numpy/opencv/PyYAML 可用" if result.deps_ok else "依赖不完整"),
         "hint": "" if result.deps_ok else "运行 python scripts/install_all.py 安装依赖"},
        _check_cli(("doubao", "doubao.cmd"), "doubao", ("auth", "status"),
                   "执行 doubao auth login 登录；控制台「一键安装」可自动装豆包 CLI"),
        _check_feishu(),
        _check_node(),
    ]
    board_check = _check_board(result.config_path)
    if board_check is not None:
        checks.append(board_check)
    payload = {
        "ok": all(item["ok"] for item in checks if item["required"]),
        "workspace": str(result.root),
        "config": str(result.config_path),
        "first_run": result.first_run,
        "created": result.created,
        "notes": result.notes,
        "checks": checks,
        "service": _service(_state_dir(result)),
    }
    return payload


def _print_human(payload):
    print(f"工作区：{payload['workspace']}" + ("（首次创建）" if payload["first_run"] else ""))
    print(f"配置：{payload['config']}")
    for item in payload["checks"]:
        flag = "OK" if item["ok"] else ("--" if not item["required"] else "!!")
        print(f"[{flag}] {item['name']}：{item['detail']}")
        if not item["ok"] and item.get("hint"):
            print(f"     → {item['hint']}")
    for note in payload["notes"]:
        print(f"- {note}")
    board_item = next((c for c in payload["checks"] if c["name"] == "board"), None)
    if board_item is not None and board_item["ok"]:
        print("服务：审核表模式（python scripts/tick.py 一次巡视；由豆包工作定时任务触发，无常驻控制台）")
    else:
        svc = payload["service"]
        if svc["heartbeat_age_seconds"] is None:
            print("服务：控制台未运行（双击「启动控制台.bat」或运行 python scripts/console.py）")
        else:
            print(f"服务：执行器运行中，队列 {svc['queue']}，"
                  f"当前 {svc['current'] or '空闲'}")
    print("环境就绪。" if payload["ok"] else "环境未就绪，按上面的提示处理后重跑。")


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="商品图链路环境自检")
    parser.add_argument("--root", help="工作区目录；默认 D:\\ange_doubao_workspace 或 ~/ange_doubao_workspace")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--no-install", action="store_true", help="只检查，不安装依赖")
    args = parser.parse_args(argv)

    payload = inspect(args.root, install=not args.no_install)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _print_human(payload)
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
