"""裁切规划：解析识图模型返回的归一化裁切框、校正为精确目标比例，并按框裁切。"""

import json
import math
from dataclasses import dataclass
from typing import Callable, Sequence

from PIL import Image

from pipeline import upscale

CROP_1X1 = "crop_1x1"
CROP_3X4 = "crop_3x4"
RATIO_1X1 = 1.0
RATIO_3X4 = 0.75
MIN_AREA = 0.10
EDGE_TOLERANCE = 0.01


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


def build_prompt(template: str, kind: str, image_rel: str) -> str:
    return (template.replace("{{kind}}", kind)
            .replace("{{image}}", image_rel))
