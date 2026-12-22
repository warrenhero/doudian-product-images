"""运行时状态目录约定：state.db、口令、日志、每日计数、进度与飞书会话等集中存放。

新版工作区在 config.yaml 里显式配置 ``state.root``（默认 ``<workspace>/.state``），
暂存产物仍在 ``staging.root``；旧配置没有该项时回退到 ``staging.root``，行为不变。
调用方统一通过 ``state_root(cfg)`` / ``state_file(cfg, name)`` 取路径，不要再手写拼接。
"""

from __future__ import annotations

from pathlib import Path

DB_FILE = "state.db"
TOKEN_FILE = "console_token.txt"
CONSOLE_LOG = "console.log"
RESTART_LOG = "restart.log"
PUBLIC_URL_FILE = "review_public_url.txt"
DAILY_LIMIT_FILE = "daily_limit.json"
SESSIONS_FILE = "doubao_sessions.json"
PROGRESS_FILE = "progress.json"
TUNNEL_PID_FILE = "tunnel.pid"
TUNNEL_LOG = "tunnel.log"
GROUP_LOCK_FILE = "ensure_group.lock"
EXEC_LOCK_FILE = "executor.lock"
RESUME_FLAG_FILE = "resume_executor.flag"
SUPERVISOR_LOG = "supervisor.log"
TRAY_LOG = "tray.log"


def state_root(cfg) -> Path:
    """状态文件根目录：优先 config.state_root（已解析的绝对路径），否则沿用 staging.root。"""
    root = getattr(cfg, "state_root", None)
    if root:
        root = Path(root)
        # 未经 resolve_paths 的裸配置里相对路径不可靠，按旧约定回退到 staging.root
        if root.is_absolute():
            return root
    return Path(cfg.staging_root)


def state_file(cfg, name: str) -> Path:
    return state_root(cfg) / name
