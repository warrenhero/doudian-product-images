"""首次运行自动创建飞书审核群：建群 → 拉当前用户 → 转群主 → 写回 config。

机器人在群里只是投递通道，群主必须是实际审核人，否则拉人、改设置都要绕到开放平台。
所有外部调用经 run_fn 注入，便于测试；不依赖 GUI，也不打印任何凭据。
"""

import contextlib
import json
import os
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from pipeline.feishu import _as_args, _parse_key
from pipeline.proc import no_window, resolve_cli

SubprocessFn = Callable[[list[str]], tuple[int, str]]

_TIMEOUT = 60
GROUP_NAME_PREFIX = "商品图审核"
LOCK_NAME = "ensure_group.lock"
LOCK_TIMEOUT = 120
# 进程崩溃留下的锁超过这个时间就当作失效，否则会永久挡住后面所有建群
LOCK_STALE_SECONDS = 600


@dataclass
class GroupResult:
    """建群结果；chat_id 为空表示没建成，note 是给用户看的一句话。"""

    chat_id: str
    created: bool
    note: str


def _run_in(lark_cli: str) -> SubprocessFn:
    """真实执行 lark-cli，超时/启动失败折算为错误码，不抛异常。"""

    def run(cmd: list[str]) -> tuple[int, str]:
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8",
                errors="replace",
                timeout=_TIMEOUT, creationflags=no_window(),
            )
        except subprocess.TimeoutExpired:
            return 124, "timeout"
        except OSError as exc:
            return 127, str(exc)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")

    return run


def current_user(run_fn: SubprocessFn, lark_cli: str = "lark-cli") -> tuple[str, str]:
    """返回当前登录用户的 (open_id, 昵称)；未登录返回 ("", "")。"""
    code, output = run_fn([lark_cli, "auth", "status"])
    if code != 0:
        return "", ""
    open_id = _parse_key(output, "openId") or ""
    name = _parse_key(output, "userName") or ""
    return open_id, name


def default_group_name(hostname: str | None = None) -> str:
    """群名带机器名，同一账号装多台时不会重名。"""
    tag = (hostname or socket.gethostname() or "").strip()
    return f"{GROUP_NAME_PREFIX}-{tag}" if tag else GROUP_NAME_PREFIX


