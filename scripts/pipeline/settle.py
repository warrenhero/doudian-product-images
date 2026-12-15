"""落定判定与目录扫描：确认员工已上传完整个商品文件夹，避免边复制边处理。

`SettleTracker.observe` 显式接收快照与当前时间，调用方可用假时钟驱动，
测试无需真实等待。
"""

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

READY_FLAG = "_ready.flag"

# 系统垃圾文件，任何目录下都不算有效内容
_JUNK_NAMES = {"Thumbs.db", "desktop.ini"}


@dataclass(frozen=True)
class Snapshot:
    files: int
    total_bytes: int
    newest_mtime: float


def _is_junk(name: str) -> bool:
    """系统垃圾文件、Office 临时文件（~$ 前缀）与隐藏文件（. 前缀）。"""
    return name in _JUNK_NAMES or name.startswith("~$") or name.startswith(".")


def snapshot(dir: Path, exclude_dirs: set[str], exclude_ext: set[str]) -> Snapshot:
    """递归统计目录下的有效文件数与总字节数，同名排除目录整体跳过。

    没有任何有效文件时返回 files=0、newest_mtime=0.0。空快照不会落定，
    因此"至少 1 张 ≥600px 的 jpg/png"这类逐文件校验由调用方（watcher）
    在入队前完成，本函数只按扩展名与文件名做粗筛。
    遍历期间文件被删除/重命名（员工正在拖拽）属于常态，单个 stat 失败即跳过。
    """
    ext = {e.lower() for e in exclude_ext}
    files = 0
    total_bytes = 0
    newest_mtime = 0.0

    for current, dirnames, filenames in os.walk(dir):
        # 原地过滤，os.walk 不再深入被排除的目录
        dirnames[:] = [d for d in dirnames if d not in exclude_dirs]
        for name in filenames:
            if _is_junk(name) or Path(name).suffix.lower() in ext:
                continue
            try:
                stat = os.stat(os.path.join(current, name))
            except OSError:
                # 列目录与 stat 之间文件已消失，跳过即可，不中断整轮扫描
                continue
            files += 1
            total_bytes += stat.st_size
            newest_mtime = max(newest_mtime, stat.st_mtime)

    return Snapshot(files=files, total_bytes=total_bytes, newest_mtime=newest_mtime)


class SettleTracker:
    """按目录记录首次见到当前快照的时刻，快照保持不变的时长达到阈值才判定落定。

    allow_mtime_seed：单次运行（run.py --once）没有下一次扫描，首次见到快照时
    用文件的最新修改时间起算，已静置够 settle_seconds 的目录当轮即可落定。
    """

    def __init__(self, settle_seconds: int, *, allow_mtime_seed: bool = False):
        self.settle_seconds = settle_seconds
        self.allow_mtime_seed = allow_mtime_seed
        self._seen: dict[Path, tuple[Snapshot, float]] = {}

    def observe(self, dir: Path, snap: Snapshot, now: float) -> bool:
        """快照与上次相同且已稳定 settle_seconds 秒返回 True；任何变化重置计时。

        files==0（无有效图，例如只有 psd）直接返回 False 且不登记计时，
        保证空目录永远不会被判为落定、不会被入队。
        """
        if snap.files == 0:
            return False
        last = self._seen.get(dir)
        if last is None or last[0] != snap:
            first = now
            if self.allow_mtime_seed and snap.newest_mtime > 0:
                first = min(now, snap.newest_mtime)
            self._seen[dir] = (snap, first)
            return now - first >= self.settle_seconds
        return now - last[1] >= self.settle_seconds


def iter_products(root: Path, layout: str = "dated") -> Iterator[Path]:
    """按目录布局产出商品目录。

    dated：root/<日期>/<款名> 两层（旧库结构）。
    flat：root/<商品编码> 一层，跳过下划线开头的系统目录（如 _通用图）。
    """
    if layout == "flat":
        for product in Path(root).iterdir():
            if product.is_dir() and not product.name.startswith("_"):
                yield product
        return
    for date_dir in Path(root).iterdir():
        if not date_dir.is_dir():
            continue
        for product in date_dir.iterdir():
            if product.is_dir():
                yield product


def input_root(product_dir: Path, input_subdir: str) -> Path:
    """原图输入目录：flat 结构取款下的 01_原始资料，dated 结构就是款根。"""
    return Path(product_dir) / input_subdir if input_subdir else Path(product_dir)


def has_ready_flag(dir: Path) -> bool:
    """员工手动标记"已传完"时，目录下会存在 _ready.flag。"""
    return (Path(dir) / READY_FLAG).exists()
