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
# 品牌商标避让时允许收紧到相邻纽扣之间的拉链段，放宽最小裁切面积
BRAND_AVOID_MIN_AREA = 0.04
EDGE_TOLERANCE = 0.01

# 主图主体无法在原图内完整裁入目标画幅时扩大背景：非贴边侧留白比例
MAIN_BACKGROUND_MARGIN = 0.04
# 扩背景时裁剪主体外接框额外保留的边缘过渡比例（保留主体边缘半透明/抗锯齿）
MAIN_EDGE_PAD_RATIO = 0.02
# 主体外接框距原图边缘不超过该比例时视为贴边，贴边侧不额外补空白画布
MAIN_EDGE_TOUCH_TOLERANCE = 0.005
# 成品画幅中背景/透明空白面积占比上限（贴边扩画布时强制满足）
MAX_BLANK_RATIO = 1.0 / 3.0
# 关键部件（领口/帽檐/袖口）保护带：取前景顶部该比例高度内的横向范围
MAIN_KEY_BAND_RATIO = 0.25
DETAIL_KEY_BAND_RATIO = 0.45
# 细节图底部关键部件（袖口/下摆收口）保护带：取前景底部该比例高度内的横向范围
DETAIL_CUFF_BAND_RATIO = 0.25
# 关键部件保护扩画幅时非贴边侧留白比例
KEY_REQUIRED_MARGIN = 0.03
# 裁切规划 CLI 可能夹带的元数据字段，解析裁切框时忽略
_META_KEYS = frozenset({
    "type", "session_id", "status", "model", "usage", "stop_reason",
    "duration_ms", "error", "message",
})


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


def _validate_box(raw, min_area: float = MIN_AREA) -> tuple[float, float, float, float]:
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
    if w * h < min_area - 1e-9:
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
               align_3x4: bool = True,
               min_area: float = MIN_AREA) -> dict[str, CropBox]:
    """解析裁切规划 JSON，返回已校正比例的框；默认把 3:4 中心对齐到 1:1。"""
    obj = _extract_json(raw)
    required = [CROP_1X1] + ([CROP_3X4] if need_3x4 else [])
    # 水洗标只需要 1:1；模型多返回的 crop_3x4 忽略，其余未知字段仍报错
    allowed = set(required) | {CROP_3X4} | _META_KEYS
    if set(obj) - allowed:
        raise CropPlanError(f"存在未知字段：{sorted(set(obj) - allowed)}")
    boxes: dict[str, CropBox] = {}
    for key, ratio in ((CROP_1X1, RATIO_1X1), (CROP_3X4, RATIO_3X4)):
        if key not in required:
            continue
        if key not in obj:
            raise CropPlanError(f"缺少 {key}")
        checked = _validate_box(obj[key], min_area=min_area)
        boxes[key] = normalize_box(checked, ratio, aspect=aspect)
    if align_3x4 and CROP_3X4 in boxes:
        boxes[CROP_1X1], boxes[CROP_3X4] = align_centers(
            boxes[CROP_1X1], boxes[CROP_3X4])
    return boxes


def parse_crop_check(raw: str, *, aspect: float = 1.0,
                     min_area: float = MIN_AREA
                     ) -> tuple[bool, list[str], dict[str, CropBox]]:
    """解析裁切质检 JSON：返回 (是否合格, 问题列表, 修正框)。

    模型输出 {"ok": bool, "issues": [...], "fix_1x1": [...], "fix_3x4": [...]}；
    缺少 ok 字段或格式无法识别时抛 CropPlanError；单个修正框非法时忽略该框。
    """
    text = str(raw or "").strip()
    obj = None
    for candidate in _iter_json_objects(text):
        if "ok" in candidate:
            obj = candidate
            break
    if obj is None:
        raise CropPlanError("未找到裁切质检 JSON 对象")
    raw_ok = obj.get("ok")
    if isinstance(raw_ok, bool):
        ok = raw_ok
    elif isinstance(raw_ok, str) and raw_ok.strip().lower() in ("true", "false"):
        ok = raw_ok.strip().lower() == "true"
    else:
        raise CropPlanError("裁切质检缺少布尔 ok 字段")
    raw_issues = obj.get("issues") or []
    if isinstance(raw_issues, str):
        issues = [raw_issues.strip()] if raw_issues.strip() else []
    elif isinstance(raw_issues, (list, tuple)):
        issues = [str(item).strip() for item in raw_issues if str(item).strip()]
    else:
        issues = []
    fixes: dict[str, CropBox] = {}
    for key, ratio, aliases in (
            (CROP_1X1, RATIO_1X1, ("fix_1x1", "crop_1x1")),
            (CROP_3X4, RATIO_3X4, ("fix_3x4", "crop_3x4"))):
        for alias in aliases:
            if alias not in obj:
                continue
            try:
                checked = _validate_box(obj[alias], min_area=min_area)
            except CropPlanError:
                continue
            fixes[key] = normalize_box(checked, ratio, aspect=aspect)
            break
    return ok, issues, fixes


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


