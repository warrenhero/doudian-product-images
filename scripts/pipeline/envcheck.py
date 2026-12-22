"""技能依赖健康检查：只读，不建工作区、不安装依赖。

供统一控制台调用；`scripts/check_env.py` 仍保留自己的首次运行逻辑。
"""

import importlib.util
import json
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from .proc import find_cli

from pipeline.proc import no_window

REQUIRED_MODULES = ("PIL", "numpy", "cv2", "yaml")
MODULE_LABELS = {"PIL": "Pillow", "numpy": "numpy", "cv2": "opencv", "yaml": "PyYAML",
                 "pystray": "托盘 pystray"}


def required_modules(platform: str | None = None) -> tuple[str, ...]:
    """运行依赖；Windows 额外包含托盘库 pystray，缺它托盘图标不会显示。"""
    if (platform or sys.platform) == "win32":
        return REQUIRED_MODULES + ("pystray",)
    return REQUIRED_MODULES


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _which(names: tuple[str, ...]) -> str | None:
    for name in names:
        path = find_cli(name)
        if path:
            return path
    return None


def _run(cmd: list[str], timeout: int = 20) -> tuple[int | None, str]:
    # 子进程沿用控制台自己的环境：lark-cli 按 workspace 存登录态，
    # 发消息和查状态必须读同一份配置，否则会把已登录说成未登录
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout,
                              creationflags=no_window())
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    text = (proc.stdout or proc.stderr or b"").decode("utf-8", "replace").strip()
    return proc.returncode, text


_STATUS_LABELS = {
    "ready": "已登录", "authorized": "已登录",
    "needs_refresh": "已登录（令牌自动续期）",
    "expired": "授权已过期",
}


def _expired(iso: str, now: float) -> bool:
    try:
        return datetime.fromisoformat(iso).timestamp() < now
    except ValueError:
        return False


def _doubao_account(text: str) -> tuple[str, str]:
    """从 doubao auth status 文本里取用户 ID，返回 (侧栏简称, 完整 ID)。"""
    match = re.search(r"用户\s*ID[：:]\s*(\d+)", text)
    if not match:
        return "", ""
    uid = match.group(1)
    return "…" + uid[-6:] if len(uid) > 6 else uid, uid


def _lark_identity(text: str, now: float) -> tuple[bool, str, str, str]:
    """返回 (可用, 状态文案, 账号名, 完整账号信息)。"""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return True, "已登录", "", ""
    ids = data.get("identities") or {}
    user = ids.get("user") or {}
    bot = ids.get("bot") or {}
    name = user.get("userName") or ""
    open_id = user.get("openId") or ""
    account = name or ("…" + open_id[-6:] if open_id else "")
    full = " · ".join(part for part in (name, open_id) if part)
    refresh = user.get("refreshExpiresAt") or ""
    if refresh and _expired(refresh, now):
        return False, "授权已过期", account, full
    status = user.get("status") or bot.get("status") or ""
    if status:
        return True, _STATUS_LABELS.get(status, status), account, full
    return True, "已登录", account, full


def _item(key: str, label: str, ok: bool, detail: str, *,
          required: bool = True, hint: str = "", level: str | None = None,
          account: str = "", account_full: str = "", fix: str = "",
          modules: list[dict] | None = None) -> dict:
    return {
        "key": key, "label": label, "ok": ok, "required": required,
        "level": level or ("ok" if ok else ("error" if required else "warn")),
        "detail": detail, "hint": "" if ok else hint, "account": account,
        "account_full": account_full, "fix": "" if ok else fix,
        "modules": modules or [],
    }


def _check_workspace(cfg) -> dict:
    root = Path(cfg.watch_root)
    staging = Path(cfg.staging_root)
    problems = []
    if not root.is_dir():
        problems.append(f"素材库不存在：{root}")
    if not staging.parent.exists():
        problems.append(f"运行目录不存在：{staging.parent}")
    if problems:
        return _item("workspace", "工作区", False, "；".join(problems),
                     hint="运行一次 scripts/check_env.py 自动建工作区",
                     fix="python scripts/bootstrap.py")
    return _item("workspace", "工作区", True, "素材库就绪")


