"""按 EXIF 方向读取图片。

手机竖拍的照片像素是横的，方向只写在 EXIF 里；不先转正就直接裁剪、缩放、
拼图，成品会整体旋转 90°。所有"用户原图"入口统一走这里。
"""

from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageColor, ImageOps

# 细节图上下留白固定纯白，不随细节图背景色变化
DETAIL_PADDING_COLOR = "#FFFFFF"


def open_upright(path: Path) -> Image.Image:
    """打开图片并按 EXIF 转正；返回新对象，调用方负责 close（可 `with` 使用）。"""
    with Image.open(path) as img:
        return ImageOps.exif_transpose(img)


def normalize_vertical_padding(padding) -> tuple[int, int]:
    """规范化上下留白像素，非法或负数按 0 处理。"""
    def one(value) -> int:
        if isinstance(value, bool):
            return 0
        try:
            number = int(value)
        except (TypeError, ValueError):
            return 0
        return max(0, number)

    try:
        top, bottom = padding
    except (TypeError, ValueError):
        return 0, 0
    return one(top), one(bottom)


def detail_canvas(content: Image.Image, canvas_size: tuple[int, int],
                  padding) -> Image.Image:
    """把内容贴到纯白画布，上下留出指定像素的纯白边。"""
    width, height = canvas_size
    pad_top, _pad_bottom = normalize_vertical_padding(padding)
    base = Image.new("RGB", (width, height), ImageColor.getrgb(DETAIL_PADDING_COLOR))
    base.paste(content, (0, pad_top))
    return base


def pad_detail_image(img: Image.Image, padding) -> Image.Image:
    """细节图成品上下加纯白留白边：内容等比裁切后居中落版，画布尺寸不变。"""
    pad_top, pad_bottom = normalize_vertical_padding(padding)
    width, height = img.size
    if pad_top == 0 and pad_bottom == 0:
        return img.convert("RGB")
    content_h = max(1, height - pad_top - pad_bottom)
    content = ImageOps.fit(img.convert("RGB"), (width, content_h),
                           Image.Resampling.LANCZOS)
    return detail_canvas(content, (width, height), (pad_top, pad_bottom))


# 纯色底识别/抠图参数：边缘环带内与中位色最大通道差不超过 tolerance 视为同一底色
_PLAIN_BG_TOLERANCE = 12
_PLAIN_BG_BORDER = 4
_PLAIN_BG_MIN_RATIO = 0.8
_KEY_BG_TOLERANCE = 18
_KEY_MIN_FG_RATIO = 0.05
_KEY_MAX_FG_RATIO = 0.92
_KEY_MIN_COMPONENT_RATIO = 0.002
# 生成图背景为浅灰台面+柔和阴影时，只把与背景色差明显大于阴影的像素视为前景
_FG_BG_TOLERANCE = 36
# 不透明实拍图主体分割：边框主背景色簇 + LAB 距离 + 最大连通域
_PHOTO_MASK_EDGE = 384
_PHOTO_MASK_BORDER_RATIO = 0.04
_PHOTO_MASK_LAB_DELTA = 20.0
_PHOTO_MASK_KMEANS_K = 3
_PHOTO_MASK_MIN_RATIO = 0.02
_PHOTO_MASK_MAX_RATIO = 0.85


def has_real_alpha(img: Image.Image) -> bool:
    """图片是否带真实透明区域（存在 alpha<250 的像素）。"""
    if "A" not in img.getbands() and not (
            img.mode == "P" and "transparency" in img.info):
        return False
    alpha = np.asarray(img.convert("RGBA"))[:, :, 3]
    return bool(int(alpha.min()) < 250)