def fit_box_covering_req(size: tuple[int, int],
                         req: tuple[float, float, float, float],
                         ratio: float,
                         touches: tuple[bool, bool, bool, bool]
                         ) -> CropBox | None:
    """在图像范围内生成能覆盖非贴边前景边界、精确符合 ratio 的最大可用框。

    touches = (贴左, 贴上, 贴右, 贴下)；贴边的一侧允许继续裁掉主体（原本就
    没有可保护的背景留白，也不允许在该侧补空白），因此该侧不设覆盖约束。
    非贴边侧的边界必须完整包含；两边都放不下时返回 None。
    """
    width, height = size
    if width <= 0 or height <= 0 or ratio <= 0:
        return None
    touch_l, touch_t, touch_r, touch_b = touches
    l, t, r, b = (float(v) for v in req)
    req_w, req_h = max(1.0, r - l), max(1.0, b - t)
    max_w = min(float(width), height * ratio)
    max_h = max_w / ratio
    w = min(max(req_w, req_h * ratio), max_w)
    h = w / ratio
    if w <= 1e-6 or h <= 1e-6:
        return None

    cx, cy = (l + r) / 2.0, (t + b) / 2.0
    x = cx - w / 2.0
    if not touch_l and not touch_r:
        if w + 1e-6 < req_w:
            return None
        x = _clamp(x, r - w, l)
    elif not touch_l:
        x = min(x, l)
    elif not touch_r:
        x = max(x, r - w)
    x = _clamp(x, 0.0, width - w)
    if not touch_l and x > l + 0.5:
        return None
    if not touch_r and x + w < r - 0.5:
        return None

    y = cy - h / 2.0
    if not touch_t and not touch_b:
        if h + 1e-6 < req_h:
            return None
        y = _clamp(y, b - h, t)
    elif not touch_t:
        y = min(y, t)
    elif not touch_b:
        y = max(y, b - h)
    y = _clamp(y, 0.0, height - h)
    if not touch_t and y > t + 0.5:
        return None
    if not touch_b and y + h < b - 0.5:
        return None
    return CropBox(x / width, y / height, w / width, h / height)


def grow_box_to_fit(box: CropBox, size: tuple[int, int], ratio: float,
                    min_width: int, min_height: int) -> CropBox:
    """围绕模型框中心外扩到至少 min_width×min_height 像素，避免裁切块被放大。

    保持精确 ratio 且不超出原图；原图可用尺寸不足时取图像内最大比例框。
    """
    width, height = size
    max_w = min(float(width), height * ratio)
    w = max(box.w * width, float(min_width), float(min_height) * ratio)
    w = min(max(1.0, w), max_w)
    h = w / ratio
    cx = (box.x + box.w / 2.0) * width
    cy = (box.y + box.h / 2.0) * height
    x = _clamp(cx - w / 2.0, 0.0, width - w)
    y = _clamp(cy - h / 2.0, 0.0, height - h)
    return CropBox(x / width, y / height, w / width, h / height)


def maximize_box(box: CropBox, size: tuple[int, int], ratio: float) -> CropBox:
    """围绕模型框中心外扩到原图内比例精确的最大裁切框，尽量多保留原图内容。"""
    width, height = size
    max_w = min(float(width), height * ratio)
    if max_w <= 0:
        return box
    h = max_w / ratio
    cx = (box.x + box.w / 2.0) * width
    cy = (box.y + box.h / 2.0) * height
    x = _clamp(cx - max_w / 2.0, 0.0, width - max_w)
    y = _clamp(cy - h / 2.0, 0.0, height - h)
    return CropBox(x / width, y / height, max_w / width, h / height)