def check(cfg, *, now: float | None = None, service_status: dict | None = None) -> dict:
    """返回 {ok, level, checked_at, checks}；不抛异常。

    service_status 由控制台传入进程内执行器状态；为空时回退读取旧心跳文件（独立调用场景）。
    """
    now = time.time() if now is None else now
    checks: list[dict] = []

    present: list[str] = []
    missing: list[str] = []
    modules: list[dict] = []
    for name in required_modules():
        label = MODULE_LABELS.get(name, name)
        ok = _has_module(name)
        modules.append({"name": label, "ok": ok})
        (present if ok else missing).append(label)
    detail = ("全部可用：" + "、".join(present)) if not missing else (
        "缺少 " + "、".join(missing) + ("；可用 " + "、".join(present) if present else ""))
    checks.append(_item(
        "python", "运行依赖", not missing, detail, modules=modules,
        hint="点「一键安装」补齐依赖，或让豆包工作自动安装",
        fix="python scripts/install_all.py",
    ))

    doubao = _which(("doubao", "doubao.cmd"))
    if not doubao:
        checks.append(_item("doubao", "豆包", False, "未找到 doubao",
                            hint="点控制台「一键安装」自动安装豆包 CLI；装好后在系统设置里点「重新登录」",
                            fix="npm install -g @bytedance/doubao-cli"))
    else:
        code, text = _run([doubao, "auth", "status"])
        ok = code == 0
        short, full = _doubao_account(text) if ok else ("", "")
        checks.append(_item(
            "doubao", "豆包", ok,
            "已登录" if ok else (text.splitlines() or ["未登录"])[0][:80],
            account=short, account_full=full,
            hint="在系统设置里点「重新登录」，或执行 doubao auth login",
            fix="npm install -g @bytedance/doubao-cli"))

    lark = _which(("lark-cli", "lark-cli.cmd"))
    if not lark:
        checks.append(_item("feishu", "飞书", False, "未找到 lark-cli",
                            hint="点控制台「一键安装」自动安装 lark-cli；装好后在系统设置里点「重新登录」",
                            fix="npx @larksuite/cli@latest install"))
    else:
        code, text = _run([lark, "auth", "status"])
        lowered = text.lower()
        if code != 0 and ("unknown command" in lowered or "未知命令" in text
                          or "unknown flag" in lowered):
            checks.append(_item(
                "feishu", "飞书", True,
                "CLI 可用（当前版本不支持 auth status，登录状态未验证）",
                hint="", fix=""))
        elif code != 0:
            checks.append(_item(
                "feishu", "飞书", False, (text.splitlines() or ["未登录"])[0][:80],
                hint="lark-cli auth login；账号不对先 lark-cli auth logout",
                fix="npx @larksuite/cli@latest install"))
        else:
            # 令牌过期时间是真实 epoch；调用方的 now 可能是 local_now（窗口口径），
            # 不能直接比较，否则东八区会提前 8 小时判过期。
            ok, detail, account, account_full = _lark_identity(text, time.time())
            checks.append(_item(
                "feishu", "飞书", ok, detail, account=account,
                account_full=account_full,
                hint="在系统设置里点「重新登录」，或执行 lark-cli auth login",
                fix="npx @larksuite/cli@latest install"))

    checks.append(_check_workspace(cfg))

    service_detail = ("运行中 · 0s" if service_status.get("running")
                      else "未运行（按需启动）") if service_status is not None else "未运行（按需启动）"
    # 心跳文件只用于兼容旧版本执行器，新架构下不存在
    heartbeat = Path(cfg.staging_root) / "heartbeat.json"
    if service_status is None and heartbeat.exists():
        try:
            data = json.loads(heartbeat.read_text(encoding="utf-8"))
            age = max(0, round(now - float(data.get("at", 0))))
            if age <= 120:
                service_detail = f"运行中 · {age}s"
            elif age < 3600:
                service_detail = f"未运行 · {max(1, age // 60)} 分钟前"
            else:
                service_detail = f"未运行 · {age // 3600} 小时前"
        except (OSError, ValueError, TypeError):
            service_detail = "心跳文件不可读"
    # 执行器按需启动，「没在跑」是正常状态，不当作异常告警
    checks.append(_item("service", "执行器", True, service_detail, required=False,
                        hint="在系统设置里启动，或 python scripts/run.py --config <工作区>/config.yaml",
                        fix=""))

    node = _which(("node",))
    npx = _which(("npx",))
    checks.append(_item("node", "公网隧道", bool(node and npx),
                        "已安装" if node and npx else "未安装",
                        required=False, hint="需要手机远程审核时安装 Node.js",
                        fix="winget install OpenJS.NodeJS.LTS"))

    required_failed = [c for c in checks if c["required"] and not c["ok"]]
    warned = [c for c in checks if not c["required"] and not c["ok"]]
    level = "error" if required_failed else ("warn" if warned else "ok")
    return {
        "ok": not required_failed,
        "level": level,
        "checked_at": now,
        "checks": checks,
    }
