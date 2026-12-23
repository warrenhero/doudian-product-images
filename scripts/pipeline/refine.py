"""精修：脚本步 + 豆包局部步 + 回贴。

只改需要改的像素：豆包在 2000px 工作副本上产出局部修改，脚本按差异掩膜
把改动区回贴到原图，未改动区域像素原样保留，纹理与版型天然保真。
"""

import shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from threading import Event, Lock
from typing import Callable

import cv2
import numpy as np
from PIL import Image, ImageOps

from pipeline import brands, imaging, metrics, seedream, segment, softkey
from pipeline import prompts as prompt_store
from pipeline.config import DoubaoConfig
from pipeline.doubao import DailyLimitReached, RunResult, run_task
from pipeline.rules import load_rule
from pipeline.select import ColorGroup, Selection, render_prompt

ROOT = Path(__file__).resolve().parents[2]

# 1:1 成品画布（主图/领带统一 1200）、细节图落规格与构图占高窗口
MAIN_CANVAS = (1200, 1200)
TIE_CANVAS = (1200, 1200)
DETAIL_SIZE = (1200, 1200)
DETAIL_3X4_SIZE = (900, 1200)
_DETAIL_RATIO_TOLERANCE = 0.01
COMPOSE_HEIGHT = (0.75, 0.80)

# 水洗标成品：1:1 白底画布与四周留白（竖向标签也不能被裁掉）
WASH_CANVAS = 1200
WASH_MARGIN = 60

# 近中性像素判定：通道差与亮度下限
_NEUTRAL_DIFF = 20.0
_NEUTRAL_MIN_BRIGHTNESS = 120.0
_TONE_ANALYSIS_EDGE = 800

# 差异掩膜阈值：逐通道绝对差超过该值才算模型改动
_DIFF_TOLERANCE = 6
# 构图缩放上限：缩放后长边不超过画布长边的该倍数，避免极小主体无限放大
_SCALE_CAP_FACTOR = 4.0
# 背景平衡后的通道上限，避免明亮背景被裁成纯白/过曝
_BACKGROUND_MAX = 235.0

# 细节图四角均值默认目标
CORNER_TARGET = 212.0

# Seedream 成品颜色锚定：在缩略图上取主体稳健分位数，单通道最大偏移防止过调
_ANCHOR_EDGE = 800
_ANCHOR_MAX_SHIFT = 64.0
_ANCHOR_QUANTILES = (5, 50, 95)
# 细节图送入 Seedream 前的方形参考图长边上限（与模型 1–2K 输出匹配，控制内存）
_DETAIL_REF_EDGE = 2000

RunFn = Callable[..., RunResult]

# 版本在文件名里的中文标签；当前只启用 iron（成品图），faith 标签留作兼容旧数据
VARIANT_LABEL = {"faith": "保真版", "iron": "成品图"}


def variant_label(variant: str) -> str:
    return VARIANT_LABEL.get(variant, variant)


def _groups(selection: Selection) -> list[ColorGroup]:
    """多色款按颜色分组；单色款用空名字的单组。"""
    return (selection.colors if selection.multi_color and selection.colors
            else [ColorGroup("", selection.main, [])])


def _wash_names(selection: Selection) -> list[str]:
    """水洗标按原文件名排序，与分类清单里的图片顺序一致。"""
    return sorted(Path(name).name for name, purpose in selection.purposes.items()
                  if purpose == "wash_label")


def _usable_image(path: Path) -> bool:
    """已有成品是否完整可读：崩溃中断可能留下截断文件。"""
    try:
        with Image.open(path) as img:
            img.verify()
        return True
    except Exception:
        return False


def plan_refine_items(selection: Selection, variants: tuple[str, ...],
                      only: list[str] | None = None) -> list[str]:
    """本次精修实际会调用豆包生成的任务标签，顺序与实际生成顺序一致。

    白底/规格/组合是本地处理，faith 版无背景的细节图直接落原图，均不计入。
    """
    selected = None if only is None else {Path(name).name for name in only}

    def wanted(name: str) -> bool:
        return selected is None or Path(name).name in selected

    items: list[str] = []
    for group in _groups(selection):
        for variant in variants:
            if not group.main or not wanted(group.main):
                continue
            items.append(f"主图-{group.name}-{variant_label(variant)}"
                         if group.name else f"主图-{variant_label(variant)}")
    for index, name in enumerate(selection.details, start=1):
        if not wanted(name):
            continue
        has_background = bool(selection.has_background.get(Path(name).name, True))
        for variant in variants:
            if variant == "faith" and not has_background:
                continue
            items.append(f"细节图-{index}-{variant_label(variant)}")
    for index, name in enumerate(_wash_names(selection), start=1):
        if not wanted(name):
            continue
        for variant in variants:
            items.append(f"水洗标-{index}-{variant_label(variant)}")
    return items


@dataclass
class RefinedAsset:
    """一张成品：kind 为 main/detail/white/spec/combo/wash，variant 为 faith/iron。"""

    kind: str
    variant: str
    path: Path
    original: str = ""
    color: str = ""
    index: int = 0
    has_background: bool = True
    brand_avoid: bool = False
    purpose: str = ""  # 原图比例版标记 main/detail/wash；普通产物为空


@dataclass
class RefineResult:
    """一款的精修产物；失败的图不在产物里，只出现在 failures。

    旧字段 main_png/detail_jpgs 保留给单版本调用；多版本结果放在 assets。
    """

    main_png: Path | None = None
    detail_jpgs: list[Path] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)
    assets: list[RefinedAsset] = field(default_factory=list)


def _tone_rule(rules: dict) -> dict:
    """取色调规则：优先用传入字典里的 tone / 色调字段，否则读 rules/tone.yaml。"""
    if isinstance(rules.get("tone"), dict):
        return dict(rules["tone"])
    if "brightness_gain" in rules or "contrast_gain" in rules:
        return dict(rules)
    return load_rule("tone", ROOT / "assets" / "rules")


def _corner_target(rules: dict) -> float:
    """细节图四角均值目标，规则未给时用常量 212。"""
    value = rules.get("corner_target")
    return float(value) if value is not None else CORNER_TARGET


def _anchor_config(tone: dict | None) -> tuple[bool, float]:
    """颜色锚定开关与强度（0–1）；缺省开启、强度 1.0。"""
    tone = tone or {}
    enabled = bool(tone.get("anchor", True))
    try:
        strength = float(tone.get("anchor_strength", 1.0))
    except (TypeError, ValueError):
        strength = 1.0
    return enabled, min(max(strength, 0.0), 1.0)


def _uniform_corners(img: Image.Image, tolerance: float = 28.0) -> bool:
    """四角 8% 方块逐通道中位色是否足够一致：背景色估计法成立的前提。"""
    arr = np.asarray(img.convert("RGB"), dtype=np.float32)
    height, width = arr.shape[:2]
    bh = max(1, int(height * 0.08))
    bw = max(1, int(width * 0.08))
    corners = [
        arr[:bh, :bw], arr[:bh, -bw:], arr[-bh:, :bw], arr[-bh:, -bw:]
    ]
    medians = np.array([
        np.median(part.reshape(-1, 3), axis=0) for part in corners
    ], dtype=np.float32)
    return float(np.ptp(medians, axis=0).max()) <= tolerance


def _reliable_mask(img: Image.Image, mask: np.ndarray) -> bool:
    """主体掩膜可信度：四角背景均匀、面积合理且不贴三边以上。"""
    return _uniform_corners(img) and _reliable_subject_mask(mask)


def _reliable_subject_mask(mask: np.ndarray) -> bool:
    """主体掩膜是否可信：面积 2%–85%，且不贴三边以上（满幅/分割失败保守回退整图）。"""
    area = float(mask.mean())
    if not 0.02 <= area <= 0.85:
        return False
    rows = np.flatnonzero(mask.any(axis=1))
    cols = np.flatnonzero(mask.any(axis=0))
    if rows.size == 0 or cols.size == 0:
        return False
    touches = (
        int(rows[0] == 0)
        + int(rows[-1] == mask.shape[0] - 1)
        + int(cols[0] == 0)
        + int(cols[-1] == mask.shape[1] - 1)
    )
    return touches <= 2