def _foreground_mask(img: Image.Image,
                     bg_color: tuple[int, int, int] | None = None,
                     tolerance: int = imaging._FG_BG_TOLERANCE
                     ) -> np.ndarray | None:
    """前景布尔掩码：有真实 alpha 用透明主体，不透明图按背景色差并保留大连通域。"""
    if imaging.has_real_alpha(img):
        alpha = np.asarray(img.convert("RGBA"))[:, :, 3]
        mask = alpha > 10
        if not mask.any() or float(mask.mean()) > 0.97:
            return None
        return mask
    rgb = np.asarray(img.convert("RGB"))
    bg = imaging.plain_background_color(rgb)
    if bg is None:
        if bg_color is None:
            return None
        bg = tuple(int(v) for v in bg_color[:3])
    diff = np.abs(rgb.astype(np.int16) - np.array(bg, dtype=np.int16)).max(axis=2)
    raw = (diff > tolerance).astype(np.uint8)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(raw, connectivity=8)
    if count <= 1:
        return None
    min_area = max(64, int(raw.size * 0.002))
    keep = np.zeros_like(raw, dtype=bool)
    for index in range(1, count):
        if stats[index, cv2.CC_STAT_AREA] >= min_area:
            keep |= labels == index
    if not keep.any() or float(keep.mean()) > 0.97:
        return None
    return keep


def inward_cut_hits_interior(mask: np.ndarray, size: tuple[int, int],
                             planned: tuple[int, int, int, int],
                             candidate: tuple[int, int, int, int],
                             tol_x: float, tol_y: float) -> bool:
    """候选框相对计划框向内收缩的边，是否切到未贴原图边缘的前景。

    贴边一侧允许裁掉本来就在画面边缘的前景，但不能因此把画面内部完整的
    前景（如画面内完整的袖口/领口）切掉一部分；逐行/逐列检查被丢弃的条带。
    """
    width, height = size
    pl, pt, pr, pb = (int(round(v)) for v in planned)
    cl, ct, cr, cb = (int(round(v)) for v in candidate)
    y0, y1 = max(0, ct), min(height, cb)
    x0, x1 = max(0, cl), min(width, cr)
    if y1 <= y0 or x1 <= x0 or mask is None:
        return False
    if cl > pl + 0.5:
        a, b = max(0, pl), min(width, cl)
        rows = mask[y0:y1]
        strip = rows[:, a:b].any(axis=1)
        if strip.any():
            first = rows.argmax(axis=1)
            if np.any(strip & rows.any(axis=1) & (first > tol_x)):
                return True
    if cr < pr - 0.5:
        a, b = max(0, cr), min(width, pr)
        rows = mask[y0:y1]
        strip = rows[:, a:b].any(axis=1)
        if strip.any():
            last = width - 1 - rows[:, ::-1].argmax(axis=1)
            if np.any(strip & rows.any(axis=1) & (last < width - 1 - tol_x)):
                return True
    if ct > pt + 0.5:
        a, b = max(0, pt), min(height, ct)
        cols = mask[a:b, x0:x1]
        strip = cols.any(axis=0)
        if strip.any():
            first = cols.argmax(axis=0) + a
            if np.any(strip & cols.any(axis=0) & (first > tol_y)):
                return True
    if cb < pb - 0.5:
        a, b = max(0, cb), min(height, pb)
        cols = mask[a:b, x0:x1]
        strip = cols.any(axis=0)
        if strip.any():
            last = a + (b - a - 1 - cols[::-1].argmax(axis=0))
            if np.any(strip & cols.any(axis=0) & (last < height - 1 - tol_y)):
                return True
    return False


