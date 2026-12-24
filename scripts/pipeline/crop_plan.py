"""裁切规划：解析识图模型返回的归一化裁切框、校正为精确目标比例，并按框裁切。"""

import json
import math
from dataclasses import dataclass
from typing import Callable, Sequence

import cv2
import numpy as np
from PIL import Image

from pipeline import imaging, upscale

CROP_1X1 = "crop_1x1"
CROP_3X4 = "crop_3x4"
RATIO_1X1 = 1.0
RATIO_3X4 = 0.75
MIN_AREA = 0.10
EDGE_TOLERANCE = 0.01

# 主图主体无法在原图内完整裁入目标画幅时扩大背景：主体占画布的比例上限（四周留白）
MAIN_BACKGROUND_MARGIN = 0.04
# 扩背景时裁剪主体外接框额外保留的边缘过渡比例（保留主体边缘半透明/抗锯齿）
MAIN_EDGE_PAD_RATIO = 0.02


class CropPlanError(ValueError):
    """裁切规划输出无法解析或不符合约束。"""


@dataclass(frozen=True)
class CropBox:
    x: float
    y: float
    w: float
    h: float

    def pixel_box(self, width: int, height: int) -> tuple[int, int, int, int]:
        left = round(self.x * width)
        top = round(self.y * height)
        right = max(left + 1, round((self.x + self.w) * width))
        bottom = max(top + 1, round((self.y + self.h) * height))
        left = max(0, min(width - 1, left))
        top = max(0, min(height - 1, top))
        right = max(left + 1, min(width, right))
        bottom = max(top + 1, min(height, bottom))
        return left, top, right, bottom


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _validate_box(raw) -> tuple[float, float, float, float]:
    if (not isinstance(raw, (list, tuple)) or len(raw) != 4
            or any(isinstance(v, bool) or not isinstance(v, (int, float))
                   or not math.isfinite(float(v)) for v in raw)):
        raise CropPlanError("裁切框必须是 4 个数值")
    x, y, w, h = (float(v) for v in raw)
    if w <= 0 or h <= 0:
        raise CropPlanError("裁切框宽高必须大于 0")
    if (x < -EDGE_TOLERANCE or y < -EDGE_TOLERANCE
            or x + w > 1 + EDGE_TOLERANCE or y + h > 1 + EDGE_TOLERANCE):
        raise CropPlanError("裁切框超出图像范围")
    x = _clamp(x, 0.0, 1.0)
    y = _clamp(y, 0.0, 1.0)
    right = _clamp(x + w, 0.0, 1.0)
    bottom = _clamp(y + h, 0.0, 1.0)
    w = right - x
    h = bottom - y
    if w * h < MIN_AREA - 1e-9:
        raise CropPlanError("裁切框面积过小")
    return x, y, w, h


def normalize_box(box: Sequence[float], ratio: float, *,
                  aspect: float = 1.0) -> CropBox:
    """以模型框中心为基准，只外扩短边使像素比例精确等于 ratio。

    aspect = 原图宽 / 高；归一化 w/h 需乘 aspect 才是像素宽高比。
    外扩溢出时等比缩到能放进图内，再平移夹回 [0,1]。
    """
    x, y, w, h = (float(v) for v in box)
    aspect = float(aspect) if aspect and aspect > 0 else 1.0
    cx, cy = x + w / 2, y + h / 2
    if (w / h) * aspect >= ratio:
        w1 = w
        h1 = w * aspect / ratio
    else:
        h1 = h
        w1 = ratio * h / aspect
    if w1 > 1 or h1 > 1:
        k = min(1 / w1, 1 / h1)
        w2, h2 = w1 * k, h1 * k
    else:
        w2, h2 = w1, h1
    x2 = _clamp(cx - w2 / 2, 0.0, 1.0 - w2)
    y2 = _clamp(cy - h2 / 2, 0.0, 1.0 - h2)
    return CropBox(x2, y2, w2, h2)


def _iter_json_objects(text: str):
    """扫描文本里的所有 JSON 对象，跳过前后的 CLI 元数据/日志行。"""
    decoder = json.JSONDecoder()
    index = 0
    while True:
        start = text.find("{", index)
        if start < 0:
            return
        try:
            obj, end = decoder.raw_decode(text[start:])
        except ValueError:
            index = start + 1
            continue
        if isinstance(obj, dict):
            yield obj
        index = start + end


