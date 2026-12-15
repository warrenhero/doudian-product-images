"""服务心跳：服务每 30 秒写一次 heartbeat.json，守护任务据此判断进程是否卡死。

时间由调用方传入（与编排器同一时钟，即 local_now），便于测试注入假时钟。
写入采用临时文件 + os.replace，避免守护进程读到半截 JSON。
"""

import json
import math
import os
from pathlib import Path


def write_heartbeat(path: Path, queue_len: int, current: str, now: float) -> None:
    """写入 {"at": now, "queue": 队列长度, "current": 当前款名}。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    payload = {"at": now, "queue": queue_len, "current": current}
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def heartbeat_stale(path: Path, now: float, max_age: int = 120) -> bool:
    """心跳距 now 超过 max_age 秒即过期；文件缺失、损坏或 at 非有限数视为过期。"""
    try:
        at = float(json.loads(Path(path).read_text(encoding="utf-8"))["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return True
    if not math.isfinite(at):
        return True
    return now - at > max_age
