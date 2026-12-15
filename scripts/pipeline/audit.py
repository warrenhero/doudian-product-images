"""批次审计日志：`05_日志/<批次>.json` 的追加写入。

每一步处理结束后追加一条 step；先写临时文件再 os.replace，避免读到半截 JSON。
同一批次由单进程串行处理，不需要文件锁。
"""

import json
import os
from datetime import datetime
from pathlib import Path


def _iso(now: float | None) -> str:
    return datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds") \
        if now is not None else datetime.now().astimezone().isoformat(timespec="seconds")


def log_path(product_dir: Path, batch: str) -> Path:
    return Path(product_dir) / "05_日志" / f"{batch}.json"


def append(product_dir: Path, batch: str, product: str, step: str,
           payload: dict | None = None, now: float | None = None) -> Path:
    """向批次日志追加一条记录并返回日志路径；文件不存在时新建。"""
    path = log_path(product_dir, batch)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
    else:
        data = {}
    data.setdefault("batch", batch)
    data.setdefault("product", product)
    data.setdefault("started_at", _iso(now))
    data.setdefault("steps", [])
    data["steps"].append({"step": step, "at": _iso(now), **(payload or {})})
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return path
