"""主图软键：把 Seedream 白底成品转成 RGBA，保留模型原生软边，不重建硬轮廓。

alpha 由像素反解：P = a*F + (1-a)*255，用最小通道近似 F 的最暗值。
外圈环带内的中性灰（模型画的投影）置透明；暖色主体内的投影不动。
"""

import cv2
import numpy as np
from PIL import Image

_FLOOR = 90.0
# 暗色中性部件（深蓝拉链、黑色扣子、深色内衬）也算主体，不能被当阴影清掉
_DARK_FLOOR = 110.0
# 只清除比这更亮的中性灰（模型画的浅灰投影），暗色中性像素保留
_SHADOW_MIN = 130.0


def _fill_holes(mask: np.ndarray) -> np.ndarray:
    ff = mask.copy()
    m2 = np.zeros((mask.shape[0] + 2, mask.shape[1] + 2), np.uint8)
    cv2.floodFill(ff, m2, (0, 0), 1)
    out = mask.copy()
    out[ff == 0] = 1
    return out


def _solid_subject(lo: np.ndarray, spread: np.ndarray, alpha: np.ndarray) -> np.ndarray:
    """主体二值掩膜：暖色/带色/暗色主体经闭运算与填洞后得到不透明保护区域。"""
    # 主体靠「暖色/带色 + 暗色」判定；模型画的投影是浅中性灰，不能按暗度算主体。
    # 深色中性部件（拉链、扣子、内衬）同样属于衣物，必须算进主体，否则会被当投影抠掉。
    warm = (((spread > 22) | (lo < _DARK_FLOOR)) & (alpha > 0.35)).astype(np.uint8)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(warm, 8)
    if count > 1:
        keep = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
        warm = (labels == keep).astype(np.uint8)
    if cv2.countNonZero(warm) < warm.size * 0.02:
        # 浅色主体（白/米白/浅灰）上只有 logo、印花是深色或带色时，上面的掩膜
        # 只抓到小块配饰：退回「比纯白暗一点」的明度掩膜，避免整件主体被清成透明。
        fallback = (lo < 250).astype(np.uint8)
        fallback = cv2.morphologyEx(fallback, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
        count, labels, stats, _ = cv2.connectedComponentsWithStats(fallback, 8)
        if count > 1:
            keep = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
            fallback = (labels == keep).astype(np.uint8)
        if cv2.countNonZero(fallback) > cv2.countNonZero(warm):
            warm = fallback
    solid = cv2.morphologyEx(warm, cv2.MORPH_CLOSE, np.ones((31, 31), np.uint8))
    return _fill_holes(solid).astype(bool)


def subject_protect_mask(rgb: np.ndarray, floor: float = _FLOOR) -> np.ndarray:
    """返回不带透明度的主体保护掩膜（bool，无半透明值）：识别出的主体区域 True。"""
    rgb = np.asarray(rgb, dtype=np.float32)
    lo = rgb.min(axis=2)
    spread = rgb.max(axis=2) - lo
    alpha = np.clip((255.0 - lo) / (255.0 - floor), 0.0, 1.0)
    return _solid_subject(lo, spread, alpha)


def soft_key(rgb: np.ndarray, floor: float = _FLOOR) -> tuple[np.ndarray, np.ndarray]:
    """返回（去白后的 RGB、alpha）；rgb 为 float32 0-255，形状 HxWx3。"""
    rgb = np.asarray(rgb, dtype=np.float32)
    lo = rgb.min(axis=2)
    spread = rgb.max(axis=2) - lo
    alpha = np.clip((255.0 - lo) / (255.0 - floor), 0.0, 1.0)

    # 识别主体后锁定不透明保护掩膜：后续去底清阴影、反解白底均不得改主体颜色。
    solid_mask = _solid_subject(lo, spread, alpha)
    solid = solid_mask.astype(np.uint8)
    if not solid_mask.any():
        # 找不到任何主体线索时按软 alpha 原样返回，宁可留白底也不要清空整图
        alpha = np.where(alpha < 0.04, 0.0, alpha).astype(np.float32)
        a = alpha[:, :, None]
        clean = np.clip((rgb - (1 - a) * 255.0) / np.maximum(a, 1e-3), 0, 255)
        return clean.astype(np.float32), alpha
    inner = cv2.erode(solid, np.ones((7, 7), np.uint8)) > 0
    alpha = np.where(inner, 1.0, alpha).astype(np.float32)
    alpha = np.where(solid == 0, np.minimum(alpha, 0.98), alpha).astype(np.float32)

    # 外圈只清浅中性灰投影；暗色中性像素（拉链、内衬、五金）保留，避免白底图出现缺口
    outer_band = (cv2.dilate(solid, np.ones((81, 81), np.uint8)) > 0) & (solid == 0)
    shadowish = outer_band & (spread < 18) & (lo >= _SHADOW_MIN)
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

    # 保护掩膜内为主体：恢复原始 RGB 并强制完全不透明，禁止任何去底/阴影处理改色
    clean[solid_mask] = rgb[solid_mask]
    alpha[solid_mask] = 1.0
    return clean.astype(np.float32), alpha.astype(np.float32)


def to_rgba(image: Image.Image, floor: float = _FLOOR) -> Image.Image:
    rgb = np.asarray(image.convert("RGB")).astype(np.float32)
    clean, alpha = soft_key(rgb, floor)
    return Image.fromarray(np.dstack([clean, alpha * 255.0]).round().astype(np.uint8), "RGBA")
