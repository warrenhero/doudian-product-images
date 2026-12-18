"""程序对外版本号：根目录 VERSION 为唯一来源，语义化版本比较。"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VERSION_FILE = ROOT / "VERSION"
_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


def current_version() -> str:
    """读取程序根目录 VERSION；缺失或为空返回 0.0.0。"""
    try:
        text = VERSION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return "0.0.0"
    return text or "0.0.0"


def parse_version(text: str) -> tuple[int, int, int] | None:
    """解析 1.2.3 / v1.2.3；其他格式返回 None。"""
    match = _VERSION_RE.match(str(text or "").strip())
    if not match:
        return None
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def is_newer(latest: str, current: str) -> bool:
    """latest 是否严格新于 current；任一版本非法时返回 False。"""
    left = parse_version(latest)
    right = parse_version(current)
    if left is None or right is None:
        return False
    return left > right
