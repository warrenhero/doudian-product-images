"""裁切规划：解析识图模型返回的归一化裁切框、校正为精确目标比例，并按框裁切。"""

import json
import math
from dataclasses import dataclass
from typing import Callable, Sequence

import cv2
import numpy as np
from PIL import Image, ImageDraw

from pipeline import imaging, upscale

CROP_1X1 = "crop_1x1"
CROP_3X4 = "crop_3x4"
RATIO_1X1 = 1.0
RATIO_3X4 = 0.75
MIN_AREA = 0.10
EDGE_TOLERANCE = 0.01

# 主图主体无法在原图内完整裁入目标画幅时扩大背景：非贴边侧留白比例
MAIN_BACKGROUND_MARGIN = 0.04
# 扩背景时裁剪主体外接框额外保留的边缘过渡比例（保留主体边缘半透明/抗锯齿）
MAIN_EDGE_PAD_RATIO = 0.02
# 主体外接框距原图边缘不超过该比例时视为贴边，贴边侧不额外补空白画布
MAIN_EDGE_TOUCH_TOLERANCE = 0.005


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


def align_centers(square: CropBox,
                  tall: CropBox) -> tuple[CropBox, CropBox]:
    """让 1:1 与 3:4 框共用同一视觉中心。

    以 1:1 的中心为目标；若因较大框的边界限制无法居中到该点，则取两者
    都能容纳且最接近目标的共同中心，避免两个画幅各自偏到不同部位。
    """
    max_w = max(square.w, tall.w)
    max_h = max(square.h, tall.h)
    cx = _clamp(square.x + square.w / 2.0, max_w / 2.0, 1.0 - max_w / 2.0)
    cy = _clamp(square.y + square.h / 2.0, max_h / 2.0, 1.0 - max_h / 2.0)
    return (CropBox(cx - square.w / 2.0, cy - square.h / 2.0,
                    square.w, square.h),
            CropBox(cx - tall.w / 2.0, cy - tall.h / 2.0, tall.w, tall.h))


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
               aspect: float = 1.0,
               align_3x4: bool = True) -> dict[str, CropBox]:
    """解析裁切规划 JSON，返回已校正比例的框；默认把 3:4 中心对齐到 1:1。"""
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
    if align_3x4 and CROP_3X4 in boxes:
        boxes[CROP_1X1], boxes[CROP_3X4] = align_centers(
            boxes[CROP_1X1], boxes[CROP_3X4])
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


def _paste_clipped(base: Image.Image, patch: Image.Image,
                   x: int, y: int) -> None:
    """把 patch 贴到 base 的 (x, y)，超出画布的部分裁掉。"""
    src_x0 = max(0, -x)
    src_y0 = max(0, -y)
    dst_x = max(0, x)
    dst_y = max(0, y)
    w = min(patch.width - src_x0, base.width - dst_x)
    h = min(patch.height - src_y0, base.height - dst_y)
    if w <= 0 or h <= 0:
        return
    base.alpha_composite(patch.crop((src_x0, src_y0, src_x0 + w, src_y0 + h)),
                         (dst_x, dst_y))


def extend_main_canvas(img: Image.Image,
                       subject: tuple[int, int, int, int],
                       canvas: tuple[int, int],
                       margin: float = MAIN_BACKGROUND_MARGIN,
                       background: tuple[int, int, int] | None = None
                       ) -> Image.Image:
    """裁切框无法在原图内完整容纳主体时，把主体等比缩入画布并扩大背景范围。

    主体本来贴着原图边缘的一侧保持贴边，不额外补空白画布；只在未贴边的一侧
    补透明/纯色背景。原图带真实透明通道且未指定背景色时扩透明背景；不透明图
    用指定背景色或边缘纯色填充。
    """
    rgba = img.convert("RGBA")
    width, height = rgba.size
    sx0, sy0, sx1, sy1 = subject
    subject_w, subject_h = sx1 - sx0, sy1 - sy0
    tol_x = max(2.0, width * MAIN_EDGE_TOUCH_TOLERANCE)
    tol_y = max(2.0, height * MAIN_EDGE_TOUCH_TOLERANCE)
    touch_l = sx0 <= tol_x
    touch_t = sy0 <= tol_y
    touch_r = sx1 >= width - tol_x
    touch_b = sy1 >= height - tol_y
    cw, ch = canvas
    margin = max(0.0, float(margin))

    # 两对边都贴边时尺寸由画布强制决定；仅有贴边约束时按对应边对齐，
    # 其余未贴边一侧只在需要时补画布。贴边约束与完整容纳冲突时改为铺满裁切
    # （不留空白画布），避免在原本贴边的位置人为增加空白。
    exact_x = cw / subject_w if touch_l and touch_r else None
    exact_y = ch / subject_h if touch_t and touch_b else None
    if exact_x is not None and exact_y is not None:
        scale = max(exact_x, exact_y)
    elif exact_x is not None:
        # 左右贴边：按宽度贴满；若高度放不下则为冲突，改用铺满裁切
        scale = exact_x if exact_x * subject_h <= ch + 1e-6 else ch / subject_h
    elif exact_y is not None:
        # 上下贴边：按高度贴满；若宽度放不下则为冲突，改用铺满裁切
        scale = exact_y if exact_y * subject_w <= cw + 1e-6 else cw / subject_w
    else:
        max_w = cw * (1.0 - (0.0 if touch_l else margin)
                      - (0.0 if touch_r else margin))
        max_h = ch * (1.0 - (0.0 if touch_t else margin)
                      - (0.0 if touch_b else margin))
        scale = min(max_w / subject_w, max_h / subject_h)
    sw, sh = subject_w * scale, subject_h * scale
    if touch_l and touch_r:
        subj_x = (cw - sw) / 2.0
    elif touch_l:
        subj_x = 0.0
    elif touch_r:
        subj_x = cw - sw
    else:
        subj_x = (cw - sw) / 2.0
    if touch_t and touch_b:
        subj_y = (ch - sh) / 2.0
    elif touch_t:
        subj_y = 0.0
    elif touch_b:
        subj_y = ch - sh
    else:
        subj_y = (ch - sh) / 2.0

    pad_x = max(2, round(subject_w * MAIN_EDGE_PAD_RATIO))
    pad_y = max(2, round(subject_h * MAIN_EDGE_PAD_RATIO))
    crop_x0 = sx0 if touch_l else max(0, sx0 - pad_x)
    crop_y0 = sy0 if touch_t else max(0, sy0 - pad_y)
    crop_x1 = sx1 if touch_r else min(width, sx1 + pad_x)
    crop_y1 = sy1 if touch_b else min(height, sy1 + pad_y)
    crop = rgba.crop((crop_x0, crop_y0, crop_x1, crop_y1))
    size = (max(1, round(crop.width * scale)),
            max(1, round(crop.height * scale)))
    resized = _resize_rgba(crop, size)
    if background is not None:
        base = Image.new("RGBA", (cw, ch),
                         tuple(int(v) for v in background[:3]) + (255,))
    elif imaging.has_real_alpha(rgba):
        base = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    else:
        bg = imaging.plain_background_color(np.asarray(rgba.convert("RGB")))
        base = Image.new("RGBA", (cw, ch), tuple(bg or (255, 255, 255)) + (255,))
    dst_x = round(subj_x - (sx0 - crop_x0) * scale)
    dst_y = round(subj_y - (sy0 - crop_y0) * scale)
    _paste_clipped(base, resized, dst_x, dst_y)
    return base