def cuff_band_box(img: Image.Image,
                  foreground: tuple[int, int, int, int],
                  bg_color: tuple[int, int, int] | None = None,
                  band_ratio: float = DETAIL_CUFF_BAND_RATIO,
                  ) -> tuple[int, int, int, int] | None:
    """前景底部关键部件带（袖口/下摆收口）的横向范围；贴左右边或通栏时返回 None。

    返回 (x0, band_top, x1, fg_bottom) 作为必须完整显示的像素区域；底部带
    左右两侧都未贴原图边缘且窄于主体（排除矩形/箱包类通栏下摆）时才有效。
    """
    width, height = img.size
    sx0, sy0, sx1, sy1 = (int(v) for v in foreground)
    if width <= 0 or height <= 0 or sx1 <= sx0 or sy1 <= sy0:
        return None
    mask = _foreground_mask(img, bg_color)
    if mask is None:
        return None
    band_top = max(sy0, min(sy1, sy0 + round((sy1 - sy0) * (1.0 - float(band_ratio)))))
    cols = np.flatnonzero(mask[band_top:sy1, :].any(axis=0))
    if len(cols) == 0:
        return None
    tol = max(2.0, width * MAIN_EDGE_TOUCH_TOLERANCE)
    left, right = int(cols[0]), int(cols[-1]) + 1
    if left <= tol or right >= width - tol:
        return None
    if (right - left) >= 0.85 * (sx1 - sx0):
        return None
    return left, band_top, right, sy1


def snap_box_to_key(size: tuple[int, int], box: CropBox,
                    key: tuple[int, int, int, int],
                    margin: float = 0.0) -> CropBox:
    """裁切框切到关键部件时保持尺寸平移，使关键部件完整进入画面。

    框已完整包含关键部件或与它完全不相交时原样返回；框比关键部件还小、
    平移后原图内仍放不下完整关键部件时，改为把框平移到完全避开关键部件。
    """
    width, height = size
    l, t, r, b = box.pixel_box(width, height)
    bw, bh = r - l, b - t
    kx0, ky0, kx1, ky1 = (float(v) for v in key)
    m = max(0.0, float(margin))
    if l <= kx0 + 0.5 and r >= kx1 - 0.5 and t <= ky0 + 0.5 and b >= ky1 - 0.5:
        return box
    if r <= kx0 + 0.5 or l >= kx1 - 0.5 or b <= ky0 + 0.5 or t >= ky1 - 0.5:
        return box
    lo_x, hi_x = kx1 + m - bw, kx0 - m
    lo_y, hi_y = ky1 + m - bh, ky0 - m
    if lo_x <= hi_x + 0.5 and lo_y <= hi_y + 0.5:
        nx = _clamp(l, max(0.0, lo_x), min(float(width - bw), hi_x))
        ny = _clamp(t, max(0.0, lo_y), min(float(height - bh), hi_y))
        if (nx <= kx0 + 0.5 and nx + bw >= kx1 - 0.5
                and ny <= ky0 + 0.5 and ny + bh >= ky1 - 0.5):
            return CropBox(nx / width, ny / height, bw / width, bh / height)
    # 无法完整包含：平移到完全避开关键部件（优先向右/下让出）
    if kx1 + m + bw <= width:
        nx = kx1 + m
        return CropBox(nx / width, t / height, bw / width, bh / height)
    if kx0 - m - bw >= 0:
        nx = kx0 - m - bw
        return CropBox(nx / width, t / height, bw / width, bh / height)
    return box