def resize_mask(mask: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    """最近邻把布尔掩膜缩放到目标 (width, height)。"""
    return np.asarray(
        Image.fromarray(mask.astype(np.uint8) * 255).resize(
            size, Image.Resampling.NEAREST
        )
    ) > 0


def erode_mask(mask: np.ndarray, pixels: int = 2) -> np.ndarray:
    """向内腐蚀布尔掩膜，剔除边缘抗锯齿/溢色像素；腐蚀为空时返回原掩膜。"""
    if pixels <= 0 or not mask.any():
        return mask
    kernel = np.ones((2 * pixels + 1, 2 * pixels + 1), np.uint8)
    eroded = cv2.erode(mask.astype(np.uint8), kernel).astype(bool)
    return eroded if eroded.any() else mask


def subject_mask(img: Image.Image) -> np.ndarray | None:
    """可信主体掩膜（原图尺寸的布尔数组）：只认真实透明通道。

    带真实 alpha 的 PNG 用 alpha>0 作为主体掩膜；不透明图不做颜色/四角
    背景猜测（浅色衣物、满幅特写、角被主体占据时极易误判），直接返回 None，
    调用方跳过主体级颜色操作，避免改坏衣物颜色或高光。
    """
    if not has_real_alpha(img):
        return None
    alpha = np.asarray(img.convert("RGBA"))[:, :, 3]
    mask = alpha > 0
    return mask if mask.any() else None


def photo_subject_mask(img: Image.Image, *,
                       edge: int = _PHOTO_MASK_EDGE
                       ) -> np.ndarray | None:
    """不透明实拍图主体掩膜：以边框最高频背景色簇为背景，取最大前景连通域。

    与 `subject_mask` 只认真实 alpha 不同，本函数用于带真实房间背景的原图：
    边框 k-means 只把样本数最多的簇当作背景色，避免把与服装颜色相近的木制
    人台/道具一并当成背景；LAB 距离超过阈值的前景做开运算、最大连通域与填洞，
    面积越界或主体触边（说明分割不可靠）时返回 None，由调用方跳过对应校验。
    返回与输入图片同尺寸的布尔掩膜。
    """
    rgb = img.convert("RGB")
    size = rgb.size
    if max(size) > edge:
        rgb.thumbnail((edge, edge), Image.Resampling.LANCZOS)
    arr = np.asarray(rgb)
    height, width = arr.shape[:2]
    if min(height, width) < 20:
        return None
    lab = cv2.cvtColor(arr, cv2.COLOR_RGB2LAB).astype(np.float32)
    border = max(2, int(min(height, width) * _PHOTO_MASK_BORDER_RATIO))
    samples = np.concatenate([
        lab[:border].reshape(-1, 3),
        lab[-border:].reshape(-1, 3),
        lab[:, :border].reshape(-1, 3),
        lab[:, -border:].reshape(-1, 3),
    ])
    if len(samples) < 10:
        return None
    k = min(_PHOTO_MASK_KMEANS_K, len(samples))
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 30, 1.0)
    cv2.setRNGSeed(0)
    _, labels, centers = cv2.kmeans(samples, k, None, criteria, 3,
                                    cv2.KMEANS_PP_CENTERS)
    counts = np.bincount(labels.ravel(), minlength=k)
    background = centers[int(np.argmax(counts))]
    distance = np.linalg.norm(lab - background[None, None, :], axis=2)
    mask = (distance > _PHOTO_MASK_LAB_DELTA).astype(np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    count, components, stats, _ = cv2.connectedComponentsWithStats(
        mask, connectivity=8)
    if count <= 1:
        return None
    index = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    mask = components == index
    inverse = (~mask).astype(np.uint8)
    holes_count, hole_labels = cv2.connectedComponents(inverse, connectivity=4)
    if holes_count > 1:
        border_labels = set(hole_labels[0].tolist()) \
            | set(hole_labels[-1].tolist()) \
            | set(hole_labels[:, 0].tolist()) \
            | set(hole_labels[:, -1].tolist())
        holes = np.ones_like(mask, dtype=bool)
        for label in border_labels:
            holes &= hole_labels != label
        mask |= holes
    ratio = float(mask.mean())
    if ratio < _PHOTO_MASK_MIN_RATIO or ratio > _PHOTO_MASK_MAX_RATIO:
        return None
    ys, xs = np.nonzero(mask)
    if (xs.min() == 0 or ys.min() == 0 or xs.max() == width - 1
            or ys.max() == height - 1):
        return None
    if mask.shape != (size[1], size[0]):
        mask = resize_mask(mask, size)
    return mask


def subject_bbox(img: Image.Image, *,
                 min_component_ratio: float = 0.002
                 ) -> tuple[int, int, int, int] | None:
    """真实透明主体的外接框 (left, top, right, bottom，右/下开区间)。

    按 alpha>0 取连通域并忽略小噪点（如透明角落的零星残点），无真实透明或
    没有足够大的主体时返回 None。
    """
    if not has_real_alpha(img):
        return None
    alpha = np.asarray(img.convert("RGBA"))[:, :, 3]
    mask = (alpha > 0).astype(np.uint8)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    if count <= 1:
        return None
    min_area = max(16, int(mask.size * min_component_ratio))
    keep = np.zeros_like(mask)
    for index in range(1, count):
        if stats[index, cv2.CC_STAT_AREA] >= min_area:
            keep[labels == index] = 1
    if not keep.any():
        return None
    ys, xs = np.nonzero(keep)
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def foreground_bbox(img: Image.Image, *,
                    bg_color: tuple[int, int, int] | None = None,
                    tolerance: int = _FG_BG_TOLERANCE,
                    min_component_ratio: float = 0.002
                    ) -> tuple[int, int, int, int] | None:
    """前景外接框：有真实 alpha 用透明主体；不透明纯色背景图按背景色差值估计。"""
    if has_real_alpha(img):
        return subject_bbox(img)
    rgb = np.asarray(img.convert("RGB"))
    bg = plain_background_color(rgb)
    if bg is None:
        if bg_color is None:
            return None
        bg = tuple(int(v) for v in bg_color[:3])
    diff = np.abs(rgb.astype(np.int16) - np.array(bg, dtype=np.int16)).max(axis=2)
    mask = (diff > tolerance).astype(np.uint8)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    if count <= 1:
        return None
    min_area = max(64, int(mask.size * min_component_ratio))
    keep = np.zeros_like(mask)
    for index in range(1, count):
        if stats[index, cv2.CC_STAT_AREA] >= min_area:
            keep[labels == index] = 1
    if not keep.any() or float(keep.mean()) > 0.97:
        return None
    ys, xs = np.nonzero(keep)
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def sharpen_alpha_edges(img: Image.Image, *, low: float = 0.22,
                        high: float = 0.78) -> Image.Image:
    """收紧透明主体的半透明过渡带，减少主图轮廓虚化与雾状白边。

    对 alpha 做 smoothstep 对比度拉伸：完全透明/不透明保持不变，把较宽的
    柔边压到约 1~2px 抗锯齿过渡，同时保留真实纤维边缘；无 alpha 时原样返回。
    """
    if not has_real_alpha(img):
        return img
    rgba = np.asarray(img.convert("RGBA"), dtype=np.float32)
    alpha = rgba[:, :, 3] / 255.0
    t = np.clip((alpha - low) / max(1e-6, high - low), 0.0, 1.0)
    sharp = t * t * (3.0 - 2.0 * t)
    out = rgba.copy()
    out[:, :, 3] = np.round(sharp * 255.0)
    return Image.fromarray(np.clip(out, 0, 255).astype(np.uint8), "RGBA")


def plain_background_color(
    rgb: np.ndarray,
    *,
    tolerance: int = _PLAIN_BG_TOLERANCE,
    border: int = _PLAIN_BG_BORDER,
    min_ratio: float = _PLAIN_BG_MIN_RATIO,
) -> tuple[int, int, int] | None:
    """四周边缘基本为同一纯色时返回该中位色；否则返回 None。"""
    arr = np.asarray(rgb)
    if arr.ndim != 3 or arr.shape[2] < 3:
        return None
    height, width = arr.shape[:2]
    if height < 2 * border + 1 or width < 2 * border + 1:
        return None
    arr = arr[:, :, :3].astype(np.int16)
    ring = np.concatenate([
        arr[:border].reshape(-1, 3), arr[-border:].reshape(-1, 3),
        arr[:, :border].reshape(-1, 3), arr[:, -border:].reshape(-1, 3),
    ])
    median = np.median(ring, axis=0)
    close = np.abs(ring - median).max(axis=1) <= tolerance
    if float(close.mean()) < min_ratio:
        return None
    return tuple(int(round(v)) for v in median)


def key_plain_background(img: Image.Image) -> Image.Image | None:
    """把不透明的纯黑/纯白等纯色底抠成真实透明 RGBA；不满足条件返回 None。

    只移除与图像边界连通的背景色区域，避免误抠主体内部同色部件；孤立小噪点
    按连通域面积过滤；边缘 1px 做抗锯齿并按背景色反解溢色。
    """
    if not isinstance(img, Image.Image):
        return None
    rgba = img.convert("RGBA")
    if has_real_alpha(rgba):
        return None
    rgb = np.asarray(rgba)[:, :, :3]
    bg = plain_background_color(rgb)
    if bg is None:
        return None
    bg_arr = np.array(bg, dtype=np.int16)
    diff = np.abs(rgb.astype(np.int16) - bg_arr).max(axis=2)

    near_bg = (diff <= _KEY_BG_TOLERANCE).astype(np.uint8)
    _, labels = cv2.connectedComponents(near_bg, connectivity=4)
    border_labels = set(np.unique(np.concatenate([
        labels[0], labels[-1], labels[:, 0], labels[:, -1]])).tolist())
    border_labels.discard(0)
    if not border_labels:
        return None
    bg_mask = np.isin(labels, list(border_labels))
    fg = (~bg_mask).astype(np.uint8)

    count, labels, stats, _ = cv2.connectedComponentsWithStats(fg, connectivity=8)
    if count <= 1:
        return None
    min_area = max(64, int(fg.size * _KEY_MIN_COMPONENT_RATIO))
    keep = np.zeros_like(fg)
    for index in range(1, count):
        if stats[index, cv2.CC_STAT_AREA] >= min_area:
            keep[labels == index] = 1
    fg_ratio = float(keep.mean())
    if fg_ratio < _KEY_MIN_FG_RATIO or fg_ratio > _KEY_MAX_FG_RATIO:
        return None

    core = cv2.erode(keep, np.ones((3, 3), np.uint8))
    alpha = cv2.GaussianBlur(keep.astype(np.float32), (3, 3), 0.8)
    alpha = np.where(core > 0, 1.0, alpha)
    alpha = np.where(alpha < 0.02, 0.0, alpha)
    alpha = np.clip(alpha, 0.0, 1.0)

    a3 = alpha[:, :, None]
    source = rgb.astype(np.float32)
    recovered = (source - (1.0 - a3) * bg_arr.astype(np.float32)) / np.maximum(a3, 0.2)
    out_rgb = np.where(
        (a3 > 0.0) & (a3 < 0.999), np.clip(recovered, 0.0, 255.0), source)
    out_rgb = np.where(a3 <= 0.0, 0.0, out_rgb)
    out = np.dstack([
        np.clip(out_rgb, 0.0, 255.0).round().astype(np.uint8),
        (alpha * 255.0).round().astype(np.uint8),
    ])
    return Image.fromarray(out)
