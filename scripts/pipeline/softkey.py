"""主图软键：把 Seedream 白底成品转成 RGBA，保留模型原生软边，不重建硬轮廓。

alpha 由像素反解：P = a*F + (1-a)*255，用最小通道近似 F 的最暗值。
外圈环带内的中性灰（模型画的投影）置透明；暖色主体内的投影不动。
"""

import cv2
import numpy as np
from PIL import Image

_FLOOR = 90.0


def _fill_holes(mask: np.ndarray) -> np.ndarray:
    ff = mask.copy()
    m2 = np.zeros((mask.shape[0] + 2, mask.shape[1] + 2), np.uint8)
    cv2.floodFill(ff, m2, (0, 0), 1)
    out = mask.copy()
    out[ff == 0] = 1
    return out


def soft_key(rgb: np.ndarray, floor: float = _FLOOR) -> tuple[np.ndarray, np.ndarray]:
    """返回（去白后的 RGB、alpha）；rgb 为 float32 0-255，形状 HxWx3。"""
    lo = rgb.min(axis=2)
    spread = rgb.max(axis=2) - rgb.min(axis=2)
    alpha = np.clip((255.0 - lo) / (255.0 - floor), 0.0, 1.0)

    # 主体靠「暖色 + 有明度」判定；模型画的投影是中性灰，不能按暗度算主体
    warm = ((spread > 22) & (alpha > 0.35)).astype(np.uint8)
    if cv2.countNonZero(warm) < warm.size * 0.001:
        # 白/米白/浅灰主体几乎没有色差：退回「比纯白暗一点」的明度掩膜，
        # 否则 solid 为空，整图都会被当成背景清成透明。
        warm = (lo < 250).astype(np.uint8)
        warm = cv2.morphologyEx(warm, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(warm, 8)
    if count > 1:
        keep = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
        warm = (labels == keep).astype(np.uint8)
    solid = cv2.morphologyEx(warm, cv2.MORPH_CLOSE, np.ones((31, 31), np.uint8))
    solid = _fill_holes(solid)
    if cv2.countNonZero(solid) == 0:
        # 找不到任何主体线索时按软 alpha 原样返回，宁可留白底也不要清空整图
        alpha = np.where(alpha < 0.04, 0.0, alpha).astype(np.float32)
        a = alpha[:, :, None]
        clean = np.clip((rgb - (1 - a) * 255.0) / np.maximum(a, 1e-3), 0, 255)
        return clean.astype(np.float32), alpha
    inner = cv2.erode(solid, np.ones((7, 7), np.uint8)) > 0
    alpha = np.where(inner, 1.0, alpha).astype(np.float32)
    alpha = np.where(solid == 0, np.minimum(alpha, 0.98), alpha).astype(np.float32)

    outer_band = (cv2.dilate(solid, np.ones((81, 81), np.uint8)) > 0) & (solid == 0)
    shadowish = outer_band & (spread < 18)
    alpha = np.where(shadowish, 0.0, alpha).astype(np.float32)

    # 只留最大连通域，去掉零散碎点与轮廓外的 1px 细丝
    for threshold in (0.2, 0.05):
        fg = (alpha > threshold).astype(np.uint8)
        count, labels, stats, _ = cv2.connectedComponentsWithStats(fg, 8)
        if count > 1:
            keep = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
            alpha = np.where(labels == keep, alpha, 0.0).astype(np.float32)

    alpha = np.where(alpha < 0.04, 0.0, alpha).astype(np.float32)
    a = alpha[:, :, None]
    clean = np.clip((rgb - (1 - a) * 255.0) / np.maximum(a, 1e-3), 0, 255)
    clean = np.where(a > 0.02, clean, 255.0)
    return clean.astype(np.float32), alpha.astype(np.float32)


def to_rgba(image: Image.Image, floor: float = _FLOOR) -> Image.Image:
    rgb = np.asarray(image.convert("RGB")).astype(np.float32)
    clean, alpha = soft_key(rgb, floor)
    return Image.fromarray(np.dstack([clean, alpha * 255.0]).round().astype(np.uint8), "RGBA")
