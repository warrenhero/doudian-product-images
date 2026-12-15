"""处理进度文件：worker 逐张写入，控制台轮询读取。

两个进程（执行器与控制台）只通过 `staging_root/progress.json` 交换数据；
写入走临时文件 + `os.replace`，避免控制台读到半截 JSON。
"""

import json
import os
from pathlib import Path

PROGRESS_FILE = "progress.json"


def _path(staging_root: Path) -> Path:
    return Path(staging_root) / PROGRESS_FILE


def write_progress(staging_root: Path, data: dict) -> None:
    """原子写入进度；目录不存在时自动创建。"""
    target = _path(staging_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(PROGRESS_FILE + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, default=str), encoding="utf-8")
    os.replace(tmp, target)


def read_progress(staging_root: Path) -> dict | None:
    """读取进度；文件不存在、无法解析或不是对象时返回 None。"""
    try:
        data = json.loads(_path(staging_root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def clear_progress(staging_root: Path) -> None:
    """删除进度文件（幂等）。"""
    try:
        _path(staging_root).unlink(missing_ok=True)
    except OSError:
        pass