def _chats_of(output: str) -> list[dict]:
    """从 +/- 命令的 JSON 输出里取群列表；兼容 chats / items 两种字段。"""
    try:
        data = json.loads(output)
    except (TypeError, ValueError):
        return []
    payload = data.get("data") if isinstance(data, dict) else None
    if not isinstance(payload, dict):
        return []
    for key in ("chats", "items"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def find_group_by_name(name: str, run_fn: SubprocessFn,
                       lark_cli: str = "lark-cli", identity: str = "") -> str:
    """按群名找机器人已在的群，返回 chat_id；找不到返回空串。

    建群前先查一次：并发入口（安装、bootstrap、控制台启动、重新登录）
    可能刚建好还没写回配置，这一步能直接复用，避免留下同名空群。
    """
    code, output = run_fn([
        lark_cli, "im", "+chat-search", "--query", name, "--json", *_as_args(identity),
    ])
    if code != 0:
        return ""
    for item in _chats_of(output):
        if str(item.get("name") or "").strip() != name:
            continue
        chat_id = str(item.get("chat_id") or "")
        if chat_id:
            return chat_id
    return ""


@contextlib.contextmanager
def _group_lock(cfg, timeout: float = LOCK_TIMEOUT):
    """跨进程独占锁；拿不到锁时 yield False。

    用 O_CREAT|O_EXCL 建锁文件实现，Windows / macOS / Linux 行为一致。
    锁不可用（目录不可写等）时按「已拿到」处理，宁可多建也不阻塞安装。
    """
    from .state_paths import GROUP_LOCK_FILE, state_root
    path = state_root(cfg) / GROUP_LOCK_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        yield True
        return
    deadline = time.monotonic() + timeout
    fd = None
    while True:
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            break
        except FileExistsError:
            try:
                if time.time() - path.stat().st_mtime > LOCK_STALE_SECONDS:
                    path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                yield False
                return
            time.sleep(0.5)
        except OSError:
            yield True
            return
    try:
        yield True
    finally:
        try:
            os.close(fd)
        finally:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def _reload_cfg(config_path: Path):
    """锁内重新读一次配置：等锁期间别的进程可能已经写好了 chat_id。"""
    try:
        from pipeline.config import load_config
        return load_config(Path(config_path))
    except Exception:
        return None


def create_group(name: str, open_id: str, run_fn: SubprocessFn,
                 lark_cli: str = "lark-cli", identity: str = "") -> tuple[str, str]:
    """以机器人身份建群并把群主直接设为 open_id，返回 (chat_id, 错误信息)。"""
    code, output = run_fn([
        lark_cli, "im", "+chat-create", *_as_args(identity),
        "--name", name, "--users", open_id, "--owner", open_id,
    ])
    chat_id = _parse_key(output, "chat_id") if code == 0 else ""
    if chat_id:
        return chat_id, ""
    # 部分租户不允许建群时直接指定用户为群主，退化为建群后单独转让。
    code, output = run_fn([
        lark_cli, "im", "+chat-create", *_as_args(identity),
        "--name", name, "--users", open_id,
    ])
    chat_id = _parse_key(output, "chat_id") if code == 0 else ""
    if not chat_id:
        return "", output.strip()[:300] or "建群失败"
    transfer_group_owner(chat_id, open_id, run_fn, lark_cli, identity)
    return chat_id, ""


def transfer_group_owner(chat_id: str, open_id: str, run_fn: SubprocessFn,
                         lark_cli: str = "lark-cli", identity: str = "") -> bool:
    """把群主转给 open_id；失败只返回 False，不影响建群结果。"""
    code, _output = run_fn([
        lark_cli, "im", "chats", "update", "--chat-id", chat_id,
        "--user-id-type", "open_id",
        "--data", json.dumps({"owner_id": open_id}, ensure_ascii=False),
        *_as_args(identity), "--yes",
    ])
    return code == 0


def ensure_group(cfg, config_path: Path, *, run_fn: SubprocessFn | None = None,
                 hostname: str | None = None,
                 lock_timeout: float = LOCK_TIMEOUT) -> GroupResult:
    """config 里没有 chat_id 时建群并写回；已有则原样返回，不做任何调用。

    安装、bootstrap、控制台启动、重新登录四个入口都会调到这里，
    所以整段「检查 → 建群 → 写回」必须持跨进程锁，否则几秒空窗就会各建一个同名群。
    """
    chat_id = str(getattr(cfg.feishu, "chat_id", "") or "")
    if chat_id:
        return GroupResult(chat_id=chat_id, created=False, note="")

    with _group_lock(cfg, lock_timeout) as acquired:
        if not acquired:
            return GroupResult(
                chat_id="", created=False,
                note="另一个进程正在创建审核群，本次跳过；稍后重新打开控制台会补上。")

        fresh = _reload_cfg(config_path) if config_path else None
        if fresh is not None:
            cfg = fresh
        # 等锁期间别的入口可能已经建好并写回了配置
        chat_id = str(getattr(cfg.feishu, "chat_id", "") or "")
        if chat_id:
            return GroupResult(chat_id=chat_id, created=False, note="")

        lark_cli = getattr(cfg.feishu, "lark_cli", "lark-cli") or "lark-cli"
        # 安装后 PATH 未刷新时 config 里仍是裸名；和发送卡片的 feishu.py 一样先解析真实路径
        lark_cli = resolve_cli(lark_cli)
        identity = getattr(cfg.feishu, "identity", "")
        run = run_fn or _run_in(lark_cli)
        open_id, user_name = current_user(run, lark_cli)
        if not open_id:
            return GroupResult(
                chat_id="", created=False,
                note="飞书未登录，暂未创建审核群；执行 lark-cli auth login 后重新运行会自动创建。",
            )

        name = default_group_name(hostname)
        existing = find_group_by_name(name, run, lark_cli, identity)
        if existing:
            _write_chat_id(config_path, existing)
            return GroupResult(chat_id=existing, created=False,
                               note=f"已复用现有审核群「{name}」，未重复创建。")

        chat_id, error = create_group(name, open_id, run, lark_cli, identity)
        if not chat_id:
            return GroupResult(chat_id="", created=False,
                               note=f"审核群创建失败：{error}；可在控制台手动填写群 ID。")

        _write_chat_id(config_path, chat_id)
        who = f"（{user_name}）" if user_name else ""
        return GroupResult(chat_id=chat_id, created=True,
                           note=f"已创建飞书审核群「{name}」并把群主转给你{who}。")


def _write_chat_id(config_path: Path, chat_id: str) -> None:
    """只改 feishu.chat_id，其余配置保持原样。"""
    from pipeline.config import patch_config_file

    def mutate(data: dict) -> None:
        section = data.get("feishu")
        if not isinstance(section, dict):
            section = {}
            data["feishu"] = section
        section["chat_id"] = chat_id

    patch_config_file(Path(config_path), mutate)