def _valid_brand_boxes(boxes: Sequence[Sequence[float]]):
    valid = []
    for raw in boxes or ():
        if not isinstance(raw, (list, tuple)) or len(raw) < 4:
            continue
        try:
            x, y, w, h = (float(v) for v in raw[:4])
        except (TypeError, ValueError):
            continue
        if w > 0 and h > 0:
            valid.append((x, y, w, h))
    return valid


def mark_brand_boxes(img: Image.Image, boxes: Sequence[Sequence[float]],
                     color: tuple[int, int, int] = (255, 0, 0)) -> Image.Image:
    """在裁切规划预览上用红框标出商标避让区域，便于视觉模型精确定位。"""
    valid = _valid_brand_boxes(boxes)
    if not valid:
        return img
    out = img.convert("RGB").copy()
    draw = ImageDraw.Draw(out)
    width = max(3, round(min(out.size) * 0.004))
    for x, y, w, h in valid:
        x0 = max(0, min(out.width - 1, round(x * out.width)))
        y0 = max(0, min(out.height - 1, round(y * out.height)))
        x1 = max(x0, min(out.width - 1, round((x + w) * out.width)))
        y1 = max(y0, min(out.height - 1, round((y + h) * out.height)))
        draw.rectangle((x0, y0, x1, y1), outline=color, width=width)
    return out


def brand_avoid_note(boxes: Sequence[Sequence[float]]) -> str:
    """品牌商标避让说明：只在细节图命中预设商标时附加到裁切规划提示词。"""
    valid = [f"[{x:.3f},{y:.3f},{w:.3f},{h:.3f}]"
             for x, y, w, h in _valid_brand_boxes(boxes)]
    if not valid:
        return ""
    return (
        "\n\n## 商标避让（最高优先级）\n\n"
        f"- 本图原图带有预设品牌商标，位置（归一化 [x, y, w, h]）为：{'、'.join(valid)}；"
        "规划预览中的红色矩形框已标出这些区域。\n"
        "- 规划 crop_1x1 与 crop_3x4 时必须移动裁切框或收紧取景（放大主体）完全避开上述商标区域，"
        "两个裁切成品里都不得出现该商标。\n"
        "- 避让商标后仍要保证构图美观、有视觉焦点，且以细节焦点和关键部件完整为先：先选定有视觉焦点的部位（尤其是画面中间的拉链与拉头、"
        "门襟五金、领口/毛领、袖口、口袋等）作为裁切中心，再围绕它平移或收紧取景避开红框；"
        "不得为了避开商标把裁切框移到无特征的侧边、角落、纯面料平面或大片空白处，"
        "也不得裁断领口/毛领、袖口等关键部件。\n"
        "- 1:1 与 3:4 仍必须围绕同一视觉焦点与中心：避让时两个框同步平移或同步收紧，"
        "3:4 只是在同一中心上多保留上下画面，不得让其中一个框移到纯面料、空白或边角。\n"
        "- 若一个大框避不开全部商标，可收紧取景只框住焦点细节（例如只框中间拉链与拉头，避开两侧带商标的纽扣），"
        "让拉链等焦点仍处于画面中心；两个裁切成品里都不得出现该商标。\n"
        "- 只调整裁切取景，不得要求擦除、涂抹、扣掉、替换或改写商标本身。"
    )


def build_prompt(template: str, kind: str, image_rel: str,
                 brand_boxes: Sequence[Sequence[float]] = ()) -> str:
    text = (template.replace("{{kind}}", kind)
            .replace("{{image}}", image_rel))
    return text.replace("{{brand_avoid}}", brand_avoid_note(brand_boxes))
