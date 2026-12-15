"""分割适配层：把商品图转成 bool 主体掩膜。

这是 P0 的默认基线（背景色距离法），P0 结论出来后可在不改接口的前提下
换成 rembg 等模型后端，调用方无需改动。
"""

from typing import Callable

import cv2
import numpy as np
from PIL import Image

Segmenter = Callable[[Image.Image], np.ndarray]

# 四角各取的比例，与 metrics.corner_mean 保持一致
_CORNER_RATIO = 0.08


def _background_color(rgb: np.ndarray) -> np.ndarray:
    """四角各取 8% 方块像素的逐通道中位数，作为背景色。"""
    height, width = rgb.shape[:2]
    bh = max(1, int(height * _CORNER_RATIO))
    bw = max(1, int(width * _CORNER_RATIO))
    corners = np.concatenate(
        [
            rgb[:bh, :bw],
            rgb[:bh, -bw:],
            rgb[-bh:, :bw],
            rgb[-bh:, -bw:],
        ],
        axis=0,
    ).reshape(-1, 3)
    return np.median(corners, axis=0).astype(np.float64)


def _fill_holes(mask: np.ndarray) -> np.ndarray:
    """反色掩膜四周补 1 像素背景边界后从 (0,0) floodFill，边界不可达的 0 区域即为洞并填实。"""
    inverted = cv2.bitwise_not(mask)
    padded = cv2.copyMakeBorder(
        inverted, 1, 1, 1, 1, cv2.BORDER_CONSTANT, value=255
    )
    ff_mask = np.zeros((padded.shape[0] + 2, padded.shape[1] + 2), np.uint8)
    cv2.floodFill(padded, ff_mask, (0, 0), 0)
    holes = padded[1:-1, 1:-1]
    return cv2.bitwise_or(mask, holes)


def _luma_fallback(rgb: np.ndarray, background: np.ndarray) -> np.ndarray | None:
    """浅色主体兜底：颜色距离过不了阈值时改用与背景的明度差。

    只接受"一整块、不贴四边、面积 5%-60%"的区域：面料微距那种满幅纹理连到
    四边，不会被当成主体，避免纹理图被裁成一小块。
    """
    weights = np.array([0.299, 0.587, 0.114])
    luma = rgb.astype(np.float64) @ weights
    diff = np.abs(luma - float(background @ weights))
    mask = (diff > 12).astype(np.uint8) * 255

    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    if count <= 1:
        return None
    largest = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    mask = np.where(labels == largest, 255, 0).astype(np.uint8)
    mask = _fill_holes(mask)

    area = mask.size
    filled = int(np.count_nonzero(mask))
    if not (0.05 * area <= filled <= 0.60 * area):
        return None
    rows = np.flatnonzero(np.any(mask, axis=1))
    cols = np.flatnonzero(np.any(mask, axis=0))
    if (rows.size == 0 or cols.size == 0
            or rows[0] == 0 or cols[0] == 0
            or rows[-1] == mask.shape[0] - 1 or cols[-1] == mask.shape[1] - 1):
        return None
    return mask


def segment_subject(img: Image.Image, tolerance: int = 18) -> np.ndarray:
    """背景色距离法：与四角背景色的 RGB 欧氏距离超过 tolerance*3 记为前景。

    白/米白/浅灰主体与白底的颜色距离过不了阈值时，退回明度差兜底。
    """
    rgb = np.asarray(img.convert("RGB"))
    background = _background_color(rgb)
    distance = np.linalg.norm(rgb.astype(np.float64) - background, axis=2)
    mask = (distance > tolerance * 3).astype(np.uint8) * 255

    # 开运算去掉零星噪点
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))

    # 只保留面积最大的连通域
    count, labels, stats, _centroids = cv2.connectedComponentsWithStats(
        mask, connectivity=8
    )
    if count > 1:
        largest = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
        mask = np.where(labels == largest, 255, 0).astype(np.uint8)
    else:
        mask = np.zeros_like(mask)

    mask = _fill_holes(mask)
    if np.count_nonzero(mask) < mask.size * 0.005:
        # 颜色距离几乎没抓到任何东西：浅色主体按明度差再试一次
        alt = _luma_fallback(rgb, background)
        if alt is not None:
            mask = alt
    return mask.astype(bool)


def _rembg_segmenter(img: Image.Image) -> np.ndarray:
    """rembg 后端：用 remove() 得到 RGBA，alpha>0 视为前景。"""
    from rembg import remove

    cutout = remove(img.convert("RGBA"))
    return np.asarray(cutout)[:, :, 3] > 0


_SEGMENTERS: dict[str, Segmenter] = {
    "color": segment_subject,
    "rembg": _rembg_segmenter,
}


def load_segmenter(name: str = "color") -> Segmenter:
    """按名字加载分割后端，未知名字或后端未安装时抛 RuntimeError。"""
    if name not in _SEGMENTERS:
        raise RuntimeError(f"未知分割后端: {name}")
    if name == "rembg":
        try:
            import rembg  # noqa: F401
        except ImportError as exc:
            raise RuntimeError("rembg 未安装") from exc
    return _SEGMENTERS[name]


def subject_alpha(img: Image.Image, seg: Segmenter) -> Image.Image:
    """在 RGBA 图上把掩膜外的 alpha 置 0，RGB 像素保持不变。"""
    mask = np.asarray(seg(img)).astype(bool)
    rgba = np.asarray(img.convert("RGBA")).copy()
    rgba[:, :, 3][~mask] = 0
    return Image.fromarray(rgba, "RGBA")