def fit_box_to_ratio_keeping_key(size: tuple[int, int], box: CropBox,
                                 key: tuple[int, int, int, int],
                                 ratio: float) -> CropBox:
    """把已完整包含 key 的框外扩到精确 ratio（原图内最大），保持 key 完整。

    细节图 3:4 画布内容区比例略宽于 3:4，直接按 3:4 框缩放会轻微拉伸并丢掉
    两侧内容；按目标比例外扩时若 key 贴住框的某条边，保持该边位置向另一侧
    扩展，避免把 key 旁边的标志/纹理挤出画面。框未完整包含 key 时原样返回。
    """
    width, height = size
    if width <= 0 or height <= 0 or ratio <= 0:
        return box
    l, t, r, b = box.pixel_box(width, height)
    bw, bh = r - l, b - t
    kx0, ky0, kx1, ky1 = (float(v) for v in key)
    if not (l <= kx0 + 0.5 and r >= kx1 - 0.5
            and t <= ky0 + 0.5 and b >= ky1 - 0.5):
        return box
    max_w = min(float(width), height * ratio)
    w = min(max_w, max(bw, bh * ratio))
    if w <= bw + 0.5:
        return box
    h = w / ratio
    lo_x, hi_x = max(0.0, kx1 - w), min(width - w, kx0)
    if lo_x > hi_x + 0.5:
        return box
    if l <= kx0 + 0.5:
        x = _clamp(l, lo_x, hi_x)
    elif r >= kx1 - 0.5:
        x = _clamp(r - w, lo_x, hi_x)
    else:
        x = _clamp((l + r - w) / 2.0, lo_x, hi_x)
    lo_y, hi_y = max(0.0, ky1 - h), min(height - h, ky0)
    if lo_y > hi_y + 0.5:
        return box
    if t <= ky0 + 0.5:
        y = _clamp(t, lo_y, hi_y)
    elif b >= ky1 - 0.5:
        y = _clamp(b - h, lo_y, hi_y)
    else:
        y = _clamp((t + b - h) / 2.0, lo_y, hi_y)
    return CropBox(x / width, y / height, w / width, h / height)


def key_band_box(img: Image.Image,
                 foreground: tuple[int, int, int, int],
                 bg_color: tuple[int, int, int] | None = None,
                 band_ratio: float = DETAIL_KEY_BAND_RATIO,
                 ) -> tuple[int, int, int, int] | None:
    """前景顶部关键部件带（帽檐/领口）的横向范围；贴左右边时返回 None。

    返回 (x0, fg_top, x1, fg_bottom) 作为必须完整显示的像素区域；只有顶部
    带左右两侧都未贴原图边缘（可向上扩画幅保护）时才有效。
    """
    width, height = img.size
    sx0, sy0, sx1, sy1 = (int(v) for v in foreground)
    if width <= 0 or height <= 0 or sx1 <= sx0 or sy1 <= sy0:
        return None
    mask = _foreground_mask(img, bg_color)
    if mask is None:
        return None
    band_bottom = min(sy1, sy0 + max(1, round((sy1 - sy0) * float(band_ratio))))
    cols = np.flatnonzero(mask[sy0:band_bottom, :].any(axis=0))
    if len(cols) == 0:
        return None
    tol = max(2.0, width * MAIN_EDGE_TOUCH_TOLERANCE)
    left, right = int(cols[0]), int(cols[-1]) + 1
    if left <= tol or right >= width - tol:
        return None
    # 顶部带几乎与整个主体同宽时属于矩形/箱包类主体而非领口/帽檐，交给原有完整主体路径
    if (right - left) >= 0.85 * (sx1 - sx0):
        return None
    return left, sy0, right, sy1


def _edge_touches(size: tuple[int, int],
                  subject: tuple[int, int, int, int]) -> tuple[bool, bool, bool, bool]:
    width, height = size
    sx0, sy0, sx1, sy1 = subject
    tol_x = max(2.0, width * MAIN_EDGE_TOUCH_TOLERANCE)
    tol_y = max(2.0, height * MAIN_EDGE_TOUCH_TOLERANCE)
    return sx0 <= tol_x, sy0 <= tol_y, sx1 >= width - tol_x, sy1 >= height - tol_y