def _anchor_stats(
    small: Image.Image, mask: np.ndarray | None
) -> np.ndarray | None:
    """缩略图上取主体 RGB 的 p5/p50/p95（3×3：分位行 × RGB 列）。"""
    arr = np.asarray(small.convert("RGB"), dtype=np.float32)
    if mask is not None:
        pixels = arr[np.asarray(mask, dtype=bool)]
        if pixels.shape[0] < 64:
            return None
    else:
        pixels = arr.reshape(-1, 3)
    if pixels.shape[0] < 64:
        return None
    return np.percentile(pixels, list(_ANCHOR_QUANTILES), axis=0)


def _load_small_reference(reference) -> Image.Image | None:
    """读取参考图并缩到分析边长；路径不存在或不可读返回 None。"""
    if isinstance(reference, Image.Image):
        small = reference.convert("RGB")
        small.thumbnail((_ANCHOR_EDGE, _ANCHOR_EDGE), Image.Resampling.LANCZOS)
        return small
    path = Path(reference)
    if not path.is_file():
        return None
    try:
        with Image.open(path) as raw:
            # JPEG draft 先按 1/2、1/4… 解码，避免为 800px 统计把 6000×4000 整图读进内存
            raw.draft("RGB", (_ANCHOR_EDGE, _ANCHOR_EDGE))
            img = ImageOps.exif_transpose(raw)
            img.thumbnail((_ANCHOR_EDGE, _ANCHOR_EDGE), Image.Resampling.LANCZOS)
            return img.convert("RGB").copy()
    except (OSError, ValueError):
        return None


