"""豆包 CLI 会话记录：按款归组、按款清理。

豆包 CLI 没有「项目」概念（`--help` 只有会话列表、delete、rename），会话落在
`%LOCALAPPDATA%\\doubao_cli\\agent_mode\\<工作区>\\workspace\\.sessions\\<会话ID>\\`。
编排器单槽顺序处理，「某款开始前后会话目录的差集」正好是这款新建的会话，据此归组；
控制台可按款批量删除，删的是本机缓存（会话正文、附件、轨迹），不影响登录与生图。
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

SESSIONS_FILE = "doubao_sessions.json"
ACTIVE = frozenset({"queued", "retrying", "sealing", "archiving", "selecting", "refining",
                    "laying_out", "verifying"})


def roots() -> list[Path]:
    """本机所有 CLI 工作区下的 `.sessions` 目录；非 Windows 或未安装时为空。"""
    base = os.environ.get("LOCALAPPDATA") or ""
    if not base:
        return []
    pattern = Path(base) / "doubao_cli" / "agent_mode"
    try:
        return [p for p in pattern.glob("*/workspace/.sessions") if p.is_dir()]
    except OSError:
        return []


def snapshot() -> set[str]:
    """当前存在的会话 ID 集合。"""
    found: set[str] = set()
    for root in roots():
        try:
            found.update(p.name for p in root.iterdir() if p.is_dir())
        except OSError:
            continue
    return found


def _size(path: Path) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            try:
                total += (Path(dirpath) / name).stat().st_size
            except OSError:
                continue
    return total


def load(staging_root: Path) -> dict[str, dict]:
    path = Path(staging_root) / SESSIONS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(staging_root: Path, data: dict[str, dict]) -> None:
    path = Path(staging_root) / SESSIONS_FILE
    tmp = path.with_name(SESSIONS_FILE + ".tmp")
    try:
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def record(staging_root: Path, task_id: str, product: str, before: set[str]) -> list[str]:
    """把本次新增的会话记到该款名下；返回新增的会话 ID。"""
    ids = sorted(snapshot() - before)
    if not ids:
        return []
    data = load(staging_root)
    entry = data.setdefault(task_id, {"product": product, "ids": [], "updated_at": 0.0})
    entry["product"] = product or entry.get("product", "")
    entry["ids"] = sorted(set(entry.get("ids") or []) | set(ids))
    entry["updated_at"] = time.time()
    _save(staging_root, data)
    return ids


def _remove(session_id: str) -> bool:
    """删掉本机会话目录；只动 `.sessions` 下的直接子目录。"""
    removed = False
    for root in roots():
        target = root / session_id
        if not target.is_dir():
            continue
        try:
            shutil.rmtree(target)
            removed = True
        except OSError:
            continue
    return removed


def delete(staging_root: Path, task_ids: list[str]) -> dict:
    """按款批量删除会话；返回 {deleted, missing, task_ids}。"""
    data = load(staging_root)
    deleted = missing = 0
    for task_id in task_ids:
        entry = data.pop(task_id, None)
        for session_id in (entry or {}).get("ids") or []:
            if _remove(session_id):
                deleted += 1
            else:
                missing += 1
    _save(staging_root, data)
    return {"deleted": deleted, "missing": missing, "task_ids": task_ids}


def summary(staging_root: Path, tasks: dict[str, str]) -> list[dict]:
    """控制台列表：每款一行（款名、状态、会话数、占用字节）。tasks 为 {task_id: 状态}。"""
    rows = []
    for task_id, entry in load(staging_root).items():
        ids = entry.get("ids") or []
        size = 0
        for session_id in ids:
            for root in roots():
                target = root / session_id
                if target.is_dir():
                    size += _size(target)
                    break
        rows.append({
            "task_id": task_id,
            "product": entry.get("product") or "",
            "status": tasks.get(task_id, ""),
            "count": len(ids),
            "bytes": size,
            "updated_at": entry.get("updated_at") or 0.0,
        })
    rows.sort(key=lambda row: row["updated_at"], reverse=True)
    return rows