def _extract_json(raw: str) -> dict:
    text = str(raw or "").strip()
    objects = list(_iter_json_objects(text))
    if not objects:
        raise CropPlanError("未找到 JSON 对象")
    for obj in objects:
        if CROP_1X1 in obj or CROP_3X4 in obj:
            return obj
    raise CropPlanError("未找到包含裁切框的 JSON 对象")


def parse_plan(raw: str, *, need_3x4: bool = True,
               aspect: float = 1.0) -> dict[str, CropBox]:
    """解析裁切规划 JSON，返回已校正为精确目标像素比例的框。"""
    obj = _extract_json(raw)
    required = [CROP_1X1] + ([CROP_3X4] if need_3x4 else [])
    # 水洗标只需要 1:1；模型多返回的 crop_3x4 忽略，其余未知字段仍报错
    allowed = set(required) | {CROP_3X4}
    if set(obj) - allowed:
        raise CropPlanError(f"存在未知字段：{sorted(set(obj) - allowed)}")
    boxes: dict[str, CropBox] = {}
    for key, ratio in ((CROP_1X1, RATIO_1X1), (CROP_3X4, RATIO_3X4)):
        if key not in required:
            continue
        if key not in obj:
            raise CropPlanError(f"缺少 {key}")
        checked = _validate_box(obj[key])
        boxes[key] = normalize_box(checked, ratio, aspect=aspect)
    return boxes


def crop_raw(img: Image.Image, box: CropBox) -> Image.Image:
    return img.crop(box.pixel_box(*img.size))


def fit_size(img: Image.Image, size: tuple[int, int], *,
             upscale_fn: Callable[[Image.Image, int], Image.Image] | None = None
             ) -> Image.Image:
    """缩放到精确 size；仅当裁切块小于目标尺寸时才对这块调用超分。"""
    if img.width < size[0] or img.height < size[1]:
        fn = upscale_fn or upscale.upscale
        img = fn(img, max(size))
    if img.size != size:
        img = img.resize(size, Image.Resampling.LANCZOS)
    return img


def crop_to(img: Image.Image, box: CropBox, size: tuple[int, int], *,
            upscale_fn: Callable[[Image.Image, int], Image.Image] | None = None
            ) -> Image.Image:
    return fit_size(crop_raw(img, box), size, upscale_fn=upscale_fn)


def box_contains_subject(size: tuple[int, int], box: CropBox,
                         subject: tuple[int, int, int, int]) -> bool:
    """裁切框是否完整包含主体外接框（subject 为右/下开区间像素坐标）。"""
    left, top, right, bottom = box.pixel_box(*size)
    sx0, sy0, sx1, sy1 = subject
    return left <= sx0 and top <= sy0 and right >= sx1 and bottom >= sy1


def expand_box_for_subject(
    size: tuple[int, int],
    box: CropBox,
    subject: tuple[int, int, int, int],
    ratio: float,
) -> CropBox | None:
    """生成能完整包含主体、精确符合 ratio 且不超出原图的裁切框；原图放不下返回 None。

    以主体中心居中，主体四周保留 MAIN_BACKGROUND_MARGIN 留白，尺寸不小于原模型框
    （保留原取景大小），优先保证主体完整。
    """
    width, height = size
    sx0, sy0, sx1, sy1 = subject
    subject_w, subject_h = sx1 - sx0, sy1 - sy0
    if width <= 0 or height <= 0 or ratio <= 0 or subject_w <= 0 or subject_h <= 0:
        return None
    need_w = max(subject_w, subject_h * ratio) * (1.0 + 2.0 * MAIN_BACKGROUND_MARGIN)
    max_w = min(width, height * ratio)
    if need_w > max_w + 1e-6:
        return None
    left, top, right, bottom = box.pixel_box(width, height)
    box_w = min(max(right - left, need_w), max_w)
    box_h = box_w / ratio
    cx = (sx0 + sx1) / 2.0
    cy = (sy0 + sy1) / 2.0
    x = min(max(cx - box_w / 2.0, 0.0), width - box_w)
    y = min(max(cy - box_h / 2.0, 0.0), height - box_h)
    return CropBox(x / width, y / height, box_w / width, box_h / height)