def _gradient_background(rgb: np.ndarray,
                         fallback: tuple[int, int, int],
                         out_size: tuple[int, int] | None = None) -> np.ndarray:
    """从原图边缘背景像素拟合线性明暗渐变，保持扩画布后的桌面色调与光影过渡。

    只采样与 fallback（细节图背景色）接近的边缘像素；有效样本不足时退回纯色。
    """
    height, width = rgb.shape[:2]
    out_w, out_h = out_size or (width, height)
    band = max(2, min(width, height) // 80)
    border = np.zeros((height, width), dtype=bool)
    border[:band, :] = True
    border[-band:, :] = True
    border[:, :band] = True
    border[:, -band:] = True
    fb = np.array(fallback, dtype=np.float32)
    diff = np.abs(rgb.astype(np.float32) - fb).max(axis=2)
    valid = border & (diff <= 45)
    if int(valid.sum()) < max(64, int(border.sum() * 0.05)):
        return np.broadcast_to(fb, (out_h, out_w, 3)).astype(np.float32).copy()
    ys, xs = np.nonzero(valid)
    step = max(1, len(xs) // 4000)
    xs, ys = xs[::step], ys[::step]
    xn = xs.astype(np.float32) / max(1, width - 1)
    yn = ys.astype(np.float32) / max(1, height - 1)
    design = np.stack([xn, yn, np.ones_like(xn)], axis=1)
    vals = rgb[ys, xs].astype(np.float32)
    try:
        coeff, *_ = np.linalg.lstsq(design, vals, rcond=None)
    except np.linalg.LinAlgError:
        return np.broadcast_to(fb, (out_h, out_w, 3)).astype(np.float32).copy()
    gx, gy = np.meshgrid(
        np.linspace(0.0, 1.0, out_w, dtype=np.float32),
        np.linspace(0.0, 1.0, out_h, dtype=np.float32))
    surface = (gx[..., None] * coeff[0] + gy[..., None] * coeff[1] + coeff[2])
    # 渐变不得离参考背景色太远，避免主体颜色污染扩展区域
    surface = np.clip(surface, fb - 45, fb + 45)
    return surface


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
                       background: tuple[int, int, int] | None = None,
                       max_blank: float = MAX_BLANK_RATIO
                       ) -> Image.Image:
    """裁切框无法在原图内完整容纳主体时，把主体等比缩入画布并扩大背景范围。

    主体原本贴住原图边缘的一侧保持贴边，不额外补空白画布；只在未贴边的一侧
    补透明/纯色背景。存在贴边时空白面积占比不超过 max_blank（默认 1/3），
    不足则等比放大并裁掉贴边侧（原本就贴边的部分不再额外补空白）。不透明图
    指定背景色时从原图边缘拟合平滑明暗渐变，保持桌面色调统一与光影过渡自然。
    """
    rgba = img.convert("RGBA")
    width, height = rgba.size
    sx0, sy0, sx1, sy1 = subject
    subject_w, subject_h = max(1, sx1 - sx0), max(1, sy1 - sy0)
    touch_l, touch_t, touch_r, touch_b = _edge_touches((width, height), subject)
    cw, ch = canvas
    margin = max(0.0, float(margin))

    exact_x = cw / subject_w if touch_l and touch_r else None
    exact_y = ch / subject_h if touch_t and touch_b else None
    if exact_x is not None and exact_y is not None:
        scale = max(exact_x, exact_y)
    elif exact_x is not None:
        scale = exact_x
    elif exact_y is not None:
        scale = exact_y
    else:
        max_w = cw * (1.0 - (0.0 if touch_l else margin)
                      - (0.0 if touch_r else margin))
        max_h = ch * (1.0 - (0.0 if touch_t else margin)
                      - (0.0 if touch_b else margin))
        scale = min(max_w / subject_w, max_h / subject_h)

    # 贴边场景下强制限制空白面积占比：放大主体并裁掉贴边侧，不在贴边侧补空白
    if any((touch_l, touch_t, touch_r, touch_b)) and max_blank < 1.0:
        keep = max(0.05, 1.0 - max(0.0, float(max_blank)))

        def covered(s: float) -> float:
            return (min(cw, subject_w * s) / cw) * (min(ch, subject_h * s) / ch)

        if covered(scale) < keep - 1e-9:
            lo = scale
            hi = max(cw / subject_w, ch / subject_h)
            for _ in range(40):
                mid = (lo + hi) / 2.0
                if covered(mid) >= keep:
                    hi = mid
                else:
                    lo = mid
            scale = hi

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
    if background is not None and not imaging.has_real_alpha(rgba):
        surface = _gradient_background(
            np.asarray(rgba.convert("RGB")), background, (cw, ch))
        base = Image.fromarray(np.clip(surface, 0, 255).round().astype(np.uint8),
                               "RGB").convert("RGBA")
    elif background is not None:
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


def extend_for_required(img: Image.Image,
                        required: tuple[int, int, int, int],
                        canvas: tuple[int, int],
                        margin: float = KEY_REQUIRED_MARGIN,
                        background: tuple[int, int, int] | None = None
                        ) -> Image.Image:
    """关键部件（帽檐/领口）必须完整时，把源图窗口等比放入画布并向上方空白扩画幅。

    源图窗口取 cw/scale × ch/scale 并保证覆盖 required，整块贴入以保留周边内容
    与光影连续性；required 贴底的保持贴底、不贴边的居中并留 margin。不透明图
    按原图边缘拟合渐变背景，透明图补透明底。
    """
    rgba = img.convert("RGBA")
    width, height = rgba.size
    rx0, ry0, rx1, ry1 = (float(v) for v in required)
    req_w, req_h = max(1.0, rx1 - rx0), max(1.0, ry1 - ry0)
    touch_l, touch_t, touch_r, touch_b = _edge_touches(
        (width, height),
        (round(rx0), round(ry0), round(rx1), round(ry1)))
    cw, ch = canvas
    margin = max(0.0, float(margin))
    avail_w = cw * (1.0 - (0.0 if touch_l else margin)
                    - (0.0 if touch_r else margin))
    avail_h = ch * (1.0 - (0.0 if touch_t else margin)
                    - (0.0 if touch_b else margin))
    scale = min(avail_w / req_w, avail_h / req_h)
    if scale <= 1e-6:
        return _resize_rgba(rgba, (cw, ch))
    sw, sh = req_w * scale, req_h * scale
    if touch_l:
        dx = 0.0
    elif touch_r:
        dx = cw - sw
    else:
        dx = (cw - sw) / 2.0
    if touch_t:
        dy = 0.0
    elif touch_b:
        dy = ch - sh
    else:
        dy = (ch - sh) / 2.0
    win_w = min(float(width), cw / scale)
    win_h = min(float(height), ch / scale)
    cx, cy = (rx0 + rx1) / 2.0, (ry0 + ry1) / 2.0
    sx0 = _clamp(cx - win_w / 2.0, 0.0, width - win_w)
    sy0 = _clamp(cy - win_h / 2.0, 0.0, height - win_h)
    if win_w >= req_w:
        sx0 = _clamp(sx0, rx1 - win_w, rx0)
    if win_h >= req_h:
        sy0 = _clamp(sy0, ry1 - win_h, ry0)
    sx0 = _clamp(sx0, 0.0, width - win_w)
    sy0 = _clamp(sy0, 0.0, height - win_h)
    crop = rgba.crop((round(sx0), round(sy0),
                      round(sx0 + win_w), round(sy0 + win_h)))
    resized = _resize_rgba(crop, (max(1, round(crop.width * scale)),
                                  max(1, round(crop.height * scale))))
    if background is not None and not imaging.has_real_alpha(rgba):
        surface = _gradient_background(
            np.asarray(rgba.convert("RGB")), background, (cw, ch))
        base = Image.fromarray(np.clip(surface, 0, 255).round().astype(np.uint8),
                               "RGB").convert("RGBA")
    elif background is not None:
        base = Image.new("RGBA", (cw, ch),
                         tuple(int(v) for v in background[:3]) + (255,))
    elif imaging.has_real_alpha(rgba):
        base = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    else:
        bg = imaging.plain_background_color(np.asarray(rgba.convert("RGB")))
        base = Image.new("RGBA", (cw, ch), tuple(bg or (255, 255, 255)) + (255,))
    dst_x = round(dx - (rx0 - sx0) * scale)
    dst_y = round(dy - (ry0 - sy0) * scale)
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
        "- 当带商标的纽扣沿前中/斜向拉链两侧密集排布、中等大小裁切框无法同时避开全部纽扣时，"
        "必须继续围绕拉链收紧取景，只框住两颗相邻纽扣之间的拉链段与少量两侧面料，让拉链斜向贯穿画面中心；"
        "1:1 与 3:4 同步收紧到同一拉链中心。不得放弃拉链改去框选口袋、侧身、袖身或纯面料平面。\n"
        "- 只调整裁切取景，不得要求擦除、涂抹、扣掉、替换或改写商标本身。"
    )


def build_prompt(template: str, kind: str, image_rel: str,
                 brand_boxes: Sequence[Sequence[float]] = ()) -> str:
    text = (template.replace("{{kind}}", kind)
            .replace("{{image}}", image_rel))
    return text.replace("{{brand_avoid}}", brand_avoid_note(brand_boxes))
