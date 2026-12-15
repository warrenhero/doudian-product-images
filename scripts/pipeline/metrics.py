from dataclasses import dataclass

import cv2
import numpy as np

# sRGB -> XYZ (D65) 矩阵与白点
_RGB_TO_XYZ = np.array(
    [
        [0.4124564, 0.3575761, 0.1804375],
        [0.2126729, 0.7151522, 0.0721750],
        [0.0193339, 0.1191920, 0.9503041],
    ]
)
_WHITE = np.array([0.95047, 1.0, 1.08883])


@dataclass(frozen=True)
class Composition:
    height_ratio: float
    width_ratio: float
    center_offset: float


def iou(a: np.ndarray, b: np.ndarray) -> float:
    """两个同形状 bool 掩膜的交并比，并集为空返回 0.0。"""
    a = a.astype(bool)
    b = b.astype(bool)
    union = np.count_nonzero(a | b)
    if union == 0:
        return 0.0
    return float(np.count_nonzero(a & b)) / float(union)


def rgb_to_lab(rgb: tuple[int, int, int]) -> tuple[float, float, float]:
    """sRGB(0-255) 转 CIE L*a*b*，sRGB 线性化后经 D65 XYZ 再到 Lab。"""
    c = np.array(rgb, dtype=np.float64) / 255.0
    linear = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
    xyz = _RGB_TO_XYZ @ linear / _WHITE

    def f(t: float) -> float:
        if t > 0.008856:
            return t ** (1.0 / 3.0)
        return 7.787 * t + 16.0 / 116.0

    fx, fy, fz = (f(v) for v in xyz)
    return 116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz)


def delta_e(rgb1: tuple[int, int, int], rgb2: tuple[int, int, int]) -> float:
    """CIE76 色差：Lab 空间三通道欧氏距离。"""
    lab1 = np.array(rgb_to_lab(rgb1))
    lab2 = np.array(rgb_to_lab(rgb2))
    return float(np.linalg.norm(lab1 - lab2))


def laplacian_variance(gray: np.ndarray) -> float:
    """4 邻域拉普拉斯响应的方差，值越大越清晰。"""
    img = gray.astype(np.float64)
    lap = (
        img[:-2, 1:-1]
        + img[2:, 1:-1]
        + img[1:-1, :-2]
        + img[1:-1, 2:]
        - 4.0 * img[1:-1, 1:-1]
    )
    return float(lap.var())


def corner_mean(rgb: np.ndarray, ratio: float = 0.08) -> float:
    """四角各取 ratio 比例的方块，返回全部角块的 RGB 总均值。"""
    height, width = rgb.shape[:2]
    bh = max(1, int(height * ratio))
    bw = max(1, int(width * ratio))
    corners = np.concatenate(
        [
            rgb[:bh, :bw],
            rgb[:bh, -bw:],
            rgb[-bh:, :bw],
            rgb[-bh:, -bw:],
        ],
        axis=1,
    )
    return float(corners.mean())


def composition(mask: np.ndarray) -> Composition:
    """按掩膜前景 bounding box 计算高度/宽度占画布比例与水平居中偏移。"""
    height, width = mask.shape[:2]
    rows = np.flatnonzero(np.any(mask, axis=1))
    cols = np.flatnonzero(np.any(mask, axis=0))
    if rows.size == 0 or cols.size == 0:
        return Composition(0.0, 0.0, 0.0)
    top, bottom = rows[0], rows[-1]
    left, right = cols[0], cols[-1]
    bbox_height = bottom - top + 1
    bbox_width = right - left + 1
    center_x = (left + right) / 2.0
    return Composition(
        height_ratio=bbox_height / height,
        width_ratio=bbox_width / width,
        center_offset=abs(center_x - width / 2.0) / width,
    )


def halo_ratio(alpha: np.ndarray) -> float:
    """半透明边缘像素占前景像素的比例，前景为空时返回 0.0。"""
    foreground = np.count_nonzero(alpha > 0)
    if foreground == 0:
        return 0.0
    halo = np.count_nonzero((alpha > 0) & (alpha < 250))
    return float(halo) / float(foreground)


def component_count(mask: np.ndarray, min_area: int = 64) -> int:
    """8 邻域连通域中面积不小于 min_area 的个数，不含背景。"""
    count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(
        mask.astype(np.uint8), connectivity=8
    )
    areas = stats[1:, cv2.CC_STAT_AREA]
    return int(np.count_nonzero(areas >= min_area))


def dominant_color(rgb: np.ndarray, mask: np.ndarray) -> tuple[int, int, int]:
    """掩膜内像素各通道的中位数（int64），避免高光把均值拉偏；空掩膜返回 (0, 0, 0)。"""
    mask = mask.astype(bool)
    if not mask.any():
        return (0, 0, 0)
    pixels = rgb[mask].astype(np.int64)
    median = np.median(pixels, axis=0)
    return tuple(int(v) for v in median)