def _resize_rgba(img: Image.Image, size: tuple[int, int]) -> Image.Image:
    """预乘 alpha 缩放 RGBA，避免透明区域 RGB 渗入主体边缘形成暗边。"""
    arr = np.asarray(img.convert("RGBA"), dtype=np.float32)
    alpha = arr[:, :, 3:4] / 255.0
    premul = np.concatenate([arr[:, :, :3] * alpha, arr[:, :, 3:4]], axis=2)
    shrinking = size[0] * size[1] < img.width * img.height
    interpolate = cv2.INTER_AREA if shrinking else cv2.INTER_LANCZOS4
    resized = cv2.resize(premul, size, interpolation=interpolate)
    a = resized[:, :, 3:4] / 255.0
    rgb = resized[:, :, :3] / np.maximum(a, 1e-4)
    out = np.concatenate([np.clip(rgb, 0, 255), resized[:, :, 3:4]], axis=2)
    return Image.fromarray(out.round().clip(0, 255).astype(np.uint8))


def extend_main_canvas(img: Image.Image,
                       subject: tuple[int, int, int, int],
                       canvas: tuple[int, int],
                       margin: float = MAIN_BACKGROUND_MARGIN) -> Image.Image:
    """裁切框无法在原图内完整容纳主体时，把主体等比缩入画布并扩大背景范围。

    原图带真实透明通道时扩透明背景；不透明图用边缘纯色背景填充。
    """
    rgba = img.convert("RGBA")
    width, height = rgba.size
    sx0, sy0, sx1, sy1 = subject
    pad_x = max(2, round((sx1 - sx0) * MAIN_EDGE_PAD_RATIO))
    pad_y = max(2, round((sy1 - sy0) * MAIN_EDGE_PAD_RATIO))
    crop = rgba.crop((max(0, sx0 - pad_x), max(0, sy0 - pad_y),
                      min(width, sx1 + pad_x), min(height, sy1 + pad_y)))
    cw, ch = canvas
    scale = min(cw * (1.0 - 2.0 * margin) / (sx1 - sx0),
                ch * (1.0 - 2.0 * margin) / (sy1 - sy0))
    size = (max(1, round(crop.width * scale)),
            max(1, round(crop.height * scale)))
    resized = _resize_rgba(crop, size)
    if imaging.has_real_alpha(crop):
        base = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    else:
        bg = imaging.plain_background_color(np.asarray(rgba.convert("RGB")))
        base = Image.new("RGBA", (cw, ch), tuple(bg or (255, 255, 255)) + (255,))
    base.alpha_composite(resized, ((cw - size[0]) // 2, (ch - size[1]) // 2))
    return base


def brand_avoid_note(boxes: Sequence[Sequence[float]]) -> str:
    """品牌商标避让说明：只在细节图命中预设商标时附加到裁切规划提示词。"""
    valid = []
    for raw in boxes or ():
        if not isinstance(raw, (list, tuple)) or len(raw) < 4:
            continue
        try:
            x, y, w, h = (float(v) for v in raw[:4])
        except (TypeError, ValueError):
            continue
        if w > 0 and h > 0:
            valid.append(f"[{x:.3f},{y:.3f},{w:.3f},{h:.3f}]")
    if not valid:
        return ""
    return (
        "\n\n## 商标避让（最高优先级）\n\n"
        f"- 本图原图带有预设品牌商标，位置（归一化 [x, y, w, h]）为：{'、'.join(valid)}。\n"
        "- 规划 crop_1x1 与 crop_3x4 时必须移动裁切框或收紧取景（放大主体）完全避开上述商标区域，"
        "两个裁切成品里都不得出现该商标。\n"
        "- 只调整裁切取景，不得要求擦除、涂抹、扣掉、替换或改写商标本身。"
    )


def build_prompt(template: str, kind: str, image_rel: str,
                 brand_boxes: Sequence[Sequence[float]] = ()) -> str:
    text = (template.replace("{{kind}}", kind)
            .replace("{{image}}", image_rel))
    return text.replace("{{brand_avoid}}", brand_avoid_note(brand_boxes))