def _resize_mask(mask: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    """最近邻把掩膜缩放到目标 (width, height)。"""
    return np.asarray(
        Image.fromarray(mask.astype(np.uint8) * 255).resize(
            size, Image.Resampling.NEAREST
        )
    ) > 0


def _map_channel(
    values: np.ndarray, src_q: np.ndarray, dst_q: np.ndarray,
    strength: float,
) -> np.ndarray:
    """按稳健分位数做分段线性映射；无明显对比度时退化为中位平移。"""
    if float(src_q[2] - src_q[0]) < 2.0:
        mapped = values + float(dst_q[1] - src_q[1])
    else:
        xp = np.array([0.0, src_q[0], src_q[1], src_q[2], 255.0], dtype=np.float64)
        fp = np.array([0.0, dst_q[0], dst_q[1], dst_q[2], 255.0], dtype=np.float64)
        xp, index = np.unique(xp, return_index=True)
        mapped = np.interp(values, xp, fp[index]).astype(np.float32)
    delta = np.clip(mapped - values, -_ANCHOR_MAX_SHIFT, _ANCHOR_MAX_SHIFT)
    return values + delta * strength


def _anchor_color(
    product_img: Image.Image,
    reference,
    *,
    subject_only: bool = True,
    tone: dict | None = None,
) -> Image.Image:
    """把 Seedream 成品颜色锚定到参考原图：保持背景，校正主体偏色与明暗。

    参考图可以是路径或图像。subject_only=True（主图/带背景细节图）必须两侧
    主体掩膜都可信才只改成品主体；任一侧不可信时原样返回，宁可跳过锚定也不把
    背景混入主体分位数（如灰色桌面被当成主体会抬高参考高光）。subject_only=False
    （无背景材质特写）按整图分位数映射。关闭或参考图不可读时原样返回。
    """
    enabled, strength = _anchor_config(tone)
    if not enabled or strength <= 0:
        return product_img
    if product_img.width < 8 or product_img.height < 8:
        return product_img
    ref_small = _load_small_reference(reference)
    if ref_small is None:
        return product_img

    rgb_img = product_img.convert("RGB")
    prod_small = rgb_img.copy()
    prod_small.thumbnail((_ANCHOR_EDGE, _ANCHOR_EDGE), Image.Resampling.LANCZOS)

    if subject_only:
        ref_mask = segment.segment_subject(ref_small)
        prod_mask_full = segment.segment_subject(rgb_img)
        prod_mask_small = _resize_mask(prod_mask_full, prod_small.size)
        if not (_reliable_mask(ref_small, ref_mask)
                and _reliable_mask(prod_small, prod_mask_full)
                and _reliable_mask(prod_small, prod_mask_small)):
            return product_img
        ref_stats = _anchor_stats(ref_small, ref_mask)
        prod_stats = _anchor_stats(prod_small, prod_mask_small)
        target_mask = prod_mask_full
    else:
        ref_stats = _anchor_stats(ref_small, None)
        prod_stats = _anchor_stats(prod_small, None)
        target_mask = None
    if ref_stats is None or prod_stats is None:
        return product_img

    rgb = np.asarray(rgb_img, dtype=np.float32)
    out = rgb.copy()
    if target_mask is not None:
        region = out[target_mask]
        for channel in range(3):
            region[:, channel] = _map_channel(
                region[:, channel], prod_stats[:, channel],
                ref_stats[:, channel], strength,
            )
        out[target_mask] = region
    else:
        for channel in range(3):
            out[:, :, channel] = _map_channel(
                out[:, :, channel], prod_stats[:, channel],
                ref_stats[:, channel], strength,
            )
    out = np.clip(np.round(out), 0, 255).astype(np.uint8)
    if product_img.mode == "RGBA":
        alpha = np.asarray(product_img)[:, :, 3]
        return Image.fromarray(np.dstack([out, alpha]))
    return Image.fromarray(out)


def _square_crop_box(img: Image.Image) -> tuple[int, int, int, int]:
    """取 1:1 裁切窗口：主体掩膜可信时跟随主体 bbox 中心，否则居中。"""
    side = min(img.size)
    left = (img.width - side) // 2
    top = (img.height - side) // 2
    mask = segment.segment_subject(img)
    if mask.any() and _reliable_mask(img, mask):
        rows = np.flatnonzero(mask.any(axis=1))
        cols = np.flatnonzero(mask.any(axis=0))
        center_x = (int(cols[0]) + int(cols[-1])) // 2
        center_y = (int(rows[0]) + int(rows[-1])) // 2
        left = min(max(center_x - side // 2, 0), img.width - side)
        top = min(max(center_y - side // 2, 0), img.height - side)
    return left, top, left + side, top + side


def _prepare_detail_reference(original: Path, work_dir: Path, tag: str,
                              avoid_boxes=()) -> Path:
    """生成 1:1 重点取景参考图：非方形原图裁成方形，不补空白。

    按可信主体掩膜中心取景，掩膜不可信时居中裁剪；原图已是方形或缺失时原样返回。
    给定 avoid_boxes 时按品牌标志框避让取景（移动或放大），即使原图是方形也重新裁剪。
    """
    original = Path(original)
    if not original.is_file():
        return original
    avoid_boxes = tuple(avoid_boxes or ())
    try:
        with Image.open(original) as raw:
            raw.draft("RGB", (_DETAIL_REF_EDGE, _DETAIL_REF_EDGE))
            img = ImageOps.exif_transpose(raw)
            rgb = img.convert("RGB")
    except (OSError, ValueError):
        return original
    if avoid_boxes:
        preferred_box = _square_crop_box(rgb)
        preferred = ((preferred_box[0] + preferred_box[2]) / 2.0,
                     (preferred_box[1] + preferred_box[3]) / 2.0)
        crop_box = brands.avoid_crop_box(rgb.size, avoid_boxes,
                                         preferred_center=preferred)
        rgb = rgb.crop(crop_box)
    elif rgb.width == rgb.height:
        rgb.close()
        return original
    else:
        rgb = rgb.crop(_square_crop_box(rgb))
    rgb.thumbnail((_DETAIL_REF_EDGE, _DETAIL_REF_EDGE), Image.Resampling.LANCZOS)
    target = Path(work_dir) / "refs" / f"{tag}-ref.jpg"
    target.parent.mkdir(parents=True, exist_ok=True)
    rgb.save(target, "JPEG", quality=95)
    rgb.close()
    return target


def _mask_bbox(mask: np.ndarray) -> tuple[int, int, int, int] | None:
    """返回掩膜前景的 (left, upper, right, lower)，含右/下边界；空掩膜返回 None。"""
    rows = np.flatnonzero(np.any(mask, axis=1))
    cols = np.flatnonzero(np.any(mask, axis=0))
    if rows.size == 0 or cols.size == 0:
        return None
    return int(cols[0]), int(rows[0]), int(cols[-1]), int(rows[-1])


def normalize_composition(
    rgba: Image.Image,
    canvas: tuple[int, int],
    height_range: tuple[float, float],
) -> Image.Image:
    """按主体实际 bbox 缩放到目标占高，再水平/垂直居中贴到透明画布。

    不假设输入宽高比，缩放比全部由掩膜 bbox 的实际像素反算；对极小主体
    限制放大倍率，避免输出尺寸失控。掩膜为空（整张透明）时原样返回。
    """
    img = rgba.convert("RGBA")
    mask = segment.segment_subject(img)
    bbox = _mask_bbox(mask)
    # 不透明输入（Seedream 出图、原片）没有可用的抠图信息：颜色距离掩膜会漏掉
    # 白/米白/浅灰主体，按掩膜清 alpha 会把主体清成只剩印花，因此只借它定位 bbox。
    alpha_arr = np.asarray(img.getchannel("A"))
    cutout = bool((alpha_arr < 250).any())
    if (not cutout and bbox is not None
            and np.count_nonzero(mask) < mask.size * 0.02):
        # 不透明输入上掩膜只抓到印花/轮廓线等小块时按整图构图，避免主体被放大裁掉
        bbox = None
    if bbox is None:
        if not cutout:
            bbox = (0, 0, img.width - 1, img.height - 1)
        else:
            return img.copy()

    left, top, right, bottom = bbox
    bbox_height = bottom - top + 1
    target_height = canvas[1] * (height_range[0] + height_range[1]) / 2.0
    scale = target_height / bbox_height
    max_scale = _SCALE_CAP_FACTOR * max(canvas) / max(img.size)
    scale = min(scale, max_scale)

    new_width = max(1, round(img.width * scale))
    new_height = max(1, round(img.height * scale))

    # 掩膜外的像素 alpha 置 0，缩放后只保留主体及边缘过渡（仅对真抠图生效）
    arr = np.asarray(img).copy()
    if cutout:
        arr[:, :, 3] = np.where(mask, arr[:, :, 3], 0)
    cut = Image.fromarray(arr).resize(
        (new_width, new_height), Image.Resampling.LANCZOS
    )

    # 主体中心映射到缩放后坐标，再贴到画布正中
    scale_x = new_width / img.width
    scale_y = new_height / img.height
    center_x = (left + right + 1) / 2.0 * scale_x
    center_y = (top + bottom + 1) / 2.0 * scale_y
    offset_x = round(canvas[0] / 2.0 - center_x)
    offset_y = round(canvas[1] / 2.0 - center_y)

    out = Image.new("RGBA", canvas, (0, 0, 0, 0))
    out.paste(cut, (offset_x, offset_y), cut)
    return out


def apply_tone(
    img: Image.Image,
    tone: dict,
    mask: np.ndarray | None = None,
    sample_mask: np.ndarray | None = None,
) -> tuple[Image.Image, tuple[float, float, float] | None]:
    """灰世界白平衡 + 亮度/对比校正；返回校正图与检测到的中性色。

    近中性像素（|R-G|<20 且 |G-B|<20 且亮度>120）的中位色作为中性色，
    按该色各通道均值逐通道缩放（只纠色偏，不把 212 灰背景抬成 255）；
    随后亮度乘 (1+brightness_gain)，对比走 (v-128)*(1+contrast_gain)+128，
    最后 clip 到 0-255。无中性色时只做亮度/对比并返回 None。RGBA 输入
    保持 RGBA，alpha 不变。

    给定 mask 时只在 mask 内采样并校正，mask 外像素原样返回；未给 mask
    时 RGBA 图的 alpha=0 像素不参与采样。`sample_mask` 单独指定白点采样
    区域（细节图用背景估白点，避免把主体颜色当白点），校正仍只落在 mask
    内。neutral 只要检测到就返回，`gray_world=False` 仅表示不应用白平衡。
    """
    has_alpha = img.mode == "RGBA"
    alpha = np.asarray(img)[:, :, 3] if has_alpha else None

    if mask is not None:
        region = np.asarray(mask, dtype=bool)
        if region.shape != (img.height, img.width):
            raise ValueError(
                f"掩膜尺寸 {region.shape} 与图像尺寸 {(img.height, img.width)} 不一致"
            )
        if has_alpha:
            region = region & (alpha > 0)
    else:
        region = None

    # 采样掩膜：sample_mask 优先，否则 mask，最后仅排除 alpha=0 的背景
    if sample_mask is not None:
        sample = np.asarray(sample_mask, dtype=bool)
        if sample.shape != (img.height, img.width):
            raise ValueError(
                f"采样掩膜尺寸 {sample.shape} 与图像尺寸 {(img.height, img.width)} 不一致"
            )
        if has_alpha:
            sample = sample & (alpha > 0)
    elif mask is not None:
        sample = region
    elif has_alpha:
        sample = alpha > 0
    else:
        sample = None

    analysis = img.convert("RGB")
    if max(analysis.size) > _TONE_ANALYSIS_EDGE:
        analysis.thumbnail(
            (_TONE_ANALYSIS_EDGE, _TONE_ANALYSIS_EDGE), Image.Resampling.LANCZOS
        )
    small = np.asarray(analysis, dtype=np.float32)
    if sample is None:
        sample_small = np.ones(small.shape[:2], dtype=bool)
    else:
        sample_img = Image.fromarray(sample.astype(np.uint8) * 255).resize(
            analysis.size, Image.Resampling.NEAREST
        )
        sample_small = np.asarray(sample_img) > 0
        # 腐蚀一圈，避免主体与背景的抗锯齿边缘被当成中性色
        eroded = cv2.erode(
            sample_small.astype(np.uint8), np.ones((3, 3), np.uint8)
        ) > 0
        if eroded.any():
            sample_small = eroded

    r, g, b = small[:, :, 0], small[:, :, 1], small[:, :, 2]
    neutral_pixels = (
        sample_small
        & (np.abs(r - g) < _NEUTRAL_DIFF)
        & (np.abs(g - b) < _NEUTRAL_DIFF)
        & (small.mean(axis=2) > _NEUTRAL_MIN_BRIGHTNESS)
    )

    neutral: tuple[float, float, float] | None = None
    white_balance = None
    if neutral_pixels.any():
        median = np.median(small[neutral_pixels], axis=0)
        neutral = (float(median[0]), float(median[1]), float(median[2]))
        if tone.get("gray_world", True):
            # 用中性色均值做基准：各通道乘同一亮度基准，只消除色偏，不整体提亮
            white_balance = (float(median.mean()) / median).astype(np.float32)

    rgb = np.asarray(img.convert("RGB"), dtype=np.float32)
    # 校正范围只看 mask（sample_mask 只影响白点采样）；无 mask 时按原逻辑
    if mask is not None:
        target = region
    elif has_alpha:
        target = alpha > 0
    else:
        target = np.ones(rgb.shape[:2], dtype=bool)
    if white_balance is not None:
        rgb[target] *= white_balance
    rgb[target] *= 1.0 + float(tone.get("brightness_gain", 0.0))
    rgb[target] = (rgb[target] - 128.0) * (
        1.0 + float(tone.get("contrast_gain", 0.0))
    ) + 128.0
    rgb = np.clip(np.round(rgb), 0, 255).astype(np.uint8)

    if has_alpha:
        return Image.fromarray(np.dstack([rgb, alpha])), neutral
    return Image.fromarray(rgb), neutral


def paste_back(
    base: Image.Image,
    patch: Image.Image,
    box: tuple[int, int, int, int],
    mask: np.ndarray,
) -> Image.Image:
    """只把 patch 中 mask 为真的像素（含 alpha）原样写到 base 对应位置。"""
    patch_arr = np.asarray(patch.convert("RGBA"))
    mask_arr = np.asarray(mask, dtype=bool)
    if mask_arr.shape != patch_arr.shape[:2]:
        raise ValueError(
            f"掩膜尺寸 {mask_arr.shape} 与补丁尺寸 {patch_arr.shape[:2]} 不一致"
        )

    left, upper, right, lower = (int(v) for v in box)
    height, width = mask_arr.shape
    if right - left != width or lower - upper != height:
        raise ValueError("box 尺寸必须与补丁尺寸一致")

    out = np.asarray(base.convert("RGBA")).copy()

    # 目标区域与画布求交，越界部分裁掉
    x0 = max(0, left)
    y0 = max(0, upper)
    x1 = min(out.shape[1], left + width)
    y1 = min(out.shape[0], upper + height)
    if x1 <= x0 or y1 <= y0:
        return Image.fromarray(out)

    src = patch_arr[y0 - upper : y1 - upper, x0 - left : x1 - left]
    src_mask = mask_arr[y0 - upper : y1 - upper, x0 - left : x1 - left]
    dst = out[y0:y1, x0:x1]
    dst[src_mask] = src[src_mask]
    return Image.fromarray(out)


def make_work_copy(original: Path, max_edge: int) -> tuple[Image.Image, float]:
    """按长边缩放到 max_edge（不放大），返回缩放图与原图/新图的长边倍率。"""
    with imaging.open_upright(original) as img:
        long_edge = max(img.size)
        if long_edge <= max_edge:
            return img.copy(), 1.0
        scale = max_edge / long_edge
        size = (
            max(1, round(img.width * scale)),
            max(1, round(img.height * scale)),
        )
        return img.resize(size, Image.Resampling.LANCZOS), long_edge / max_edge


def rotate_subject(rgba: Image.Image, degrees: int) -> Image.Image:
    """纯几何旋转 90 的整数倍，只搬运像素、不插值不重绘；其他角度抛 ValueError。

    旋转前按主体掩膜把背景像素的 alpha 置 0（RGB 不动），使产物仍只含主体；
    掩膜为空时保留原 alpha。
    """
    if degrees % 90 != 0:
        raise ValueError(f"只支持 90 的整数倍旋转: {degrees}")

    img = rgba.convert("RGBA")
    mask = segment.segment_subject(img)
    if mask.any():
        arr = np.asarray(img).copy()
        arr[:, :, 3] = np.where(mask, arr[:, :, 3], 0)
        img = Image.fromarray(arr)

    turns = degrees % 360
    if turns == 0:
        return img
    method = {
        90: Image.Transpose.ROTATE_90,
        180: Image.Transpose.ROTATE_180,
        270: Image.Transpose.ROTATE_270,
    }[turns]
    return img.transpose(method)


def _diff_mask(patch: np.ndarray, work: np.ndarray) -> np.ndarray:
    """逐通道绝对差 > 6 记为改动，再做 3×3 开运算去掉零散噪点。"""
    delta = np.abs(patch.astype(np.int16) - work.astype(np.int16))
    changed = np.any(delta > _DIFF_TOLERANCE, axis=2).astype(np.uint8)
    opened = cv2.morphologyEx(changed, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    return opened.astype(bool)


def _paste_model_patch(
    base: Image.Image, patch: Image.Image, work_rgba: Image.Image
) -> Image.Image:
    """把豆包产物按差异掩膜回贴到原图，未改动区域保持原图像素。"""
    if patch.size != work_rgba.size:
        patch = patch.resize(work_rgba.size, Image.Resampling.LANCZOS)
    diff = _diff_mask(np.asarray(patch), np.asarray(work_rgba))
    if not diff.any():
        return base
    mask_img = Image.fromarray(diff.astype(np.uint8) * 255).resize(
        base.size, Image.Resampling.NEAREST
    )
    return paste_back(
        base,
        patch.resize(base.size, Image.Resampling.LANCZOS),
        (0, 0, base.width, base.height),
        np.asarray(mask_img) > 0,
    )


def _cleanup_patch(
    original: Path,
    work_dir: Path,
    cfg: DoubaoConfig,
    rules: dict,
    run_fn: RunFn,
    tag: str,
    feedback: str = "",
    prompts_root: Path | None = None,
) -> tuple[Image.Image | None, Image.Image | None, str | None]:
    """工作副本交给豆包做局部清理；返回（补丁、工作副本、失败原因）。

    feedback 非空时（自动重跑）追加上次未通过的原因；为空时提示词与原来完全一致。
    """
    work_img, _ratio = make_work_copy(original, cfg.work_max_edge)
    in_dir = work_dir / "in"
    in_dir.mkdir(parents=True, exist_ok=True)
    work_path = in_dir / f"{tag}-work.png"
    work_img.save(work_path)

    template = prompt_store.read(Path(prompts_root or prompt_store.DEFAULT_ROOT),
                                 "retouch.md")
    prompt = render_prompt(template, [work_path], rules)
    if feedback:
        prompt += f"\n\n## 上次未通过的原因（请针对性修正）\n{feedback}\n"
    # 整款共用同一个工作目录：每次调用前清空 out/，避免把上一张图的产物当成本次结果
    out_dir = work_dir / "out"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir()
    result = run_fn(work_dir, prompt, cfg)
    if not result.ok:
        reason = "豆包额度用尽" if result.error == "quota_exhausted" else result.error
        return None, None, reason or "豆包修图失败"
    if not result.products:
        return None, None, "豆包没有产出修改图"

    # 优先取约定文件名（CLI 可能顺手把预览图也写进 out/），没有再退回首个产物
    expected = out_dir / f"{tag}-work.png"
    product = expected if expected.is_file() else result.products[0]
    with Image.open(product) as patch_img:
        patch = patch_img.convert("RGBA")
    return patch, work_img.convert("RGBA"), None


def _is_tie(category: str, rules: dict) -> bool:
    """规则带 rotate 或品类为 tie 即视为领带链路（R3：只校正朝向，不重绘）。"""
    return bool(rules.get("rotate")) or category == "tie"


def _refine_main(
    original: Path,
    work_dir: Path,
    is_tie: bool,
    cfg: DoubaoConfig,
    rules: dict,
    tone: dict,
    run_fn: RunFn,
    feedback: str = "",
    prompts_root: Path | None = None,
) -> Image.Image:
    """主图：领带只做几何旋转，其余品类走豆包局部修补 + 回贴，再构图调色。"""
    if is_tie:
        # 规则 R3：领带只校正朝向，像素不得重绘，跳过豆包
        with imaging.open_upright(original) as img:
            full = img.convert("RGBA")
    else:
        patch, work_rgba, error = _cleanup_patch(
            original, work_dir, cfg, rules, run_fn, "主图", feedback, prompts_root
        )
        if error is not None:
            raise RuntimeError(error)
        with imaging.open_upright(original) as img:
            base = img.convert("RGBA")
        full = _paste_model_patch(base, patch, work_rgba)

    rotate = rules.get("rotate")
    if rotate:
        full = rotate_subject(full, int(rotate))

    canvas = TIE_CANVAS if is_tie else MAIN_CANVAS
    full = normalize_composition(full, canvas, COMPOSE_HEIGHT)
    full, _ = apply_tone(full, tone)
    return full


def _fit_detail_to(img: Image.Image, target: tuple[int, int]) -> Image.Image:
    """等比缩放到覆盖目标画布后按主体位置取窗口，避免裁掉展示部位。"""
    target_w, target_h = target
    scale = max(target_w / img.width, target_h / img.height)
    if scale != 1.0:
        img = img.resize(
            (max(1, round(img.width * scale)), max(1, round(img.height * scale))),
            Image.Resampling.LANCZOS,
        )
    if img.size == (target_w, target_h):
        return img
    left = (img.width - target_w) // 2
    top = (img.height - target_h) // 2
    mask = segment.segment_subject(img)
    if mask.any():
        rows = np.flatnonzero(mask.any(axis=1))
        cols = np.flatnonzero(mask.any(axis=0))
        center_x = (int(cols[0]) + int(cols[-1])) // 2
        center_y = (int(rows[0]) + int(rows[-1])) // 2
        left = min(max(center_x - target_w // 2, 0), img.width - target_w)
        top = min(max(center_y - target_h // 2, 0), img.height - target_h)
    return img.crop((left, top, left + target_w, top + target_h))


def _fit_detail(img: Image.Image) -> Image.Image:
    """本地保真分支落 1:1 规格：按主体位置取方形，避免裁掉展示部位。"""
    return _fit_detail_to(img, DETAIL_SIZE)


def _fit_detail_3x4(img: Image.Image) -> Image.Image:
    """本地保真分支落 3:4 规格：保持完整取景并尽量居中主体。"""
    return _fit_detail_to(img, DETAIL_3X4_SIZE)


def _detail_3x4_target(target: Path) -> Path:
    """1:1 细节图目标路径对应的 3:4 精修产物路径。"""
    target = Path(target)
    return target.with_name(f"{target.stem}-3x4{target.suffix or '.jpg'}")


def _require_detail_image(path: Path, expected: tuple[int, int], label: str) -> Image.Image:
    """校验模型成品的画幅比例，再由规则代码按流水线取景/缩放落到目标像素。

    模型默认输出原生分辨率（1:1 为 1536×1536、3:4 为 1330×1773），比例达标后
    直接由代码处理像素规格，不因像素数不符要求模型重跑；比例偏差超 1% 才失败。
    """
    try:
        with Image.open(path) as img:
            width, height = img.size
            ratio = width / height if height else 0.0
            expected_w, expected_h = expected
            want_ratio = expected_w / expected_h if expected_h else 0.0
            if width <= 0 or height <= 0 or abs(ratio - want_ratio) > _DETAIL_RATIO_TOLERANCE:
                raise RuntimeError(
                    f"细节图 {label} 成品比例不符：{width}×{height}"
                    f"（比例 {ratio:.3f}，要求 {want_ratio:.3f}）"
                )
            rgb = img.convert("RGB")
            if rgb.size != expected:
                rgb = _fit_detail_to(rgb, expected)
            return rgb
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"细节图 {label} 成品无法读取：{exc}") from exc


def _balance_background(
    img: Image.Image, mask: np.ndarray, target: float
) -> Image.Image:
    """只对背景像素做整体偏移，使四角均值趋近 target，主体像素不动。

    掩膜为空（整幅面料/无主体）时按整图背景处理；偏移后上限钳到 235，
    避免明亮背景被裁成纯白或过曝。
    """
    arr = np.asarray(img.convert("RGB"), dtype=np.float32)
    delta = target - metrics.corner_mean(arr)
    background = ~np.asarray(mask, dtype=bool)
    arr[background] = np.clip(
        arr[background] + delta, 0.0, _BACKGROUND_MAX
    )
    return Image.fromarray(np.round(arr).astype(np.uint8))


def _refine_detail(
    original: Path,
    work_dir: Path,
    cfg: DoubaoConfig,
    rules: dict,
    tone: dict,
    run_fn: RunFn,
    tag: str,
    corner_target: float,
    skip_doubao: bool = False,
    feedback: str = "",
    prompts_root: Path | None = None,
) -> tuple[Image.Image, str | None]:
    """细节图：豆包局部清理 → 落规格 → 主体内调色 → 背景均值归一。

    领带链路（skip_doubao）或豆包失败时保留原图继续后续脚本步；主体掩膜
    为空（面料微距/翻折细节）时回退为整图调色，不记失败。
    """
    if skip_doubao:
        patch, work_rgba, error = None, None, None
    else:
        patch, work_rgba, error = _cleanup_patch(
            original, work_dir, cfg, rules, run_fn, tag, feedback, prompts_root
        )
    with imaging.open_upright(original) as img:
        full = img.convert("RGBA")
    if error is None and patch is not None:
        full = _paste_model_patch(full, patch, work_rgba)

    detail = _fit_detail(full.convert("RGB"))
    mask = segment.segment_subject(detail)
    if mask.any():
        detail, _ = apply_tone(detail, tone, mask=mask, sample_mask=~mask)
    else:
        # 无主体（整幅面料）时按整图调色，避免静默跳过色偏/曝光校正
        detail, _ = apply_tone(detail, tone)
    detail = _balance_background(detail, mask, corner_target)
    return detail, error


def _refine_legacy(
    original: Path,
    selection: Selection,
    work_dir: Path,
    cfg: DoubaoConfig,
    rules: dict,
    run_fn: RunFn = run_task,
    *,
    feedback: str | None = None,
    only: list[str] | None = None,
    prompts_root: Path | None = None,
) -> RefineResult:
    """整款精修：主图按品类走不同画布/豆包策略，细节图逐张局部清理与调色。

    `original` 为选图来源目录，`selection.main` / `selection.details` 是其下
    文件名；`work_dir/out` 由调用方保证干净。任一图失败记入 failures 继续，
    不抛异常；主图失败时 `main_png` 为 None，细节仍会尝试处理。

    feedback：自动重跑时传入的未通过原因，拼入豆包提示词。
    only：仅处理这些原图文件名（按 basename 匹配）；未列入的图不处理，
    对应的 main_png 为 None 或不出现在 detail_jpgs 中，由调用方合并已有产物。
    """
    feedback = feedback or ""
    selected = None if only is None else {Path(name).name for name in only}

    def wanted(name: str) -> bool:
        return selected is None or Path(name).name in selected

    original = Path(original)
    work_dir = Path(work_dir)
    refined_dir = work_dir / "refined"
    refined_dir.mkdir(parents=True, exist_ok=True)

    main_target = refined_dir / "主图.png"
    tone = _tone_rule(rules)
    corner_target = _corner_target(rules)
    is_tie = _is_tie(selection.category, rules)
    failures: list[dict] = []
    detail_jpgs: list[Path] = []
    main_png: Path | None = None

    if wanted(selection.main):
        try:
            main_img = _refine_main(
                original / selection.main,
                work_dir,
                is_tie,
                cfg,
                rules,
                tone,
                run_fn,
                feedback,
                prompts_root,
            )
            main_img.save(main_target, dpi=(300, 300))
            main_png = main_target
        except Exception as exc:
            failures.append({"file": Path(selection.main).name, "reason": str(exc)})

    for index, name in enumerate(selection.details, start=1):
        if not wanted(name):
            continue
        target = refined_dir / f"细节图-{index}.jpg"
        try:
            detail, error = _refine_detail(
                original / name,
                work_dir,
                cfg,
                rules,
                tone,
                run_fn,
                f"细节图-{index}",
                corner_target,
                skip_doubao=is_tie,
                feedback=feedback,
                prompts_root=prompts_root,
            )
            if error is not None:
                failures.append({"file": Path(name).name, "reason": error})
            detail.save(target, "JPEG", quality=95)
            detail_jpgs.append(target)
        except Exception as exc:
            failures.append({"file": Path(name).name, "reason": str(exc)})

    return RefineResult(main_png, detail_jpgs, failures)


# ---------------------------------------------------------------------------
# 版本化精修：当前只配置成品图


def refine_product(
    original: Path,
    selection: Selection,
    work_dir: Path,
    cfg: DoubaoConfig,
    rules: dict,
    run_fn: RunFn = run_task,
    *,
    feedback: str | None = None,
    only: list[str] | None = None,
    variants: tuple[str, ...] | None = None,
    prompts_root: Path | None = None,
    progress: Callable[[int, int, str], None] | None = None,
    reuse: bool = False,
    detail_bg: str = "#EFEFEF",
    detail_padding: tuple[int, int] = (10, 10),
    brand_avoid: dict[str, brands.BrandHit] | None = None,
) -> RefineResult:
    """精修入口；variants 为 None 时走旧单版本实现，否则按 variants 逐版生成。

    reuse 为真时复用工作目录里已有的完整成品，只补缺失或损坏的图（崩溃后续跑）。
    detail_padding 为 3:4 细节图上下纯白留白像素，与 1:1 细节图排版留白标准一致。
    brand_avoid 为品牌识别命中的细节图：仅这些图调整取景避开品牌标志纽扣。
    """
    if variants is None:
        return _refine_legacy(original, selection, work_dir, cfg, rules, run_fn,
                              feedback=feedback, only=only, prompts_root=prompts_root)
    return _refine_variants(original, selection, work_dir, cfg, rules, run_fn,
                            feedback=feedback or "", only=only, variants=variants,
                            prompts_root=prompts_root, progress=progress, reuse=reuse,
                            detail_bg=detail_bg, detail_padding=detail_padding,
                            brand_avoid=brand_avoid)


def _subject_crop(rgba: Image.Image) -> Image.Image:
    alpha = np.asarray(rgba)[:, :, 3]
    rows = np.flatnonzero((alpha > 10).any(axis=1))
    cols = np.flatnonzero((alpha > 10).any(axis=0))
    if len(rows) == 0 or len(cols) == 0:
        return rgba
    return rgba.crop((cols[0], rows[0], cols[-1] + 1, rows[-1] + 1))


def _paste_fit(base: Image.Image, rgba: Image.Image, max_w: int, max_h: int,
               center: tuple[int, int]) -> None:
    subject = _subject_crop(rgba)
    scale = min(max_w / subject.width, max_h / subject.height)
    size = (max(1, round(subject.width * scale)), max(1, round(subject.height * scale)))
    subject = subject.resize(size, Image.Resampling.LANCZOS)
    x = center[0] - subject.width // 2
    y = center[1] - subject.height // 2
    if base.mode == "RGBA":
        base.alpha_composite(subject, (x, y))
    else:
        base.paste(subject, (x, y), subject)


def _white_png(rgba: Image.Image, out: Path, side: int = 1200) -> Path:
    """白底图保留透明背景 PNG，主体居中落 1:1 画布，不铺白底。"""
    base = Image.new("RGBA", (side, side), (255, 255, 255, 0))
    _paste_fit(base, rgba, side, round(side * 0.65), (side // 2, side // 2))
    base.save(out, "PNG", dpi=(72, 72))
    return out


def _spec_jpg(rgba: Image.Image, out: Path, side: int = 1200) -> Path:
    base = Image.new("RGB", (side, side), (255, 255, 255))
    _paste_fit(base, rgba, round(side * 0.9), round(side * 0.9), (side // 2, side // 2))
    base.save(out, "JPEG", quality=95, dpi=(72, 72))
    return out


def _wash_jpg(img: Image.Image, out: Path, side: int = WASH_CANVAS,
              margin: int = WASH_MARGIN) -> Path:
    """水洗标等比 contain 到 1:1 白底画布，标签完整、不变形、不裁切。"""
    rgb = img.convert("RGB")
    inner = side - margin * 2
    scale = min(inner / rgb.width, inner / rgb.height)
    size = (max(1, round(rgb.width * scale)), max(1, round(rgb.height * scale)))
    base = Image.new("RGB", (side, side), (255, 255, 255))
    base.paste(rgb.resize(size, Image.Resampling.LANCZOS),
               ((side - size[0]) // 2, (side - size[1]) // 2))
    base.save(out, "JPEG", quality=95, dpi=(72, 72))
    return out


def _combo_png(mains: list[Image.Image], out: Path, side: int = 1200,
               gap: int = 40) -> Path:
    base = Image.new("RGB", (side, side), (220, 219, 213))
    columns = 2
    rows = (len(mains) + columns - 1) // columns
    cell_w = (side - gap * (columns + 1)) // columns
    cell_h = (side - gap * (rows + 1)) // rows
    for index, rgba in enumerate(mains):
        row, col = divmod(index, columns)
        x = gap + col * (cell_w + gap) + cell_w // 2
        y = gap + row * (cell_h + gap) + cell_h // 2
        _paste_fit(base, rgba, cell_w, cell_h, (x, y))
    base.save(out, "PNG", dpi=(300, 300))
    return out


def _parallel_tasks(cfg: DoubaoConfig) -> int:
    """并发上限；旧调用方没有该字段时按串行处理，保持原有行为。"""
    try:
        return max(1, int(getattr(cfg, "parallel_tasks", 1)))
    except (TypeError, ValueError):
        return 1


def _occupied_reason(reason: str) -> bool:
    """失败原因是否为豆包客户端占用（同步串行重试一次）。"""
    return "occupied" in reason.lower() or "占用" in reason


@dataclass
class _Job:
    """一张图的生图作业：在作业内判定复用，结果等线程池结束后按声明顺序收集。"""

    kind: str
    label: str
    variant: str
    name: str
    stem: str
    target: Path
    run: Callable[[], RefinedAsset | list[RefinedAsset]]
    color: str = ""
    index: int = 0
    has_background: bool = True
    brand_avoid: bool = False
    extra_target: Path | None = None
    assets: list[RefinedAsset] = field(default_factory=list)
    failure: dict | None = None


def _job_main(original: Path, name: str, work_dir: Path, cfg: DoubaoConfig,
              rules: dict, run_fn: RunFn, template: str, feedback: str,
              variant: str, color: str, target: Path, is_tie: bool = False,
              tone: dict | None = None, base_main: Path | None = None,
              base_color: str = "") -> RefinedAsset:
    """主图作业：Seedream 生图 + 居中裁切到 1200 + 颜色锚定 + 构图归一 + 软键，落盘 PNG。

    多色款非主推色传入 base_main（主推色成品）：以它作为版型/构图基准，目标色原图只作颜色参考。
    """
    use_color_ref = base_main is not None
    prompt = seedream.build_prompt(
        template, part="主图", kind="main", has_background=True,
        iron=variant == "iron", color=color,
        color_ref=use_color_ref, base_color=base_color if use_color_ref else "")
    if feedback:
        prompt += f"\n\n## 上次未通过的原因（请针对性修正）\n{feedback}\n"
    if use_color_ref:
        product = seedream.generate(
            base_main, work_dir, prompt, cfg, run_fn,
            f"main-{color or 'single'}-{variant}",
            color_reference=original / name)
    else:
        product = seedream.generate(original / name, work_dir, prompt, cfg,
                                    run_fn, f"main-{color or 'single'}-{variant}")
    # 1:1 主图统一 1200×1200（领带同样走 1200，不再单独出 5982）
    canvas = TIE_CANVAS if is_tie else MAIN_CANVAS
    with Image.open(product) as img:
        img = img.convert("RGB")
        if rules.get("rotate"):
            img = img.rotate(-float(rules["rotate"]), expand=True)
        img = ImageOps.fit(img, canvas, Image.Resampling.LANCZOS)
    img = _anchor_color(img, original / name, subject_only=True, tone=tone)
    # 与旧链路一致：按主体 bbox 归一构图到目标占高并居中，再铺白底做 soft key
    normalized = normalize_composition(img, canvas, COMPOSE_HEIGHT)
    white = Image.new("RGB", canvas, (255, 255, 255))
    white.paste(normalized, (0, 0), normalized)
    rgba = softkey.to_rgba(white)
    rgba.save(target, dpi=(300, 300))
    return RefinedAsset("main", variant, target, name, color)


def _job_detail(original: Path, name: str, work_dir: Path, cfg: DoubaoConfig,
                run_fn: RunFn, template: str, feedback: str, variant: str,
                has_background: bool, index: int, target: Path,
                detail_bg: str = "#EFEFEF",
                detail_padding: tuple[int, int] = (10, 10),
                tone: dict | None = None,
                brand_hit: brands.BrandHit | None = None) -> list[RefinedAsset]:
    """细节图作业：预取景参考图 → 一次 Seedream 同出 1:1 与 3:4 → 校验比例并缩放落规格 → 锚定落盘。

    命中品牌标志的图只调整取景避开带标志纽扣（有坐标框时裁剪参考图，否则提示词避让）。
    """
    avoid = bool(brand_hit)
    avoid_mode = "crop" if (brand_hit and brand_hit.boxes) else (
        "prompt" if brand_hit else "")
    prompt = seedream.build_prompt(
        template, part="细节图", kind="detail",
        has_background=has_background, iron=variant == "iron",
        detail_bg=detail_bg, brand_avoid=avoid_mode)
    if feedback:
        prompt += f"\n\n## 上次未通过的原因（请针对性修正）\n{feedback}\n"
    # 无背景材质特写：先逆时针旋转 45°，让水平折痕变成从左下到右上，再交模型补全细节
    rotate = 45.0 if variant == "iron" and not has_background else 0.0
    tag = f"detail-{index}-{variant}"
    if brand_hit is not None and brand_hit.boxes:
        # 先按品牌标志框避让裁切参考图，再交给 Seedream（需要旋转时由它内部旋转）
        reference = _prepare_detail_reference(
            original / name, work_dir, tag, avoid_boxes=brand_hit.boxes)
    elif rotate:
        reference = original / name
    else:
        reference = _prepare_detail_reference(original / name, work_dir, tag)
    square_product, tall_product = seedream.generate_detail_pair(
        reference, work_dir, prompt, cfg, run_fn, tag, rotate=rotate)
    # 模型只负责按画幅构图：代码校验比例后等比缩放到目标像素，不裁切主体，也不因像素数重跑模型
    detail = _require_detail_image(square_product, DETAIL_SIZE, "1:1")
    tall = _require_detail_image(tall_product, DETAIL_3X4_SIZE, "3:4")
    # 带背景细节图用原图做颜色锚定参考：参考图已裁去多余边缘，仍以原图主体分位数为准
    anchor_ref = original / name if has_background else reference
    detail = _anchor_color(detail, anchor_ref, subject_only=has_background, tone=tone)
    tall = _anchor_color(tall, anchor_ref, subject_only=has_background, tone=tone)
    tall = imaging.pad_detail_image(tall, detail_padding)
    detail.save(target, "JPEG", quality=95, dpi=(300, 300))
    tall_target = _detail_3x4_target(target)
    tall.save(tall_target, "JPEG", quality=95, dpi=(300, 300))
    return [RefinedAsset("detail", variant, target, name, "", index,
                         has_background=has_background, brand_avoid=avoid),
            RefinedAsset("detail3x4", variant, tall_target, name, "", index,
                         has_background=has_background, brand_avoid=avoid)]


def _job_wash(original: Path, name: str, work_dir: Path, cfg: DoubaoConfig,
              run_fn: RunFn, template: str, feedback: str, variant: str,
              index: int, target: Path) -> RefinedAsset:
    """水洗标作业：Seedream 美化后等比 contain 到 1:1 白底，落盘 JPEG。"""
    prompt = seedream.build_prompt(
        template, part="水洗标", kind="wash",
        has_background=True, iron=False)
    if feedback:
        prompt += f"\n\n## 上次未通过的原因（请针对性修正）\n{feedback}\n"
    product = seedream.generate(original / name, work_dir, prompt, cfg,
                                run_fn, f"wash-{index}-{variant}")
    with Image.open(product) as img:
        _wash_jpg(img, target)
    return RefinedAsset("wash", variant, target, name, "", index)


def _refine_variants(
    original: Path,
    selection: Selection,
    work_dir: Path,
    cfg: DoubaoConfig,
    rules: dict,
    run_fn: RunFn,
    *,
    feedback: str,
    only: list[str] | None,
    variants: tuple[str, ...],
    prompts_root: Path | None,
    progress: Callable[[int, int, str], None] | None = None,
    reuse: bool = False,
    detail_bg: str = "#EFEFEF",
    detail_padding: tuple[int, int] = (10, 10),
    brand_avoid: dict[str, brands.BrandHit] | None = None,
) -> RefineResult:
    """Seedream 版本化精修：主图按颜色各一版，细节图按用途决定是否调模型。

    主图/细节图/水洗标的生图与后处理统一封装成作业，用线程池并发执行；
    复用判定在作业内完成，结果等线程池结束后按声明顺序收集，保证顺序确定。
    """
    original = Path(original)
    work_dir = Path(work_dir)
    refined = work_dir / "refined"
    refined.mkdir(parents=True, exist_ok=True)
    # 基础模板 + 品类补丁：品类只覆盖自己声明的段落，其余沿用基础版
    template = prompt_store.seedream_template(
        Path(prompts_root or prompt_store.DEFAULT_ROOT), selection.category)
    tone = _tone_rule(rules)
    selected = None if only is None else {Path(n).name for n in only}
    avoid_map = {Path(k).name: v for k, v in (brand_avoid or {}).items()}

    def wanted(name: str) -> bool:
        return selected is None or Path(name).name in selected

    groups = _groups(selection)
    primary = selection.primary_color or groups[0].name
    if not any(group.name == primary for group in groups):
        primary = groups[0].name  # 主推色填错/不在分组时退回第一组，避免白底与基准缺失
    multi = bool(selection.multi_color and len(groups) > 1)
    wash_names = _wash_names(selection)
    is_tie = _is_tie(selection.category, rules)
    failures: list[dict] = []
    assets: list[RefinedAsset] = []
    main_paths: dict[tuple[str, str], Path] = {}
    total = len(plan_refine_items(selection, variants, only))
    done = 0
    lock = Lock()
    limit_hit = Event()  # 某个作业撞到出图上限：其余作业不再开始新的调用

    def report(current: str) -> None:
        if progress is not None:
            with lock:
                progress(done, total, current)

    def finish() -> None:
        """完成一个作业：done 递增与回调在同一把锁内，避免并发丢计数。"""
        nonlocal done
        with lock:
            done += 1
            if progress is not None:
                progress(done, total, "")

    def _reuse_assets(job: _Job) -> list[RefinedAsset]:
        """复用磁盘成品：细节图必须 1:1 与 3:4 两张都完整可用。"""
        if not (job.target.exists() and _usable_image(job.target)):
            return []
        if job.kind == "detail":
            extra = job.extra_target
            if extra is None or not (extra.exists() and _usable_image(extra)):
                return []
            return [
                RefinedAsset("detail", job.variant, job.target, job.name, "",
                             job.index, has_background=job.has_background,
                             brand_avoid=job.brand_avoid),
                RefinedAsset("detail3x4", job.variant, extra, job.name, "",
                             job.index, has_background=job.has_background,
                             brand_avoid=job.brand_avoid),
            ]
        return [RefinedAsset(job.kind, job.variant, job.target, job.name,
                             job.color, job.index,
                             has_background=job.has_background,
                             brand_avoid=job.brand_avoid)]

    def execute(job: _Job, count: bool = True) -> None:
        """执行单个作业：可复用直接登记成品；异常只记该图失败。"""
        if reuse:
            reused = _reuse_assets(job)
            if reused:
                job.assets = reused
                if count:
                    finish()
                return
        job.assets = []
        job.failure = None
        if limit_hit.is_set():
            return  # 额度已用完：不再发起调用，也不记失败（留 None，整款稍后中止）
        report(job.stem)
        try:
            result = job.run()
            job.assets = result if isinstance(result, list) else [result]
        except DailyLimitReached:
            # 出图上限是整款的事：不记成这张图失败，直接中止本款，未开始的图也不再调用豆包
            limit_hit.set()
            raise
        except Exception as exc:
            job.failure = {"file": job.name, "variant": job.variant,
                           "reason": f"{job.label}生成失败：{exc}"}
        finally:
            if count:
                finish()

    report("")

    # 主图作业：每个颜色一版；多色款先出主推色作为版型基准，其余颜色只换色不改版型
    def main_stem(color: str, variant: str) -> str:
        return (f"主图-{variant_label(variant)}" if not color
                else f"主图-{color}-{variant_label(variant)}")

    def build_main_job(group: ColorGroup, variant: str,
                       base_main: Path | None = None,
                       base_color: str = "") -> _Job:
        name = group.main
        stem = main_stem(group.name, variant)
        target = refined / f"{stem}.png"
        run = partial(_job_main, original, name, work_dir, cfg, rules, run_fn,
                      template, feedback, variant, group.name, target,
                      is_tie=is_tie, tone=tone, base_main=base_main,
                      base_color=base_color)
        return _Job("main", "主图", variant, name, stem, target, run,
                    color=group.name)

    main_order: list[tuple[str, str]] = []
    main_jobs_map: dict[tuple[str, str], _Job] = {}
    stage1_main: list[_Job] = []
    for group in groups:
        for variant in variants:
            name = group.main
            if not name or not wanted(name):
                continue
            key = (group.name, variant)
            main_order.append(key)
            if multi and group.name != primary:
                continue  # 等主推色主图完成后第二阶段生成
            job = build_main_job(group, variant)
            main_jobs_map[key] = job
            stage1_main.append(job)

    # 细节图作业：有背景走模型；faith 版无背景的细节图不调模型，稍后本地处理
    detail_jobs: list[_Job] = []
    for index, name in enumerate(selection.details, start=1):
        if not wanted(name):
            continue
        has_background = bool(selection.has_background.get(Path(name).name, True))
        for variant in variants:
            if variant == "faith" and not has_background:
                continue
            hit = avoid_map.get(Path(name).name)
            stem = f"细节图-{index}-{variant_label(variant)}"
            target = refined / f"{stem}.jpg"
            run = partial(_job_detail, original, name, work_dir, cfg, run_fn,
                          template, feedback, variant, has_background, index, target,
                          detail_bg=detail_bg, detail_padding=detail_padding,
                          tone=tone, brand_hit=hit)
            detail_jobs.append(_Job("detail", "细节图", variant, name, stem, target,
                                    run, index=index, has_background=has_background,
                                    brand_avoid=hit is not None,
                                    extra_target=_detail_3x4_target(target)))

    # 水洗标作业：每张原图调用 Seedream 美化，再等比 contain 到白底
    wash_jobs: list[_Job] = []
    for index, name in enumerate(wash_names, start=1):
        if not wanted(name):
            continue
        for variant in variants:
            stem = f"水洗标-{index}-{variant_label(variant)}"
            target = refined / f"{stem}.jpg"
            run = partial(_job_wash, original, name, work_dir, cfg, run_fn,
                          template, feedback, variant, index, target)
            wash_jobs.append(_Job("wash", "水洗标", variant, name, stem, target,
                                  run, index=index))

    def run_jobs(jobs: list[_Job]) -> None:
        if not jobs:
            return
        workers = min(_parallel_tasks(cfg), len(jobs))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(execute, job) for job in jobs]
            for future in futures:
                future.result()
        if limit_hit.is_set():
            raise DailyLimitReached("今天的出图次数已达上限")
        # 占用降级：线程池结束后对占用失败的图串行重试一次；重试不重复计入 done
        for job in jobs:
            if job.failure is not None and _occupied_reason(job.failure.get("reason", "")):
                execute(job, count=False)

    run_jobs(stage1_main + detail_jobs + wash_jobs)

    if multi:
        primary_paths: dict[str, Path] = {}
        for job in stage1_main:
            if job.color != primary:
                continue
            for asset in job.assets:
                if asset.kind == "main":
                    primary_paths[job.variant] = asset.path
        for variant in variants:
            if variant in primary_paths:
                continue
            existing = refined / f"{main_stem(primary, variant)}.png"
            if existing.exists():
                primary_paths[variant] = existing
        stage2_main: list[_Job] = []
        for group in groups:
            if group.name == primary:
                continue
            for variant in variants:
                key = (group.name, variant)
                if key not in main_order:
                    continue
                base = primary_paths.get(variant)
                job = build_main_job(group, variant, base_main=base,
                                     base_color=primary if base is not None else "")
                main_jobs_map[key] = job
                stage2_main.append(job)
        run_jobs(stage2_main)

    main_jobs = [main_jobs_map[key] for key in main_order if key in main_jobs_map]

    # 按作业声明顺序收集，assets/failures 顺序不受完成先后影响
    def collect(job: _Job) -> None:
        for asset in job.assets:
            assets.append(asset)
            if asset.kind == "main":
                main_paths[(job.variant, job.color)] = asset.path
        if job.failure is not None:
            failures.append(job.failure)

    for job in main_jobs:
        collect(job)

    # 缺重跑的主图时，沿用磁盘上已有成品
    for group in groups:
        for variant in variants:
            key = (variant, group.name)
            if key in main_paths:
                continue
            stem = (f"主图-{variant_label(variant)}" if not group.name
                    else f"主图-{group.name}-{variant_label(variant)}")
            existing = refined / f"{stem}.png"
            if existing.exists():
                main_paths[key] = existing

    # 白底图：只有主推色一个槽位
    for variant in variants:
        source = main_paths.get((variant, primary))
        if source is None:
            continue
        target = refined / f"白底图-{variant_label(variant)}.png"
        try:
            with Image.open(source) as img:
                _white_png(img.convert("RGBA"), target)
            assets.append(RefinedAsset("white", variant, target, str(source), primary))
        except Exception as exc:
            failures.append({"file": str(source), "variant": variant,
                             "reason": f"白底图生成失败：{exc}"})

    # 规格图：每个颜色一张
    for group in groups:
        for variant in variants:
            source = main_paths.get((variant, group.name))
            if source is None:
                continue
            stem = (f"规格图-{variant_label(variant)}" if not group.name
                    else f"规格图-{group.name}-{variant_label(variant)}")
            target = refined / f"{stem}.jpg"
            try:
                with Image.open(source) as img:
                    _spec_jpg(img.convert("RGBA"), target)
                assets.append(RefinedAsset("spec", variant, target, str(source), group.name))
            except Exception as exc:
                failures.append({"file": str(source), "variant": variant,
                                 "reason": f"规格图生成失败：{exc}"})

    # 组合图：多色款
    if selection.multi_color and len(groups) > 1:
        for variant in variants:
            sources = [main_paths.get((variant, g.name)) for g in groups]
            if not all(sources):
                continue
            target = refined / f"主图-组合-{variant_label(variant)}.png"
            try:
                images = []
                for path in sources:
                    with Image.open(path) as img:
                        images.append(img.convert("RGBA"))
                _combo_png(images, target)
                assets.append(RefinedAsset("combo", variant, target, "", ""))
            except Exception as exc:
                failures.append({"file": "组合图", "variant": variant,
                                 "reason": f"组合图生成失败：{exc}"})

    # 细节图：生成结果按声明顺序收集；faith 版无背景的图仍本地直接落原图
    detail_jobs_by_key = {(job.index, job.variant): job for job in detail_jobs}
    for index, name in enumerate(selection.details, start=1):
        if not wanted(name):
            continue
        has_background = bool(selection.has_background.get(Path(name).name, True))
        for variant in variants:
            if not (variant == "faith" and not has_background):
                collect(detail_jobs_by_key[(index, variant)])
                continue
            target = refined / f"细节图-{index}-{variant_label(variant)}.jpg"
            try:
                hit = avoid_map.get(Path(name).name)
                source = original / name
                if hit is not None and hit.boxes:
                    source = _prepare_detail_reference(
                        source, work_dir, f"detail-{index}-{variant}",
                        avoid_boxes=hit.boxes)
                with imaging.open_upright(source) as img:
                    rgb = img.convert("RGB")
                    detail = _fit_detail(rgb.copy())
                    tall = imaging.pad_detail_image(
                        _fit_detail_3x4(rgb.copy()), detail_padding)
                detail.save(target, "JPEG", quality=95, dpi=(300, 300))
                tall_target = _detail_3x4_target(target)
                tall.save(tall_target, "JPEG", quality=95, dpi=(300, 300))
                assets.extend([
                    RefinedAsset("detail", variant, target, name, "", index,
                                 has_background=has_background,
                                 brand_avoid=hit is not None),
                    RefinedAsset("detail3x4", variant, tall_target, name, "", index,
                                 has_background=has_background,
                                 brand_avoid=hit is not None),
                ])
            except Exception as exc:
                failures.append({"file": name, "variant": variant,
                                 "reason": f"细节图生成失败：{exc}"})

    # 水洗标结果按声明顺序收集
    for job in wash_jobs:
        collect(job)

    # 部分重跑：本次没有重新生成、但磁盘上已有的产物回填到 assets，
    # 否则排版、验收与送审只看到这次重跑的子集，会漏掉已通过的细节图/主图。
    have = {(a.kind, a.variant, a.color, a.index) for a in assets}

    def add_existing(kind: str, variant: str, path: Path | None, original: str = "",
                     color: str = "", index: int = 0,
                     has_background: bool = True, brand_avoid: bool = False) -> None:
        key = (kind, variant, color, index)
        if path is None or key in have or not Path(path).exists():
            return
        assets.append(RefinedAsset(kind, variant, Path(path), original, color, index,
                                   has_background=has_background,
                                   brand_avoid=brand_avoid))
        have.add(key)

    for group in groups:
        for variant in variants:
            add_existing("main", variant, main_paths.get((variant, group.name)),
                         group.main, group.name)
            spec_name = (f"规格图-{variant_label(variant)}" if not group.name
                         else f"规格图-{group.name}-{variant_label(variant)}")
            add_existing("spec", variant, refined / f"{spec_name}.jpg", "", group.name)
    for variant in variants:
        if selection.multi_color and len(groups) > 1:
            add_existing("combo", variant,
                         refined / f"主图-组合-{variant_label(variant)}.png")
        add_existing("white", variant, refined / f"白底图-{variant_label(variant)}.png",
                     "", primary)
    for index, name in enumerate(selection.details, start=1):
        has_background = bool(selection.has_background.get(Path(name).name, True))
        avoid = Path(name).name in avoid_map
        for variant in variants:
            label = variant_label(variant)
            add_existing("detail", variant,
                         refined / f"细节图-{index}-{label}.jpg",
                         name, "", index, has_background=has_background,
                         brand_avoid=avoid)
            add_existing("detail3x4", variant,
                         refined / f"细节图-{index}-{label}-3x4.jpg",
                         name, "", index, has_background=has_background,
                         brand_avoid=avoid)
    for index, name in enumerate(wash_names, start=1):
        for variant in variants:
            add_existing("wash", variant,
                         refined / f"水洗标-{index}-{variant_label(variant)}.jpg",
                         name, "", index)

    main_png = next((a.path for a in assets if a.kind == "main"), None)
    detail_jpgs = [a.path for a in assets if a.kind == "detail"]
    return RefineResult(main_png, detail_jpgs, failures, assets)
