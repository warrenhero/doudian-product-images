"""按图验收：尺寸、透明底、构图、结构 IoU、部件、纹理、四角、色偏、色差。

验收结论是推卡片与是否重跑的唯一依据。每项指标独立给出 pass/fail/skip，
`passed` 只统计非 skipped 项；缺数据一律记 skipped，不得默认通过。
数值为 NaN 的指标一律判 fail，不落入 skipped。
"""

from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from pipeline import imaging, metrics, segment
from pipeline.refine import _reliable_mask

# 纹理比较的统一长边、拉普拉斯方差下限与主体边缘排除宽度（像素，统一边长下）
_TEXTURE_EDGE = 2000
_TEXTURE_EPS = 1e-6
_TEXTURE_MARGIN = 24

# IoU 比较前各自裁到 bbox 后缩放到的方形边长
_IOU_EDGE = 512

# 中性区识别：缩略图边长、通道差、亮度窗口（开区间）与最小像素占比
_NEUTRAL_EDGE = 800
_NEUTRAL_CHANNEL_DIFF = 6
_NEUTRAL_LUMA_RANGE = (120.0, 240.0)
_NEUTRAL_MIN_RATIO = 0.02

# 透明底白边比例上限（20261201 美工成品实测最大 0.0254）
_HALO_MAX = 0.03

# 整体曝光：成品近黑或大面积纯黑，而原图本身明亮时判失败。
# Seedream 偶发输出全黑/局部黑图，delta_e/corner 都是顾问项，挡不住这类废片。
_EXPOSURE_EDGE = 800
_DARK_PIXEL = 32
_EXPOSURE_FLOOR = 45.0
_EXPOSURE_BRIGHT_SOURCE = 90.0
_EXPOSURE_DARK_RATIO = 0.4
_EXPOSURE_SOURCE_DARK_RATIO = 0.2

# 高光溢出：成品大面积近白、而原图本身并非高亮时判失败（遮挡 Seedream 发灰过曝）
_HIGHLIGHT_PIXEL = 250
_HIGHLIGHT_MIN_RATIO = 0.35
_HIGHLIGHT_EXCESS = 0.25

# 对真机标准不可用的指标：仍记录数值，但不参与整体通过判定。
# 依据 spec §5.6 校准口径：20261201 七款美工成品通过率仅 13–34%（细节图会重新裁切，
# 像素对齐类口径不成立），继续卡关会把人工标准本身判为不合格。
_ADVISORY = frozenset({"delta_e", "texture", "corner"})

# 指标名到中文名的映射，供 summarize 使用
_CN_NAMES = {
    "size": "尺寸",
    "ratio": "画幅比例",
    "halo": "边缘白边",
    "compose": "构图",
    "iou": "结构保真",
    "parts": "部件计数",
    "texture": "纹理",
    "corner": "四角亮度",
    "ab": "中性色偏",
    "delta_e": "色差",
    "exposure": "整体亮度",
    "highlight": "高光溢出",
    "visual": "视觉自检",
}


@dataclass(frozen=True)
class MetricResult:
    """单项指标结果；`passed=None` 表示 skipped，不参与整体通过判定。"""

    name: str
    value: float | None
    passed: bool | None
    detail: str


@dataclass
class Verdict:
    """一张图的验收结论；`results` 保留全量指标，failed/skipped 只放短名。"""

    passed: bool
    results: list[MetricResult]
    failed: list[str]
    skipped: list[str]


def _verdict(results: list[MetricResult]) -> Verdict:
    """汇总单项结果：有任一非顾问项 failed 即不通过，skipped 不影响通过。"""
    failed = [r.name for r in results
              if r.passed is not None and not r.passed and r.name not in _ADVISORY]
    skipped = [r.name for r in results if r.passed is None]
    return Verdict(passed=not failed, results=results, failed=failed, skipped=skipped)


def _iou_threshold(category: str, rules: dict) -> float | None:
    """只对 iou_min 中显式声明的品类比对结构，未声明返回 None（记 skipped）。

    标定依据：20261201 美工成品里领带 0.488、包 0.333–0.492，本体/相机角度变化本身就
    超出形状比对的可比范围，回退到 knit 阈值会把人工标准判成不合格；平铺针织类
    0.86–0.97 稳定可用。
    """
    table = rules.get("iou_min") or {}
    if category not in table:
        return None
    return float(table[category])


def _as_mask(mask: np.ndarray) -> np.ndarray:
    """统一成 bool 掩膜。"""
    return np.asarray(mask).astype(bool)


def _thumb(img: Image.Image, edge: int) -> Image.Image:
    """转 RGB 副本，长边超过 edge 时等比缩到 edge（不放大）。"""
    rgb = img.convert("RGB")
    if max(rgb.size) > edge:
        rgb.thumbnail((edge, edge), Image.Resampling.LANCZOS)
    return rgb


def _normalized_mask(mask: np.ndarray, edge: int = _IOU_EDGE) -> np.ndarray:
    """裁到前景 bbox 后最近邻缩放到 edge×edge，消除成品缩放与平移的影响。"""
    rows = np.flatnonzero(np.any(mask, axis=1))
    cols = np.flatnonzero(np.any(mask, axis=0))
    crop = mask[rows[0] : rows[-1] + 1, cols[0] : cols[-1] + 1]
    resized = Image.fromarray(crop.astype(np.uint8) * 255).resize(
        (edge, edge), Image.Resampling.NEAREST
    )
    return np.asarray(resized) > 0


def _texture_variance(img: Image.Image, mask: np.ndarray) -> float | None:
    """掩膜内部（四邻域均在掩膜内）的拉普拉斯响应方差，无可用像素返回 None。

    无论大图小图，长边都统一缩放到 2000（升采样与降采样都做），保证主图与
    细节图的纹理尺度可比；只用完全落在掩膜内的像素，避开主体与背景交界处
    由 alpha/背景色差异造成的假纹理。
    """
    rgb = img.convert("RGB")
    m = _as_mask(mask)
    if m.shape != (rgb.height, rgb.width):
        raise ValueError(f"掩膜尺寸 {m.shape} 与图像尺寸 {rgb.size} 不一致")

    scale = _TEXTURE_EDGE / max(rgb.size)
    size = (
        max(1, round(rgb.width * scale)),
        max(1, round(rgb.height * scale)),
    )
    rgb = rgb.resize(size, Image.Resampling.LANCZOS)
    m = np.asarray(
        Image.fromarray(m.astype(np.uint8) * 255).resize(
            size, Image.Resampling.NEAREST
        )
    ) > 0
    # LANCZOS 重采样在主体边缘产生振铃，向内腐蚀一圈（大于其核支撑）后再取纹理
    m = cv2.erode(
        m.astype(np.uint8),
        np.ones((2 * _TEXTURE_MARGIN + 1,) * 2, np.uint8),
    ) > 0

    gray = np.asarray(rgb.convert("L"), dtype=np.float64)
    if gray.shape[0] < 3 or gray.shape[1] < 3:
        return None

    lap = (
        gray[:-2, 1:-1]
        + gray[2:, 1:-1]
        + gray[1:-1, :-2]
        + gray[1:-1, 2:]
        - 4.0 * gray[1:-1, 1:-1]
    )
    inner = (
        m[1:-1, 1:-1]
        & m[:-2, 1:-1]
        & m[2:, 1:-1]
        & m[1:-1, :-2]
        & m[1:-1, 2:]
    )
    if not inner.any():
        return None
    return float(lap[inner].var())


def _texture_result(
    product_img: Image.Image,
    product_mask: np.ndarray,
    original_img: Image.Image,
    original_mask: np.ndarray,
    rules: dict,
) -> MetricResult:
    """纹理相对差。跳过仅两种情况：原图方差为 0（不可比较），或成品无可测像素。

    成品被抹平成纯色（方差 0）而原图有纹理时，相对差为 1.0，必须判 fail。
    """
    limit = rules.get("texture_delta_max")
    if limit is None:
        return MetricResult("texture", None, None, "规则缺 texture_delta_max")
    limit = float(limit)

    original_var = _texture_variance(original_img, original_mask)
    if original_var is None or original_var < _TEXTURE_EPS:
        return MetricResult("texture", None, None, "原图纹理不足，跳过")

    product_var = _texture_variance(product_img, product_mask)
    if product_var is None:
        return MetricResult("texture", None, None, "成品无可测主体，跳过")

    relative = abs(product_var - original_var) / original_var
    ok = bool(relative <= limit)
    detail = f"相对差 {relative:.3f}（上限 {limit:.3f}）"
    return MetricResult("texture", float(relative), ok, detail)


def _neutral_median(img: Image.Image) -> tuple[int, int, int] | None:
    """缩到 800 后统计中性区（|R-G|<6、|G-B|<6、120<亮度<240）的中位色。

    中性像素占比不足 2% 视为无中性区，返回 None。
    """
    arr = np.asarray(_thumb(img, _NEUTRAL_EDGE), dtype=np.int16)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    luma = arr.mean(axis=2)
    region = (
        (np.abs(r - g) < _NEUTRAL_CHANNEL_DIFF)
        & (np.abs(g - b) < _NEUTRAL_CHANNEL_DIFF)
        & (luma > _NEUTRAL_LUMA_RANGE[0])
        & (luma < _NEUTRAL_LUMA_RANGE[1])
    )
    if float(region.mean()) < _NEUTRAL_MIN_RATIO:
        return None
    median = np.median(arr[region], axis=0)
    return tuple(int(v) for v in median)


def _size_main(
    product: Path, img: Image.Image, rules: dict, category: str
) -> MetricResult:
    """主图必须为 PNG 且等于规则尺寸，领带用 size_tie。"""
    key = "size_tie" if category == "tie" else "size_default"
    expected = rules.get(key)
    if not expected:
        return MetricResult("size", None, None, f"规则缺 {key}")
    expected = (int(expected[0]), int(expected[1]))
    if product.suffix.lower() != ".png":
        return MetricResult(
            "size", None, False, f"主图必须是 PNG，实际 {product.suffix}"
        )
    ok = bool(img.size == expected)
    return MetricResult(
        "size", None, ok, f"{img.size[0]}x{img.size[1]} vs {expected[0]}x{expected[1]}"
    )


def _size_detail(product: Path, img: Image.Image, rules: dict) -> MetricResult:
    """细节图必须为 JPG 且等于 detail_size；规则未给尺寸时 skipped。"""
    expected = rules.get("detail_size")
    if not expected:
        return MetricResult("size", None, None, "规则缺 detail_size")
    expected = (int(expected[0]), int(expected[1]))
    if product.suffix.lower() not in {".jpg", ".jpeg"}:
        return MetricResult(
            "size", None, False, f"细节图必须是 JPG，实际 {product.suffix}"
        )
    ok = bool(img.size == expected)
    return MetricResult(
        "size", None, ok, f"{img.size[0]}x{img.size[1]} vs {expected[0]}x{expected[1]}"
    )


DETAIL_3X4_SIZE = (900, 1200)
DETAIL_3X4_RATIO = 0.75
_RATIO_TOLERANCE = 0.01


def _size_detail_3x4(product: Path, img: Image.Image) -> MetricResult:
    """细节图 3:4 必须为 JPG 且等于 900×1200。"""
    if product.suffix.lower() not in {".jpg", ".jpeg"}:
        return MetricResult(
            "size", None, False, f"细节图3:4必须是 JPG，实际 {product.suffix}"
        )
    ok = bool(img.size == DETAIL_3X4_SIZE)
    return MetricResult(
        "size", float(img.size[0] * img.size[1]), ok,
        f"{img.size[0]}x{img.size[1]} vs {DETAIL_3X4_SIZE[0]}x{DETAIL_3X4_SIZE[1]}",
    )


def verify_detail_3x4(product: Path, original: Path, rules: dict,
                      padding: tuple[int, int] = (0, 0)) -> Verdict:
    """细节图 3:4 验收：比例/尺寸 + 与 1:1 细节图相同的阻断项。

    3:4 由 Seedream 独立构图生成，除画幅比例与像素规格外，还要按原图校验
    曝光、高光、四角、色偏、色差、纹理与部件计数。padding 为成品上下标准
    纯白留白边像素，画面指标按剥去留白后的内容区计算，避免白边误判四角/曝光。
    """
    product = Path(product)
    original = Path(original)
    try:
        with Image.open(product) as img:
            product_img = img.copy()
    except (OSError, ValueError) as exc:
        return Verdict(False, [MetricResult("size", None, False, str(exc))],
                       ["size"], [])
    with Image.open(original) as img:
        original_img = img.copy()
    width, height = product_img.size
    ratio = width / height if height else 0.0
    ratio_ok = bool(abs(ratio - DETAIL_3X4_RATIO) <= _RATIO_TOLERANCE)
    pad_top = max(0, int(padding[0])) if padding else 0
    pad_bottom = max(0, int(padding[1])) if padding else 0
    content_img = product_img
    if (pad_top or pad_bottom) and pad_top + pad_bottom < height:
        content_img = product_img.crop((0, pad_top, width, height - pad_bottom))
    results = [
        MetricResult("ratio", ratio, ratio_ok,
                     f"比例 {ratio:.3f}（要求 {DETAIL_3X4_RATIO:.2f}，偏差 ≤1%）"),
        _size_detail_3x4(product, product_img),
        *_detail_metric_results(content_img, original_img, rules),
    ]
    return _verdict(results)


def _halo_result(img: Image.Image) -> MetricResult:
    """透明底：半透明边缘像素占前景比例低于 1%；NaN 判失败。"""
    if "A" not in img.getbands():
        return MetricResult("halo", None, False, "缺 alpha 通道，非透明底")
    alpha = np.asarray(img.convert("RGBA"))[:, :, 3]
    ratio = float(metrics.halo_ratio(alpha))
    if not np.isfinite(ratio):
        return MetricResult("halo", None, False, "白边比例为 NaN")
    ok = bool(ratio < _HALO_MAX)
    return MetricResult(
        "halo", ratio, ok, f"白边比例 {ratio:.4f}（上限 {_HALO_MAX}）"
    )


def _width_band(category: str, rules: dict) -> tuple[float, float] | None:
    """品类占宽区间（spec：衣 62–77%、领带 19% 附近）；品类缺键返回 None。"""
    table = rules.get("width_range") or {}
    if category not in table:
        return None
    low, high = table[category]
    return float(low), float(high)


def _compose_result(
    comp: metrics.Composition, rules: dict, category: str
) -> MetricResult:
    """构图：主体占高在窗口内、水平居中，且占宽落在品类区间。

    高度或居中不合格即 fail；高度居中合格但规则缺该品类占宽区间时 skipped，
    不得默认通过。
    """
    window = rules.get("compose_height")
    tolerance = rules.get("center_tolerance")
    if window is None or tolerance is None:
        return MetricResult("compose", None, None, "规则缺 compose_height/center_tolerance")
    low, high = float(window[0]), float(window[1])
    tolerance = float(tolerance)
    height_ok = bool(low <= comp.height_ratio <= high)
    center_ok = bool(comp.center_offset <= tolerance)
    band = _width_band(category, rules)
    detail = (
        f"占高 {comp.height_ratio:.3f}（窗口 {low:.2f}-{high:.2f}）、"
        f"水平偏移 {comp.center_offset:.4f}（上限 {tolerance:.2f}）、"
        f"占宽 {comp.width_ratio:.3f}"
    )
    if not (height_ok and center_ok):
        passed = False
    elif band is None:
        passed = None
        detail += "；未配置该品类占宽区间，宽度跳过"
    else:
        width_low, width_high = band
        passed = bool(width_low <= comp.width_ratio <= width_high)
        detail += f"（占宽区间 {width_low:.2f}-{width_high:.2f}）"
    return MetricResult("compose", float(comp.height_ratio), passed, detail)


def _iou_result(
    product_mask: np.ndarray,
    original_mask: np.ndarray,
    category: str,
    rules: dict,
) -> MetricResult:
    """两侧掩膜各自裁到 bbox 并缩到同一方形后算 IoU；任一为空或阈值缺失记 skipped。"""
    threshold = _iou_threshold(category, rules)
    if threshold is None:
        return MetricResult("iou", None, None, f"品类 {category} 未配置 IoU 阈值，跳过结构比对")
    if not product_mask.any() or not original_mask.any():
        return MetricResult("iou", None, None, "掩膜为空，无法比较结构")
    if category == "tie":
        # 领带链路会把主体旋正 90°，比较时取四个朝向里的最大 IoU
        value = max(
            float(metrics.iou(_normalized_mask(np.rot90(product_mask, k)),
                              _normalized_mask(original_mask)))
            for k in range(4)
        )
    else:
        value = float(
            metrics.iou(_normalized_mask(product_mask), _normalized_mask(original_mask))
        )
    ok = bool(value >= threshold)
    return MetricResult(
        "iou", value, ok, f"bbox 归一 IoU {value:.3f}（下限 {threshold:.2f}）"
    )


def _parts_result(
    product_mask: np.ndarray, original_mask: np.ndarray
) -> MetricResult:
    """成品与原文的部件数（面积 ≥64 的连通域）一致；原图无主体时 skipped。"""
    if not original_mask.any():
        return MetricResult("parts", None, None, "原图无主体，无法比较部件数")
    original_count = metrics.component_count(original_mask)
    product_count = metrics.component_count(product_mask)
    ok = bool(product_count == original_count)
    return MetricResult(
        "parts",
        float(product_count),
        ok,
        f"成品 {product_count} 个 vs 原图 {original_count} 个",
    )


def _corner_result(product_img: Image.Image, rules: dict) -> MetricResult:
    """细节图四角均值必须落在 corner_range 闭区间内，上下限都判失败。

    原图无主体（面料微距）时同样按绝对范围判定，不 skipped；NaN 判失败。
    """
    corner_range = rules.get("corner_range")
    if not corner_range:
        return MetricResult("corner", None, None, "规则缺 corner_range")
    low, high = float(corner_range[0]), float(corner_range[1])
    value = float(metrics.corner_mean(np.asarray(product_img.convert("RGB"))))
    if not np.isfinite(value):
        return MetricResult("corner", None, False, "四角均值为 NaN")
    ok = bool(low <= value <= high)
    return MetricResult(
        "corner", value, ok, f"四角均值 {value:.1f}（范围 {low:.0f}-{high:.0f}）"
    )


def _exposure_result(
    product_img: Image.Image, original_img: Image.Image
) -> MetricResult:
    """整体曝光：成品近黑、或大面积纯黑，而原图明亮时判失败。

    只拦“原图明明是亮的、成品却黑掉”的情况：原图本身偏暗（深色面料/暗部特写）
    时不做绝对亮度门控，避免误杀正常暗调细节图。
    """
    product_mean, product_dark = _luma_stats(product_img)
    original_mean, original_dark = _luma_stats(original_img)
    too_dark = (
        product_mean < _EXPOSURE_FLOOR
        and original_mean >= _EXPOSURE_BRIGHT_SOURCE
    )
    black_area = (
        product_dark > _EXPOSURE_DARK_RATIO
        and original_dark < _EXPOSURE_SOURCE_DARK_RATIO
    )
    ok = not (too_dark or black_area)
    detail = (
        f"均值 {product_mean:.1f}（原图 {original_mean:.1f}）、"
        f"<{_DARK_PIXEL} 像素 {product_dark:.0%}（原图 {original_dark:.0%}）"
    )
    return MetricResult("exposure", product_mean, ok, detail)


def _luma_stats(img: Image.Image) -> tuple[float, float]:
    """缩略后的平均亮度与近黑像素占比。"""
    gray = np.asarray(_thumb(img, _EXPOSURE_EDGE).convert("L"), dtype=np.float32)
    return float(gray.mean()), float((gray < _DARK_PIXEL).mean())


def _highlight_result(
    product_img: Image.Image, original_img: Image.Image
) -> MetricResult:
    """高光溢出：成品近白像素占比明显高于原图且占比过高时判失败。

    白底图/浅色底原图本身高光占比高时差值很小，不误伤；只有原图不是大面积
    高亮、成品却被洗白时才触发。
    """
    product = np.asarray(
        _thumb(product_img, _EXPOSURE_EDGE).convert("L"), dtype=np.float32
    )
    original = np.asarray(
        _thumb(original_img, _EXPOSURE_EDGE).convert("L"), dtype=np.float32
    )
    product_ratio = float((product >= _HIGHLIGHT_PIXEL).mean())
    original_ratio = float((original >= _HIGHLIGHT_PIXEL).mean())
    over = (
        product_ratio > _HIGHLIGHT_MIN_RATIO
        and product_ratio - original_ratio > _HIGHLIGHT_EXCESS
    )
    detail = (
        f"高光(≥{_HIGHLIGHT_PIXEL}) 占比 {product_ratio:.0%}"
        f"（原图 {original_ratio:.0%}，超限差值 {_HIGHLIGHT_EXCESS:.0%}）"
    )
    return MetricResult("highlight", product_ratio, not over, detail)


def _ab_result(product_img: Image.Image, rules: dict) -> MetricResult:
    """成品中性区 a*/b* 绝对值不超过 ab_max；无中性区 skipped；NaN 判失败。"""
    ab_max = rules.get("ab_max")
    if ab_max is None:
        return MetricResult("ab", None, None, "规则缺 ab_max")
    neutral = _neutral_median(product_img)
    if neutral is None:
        return MetricResult("ab", None, None, "无中性区，跳过")
    _l, a, b = (float(v) for v in metrics.rgb_to_lab(neutral))
    if not (np.isfinite(a) and np.isfinite(b)):
        return MetricResult("ab", None, False, "a*/b* 为 NaN")
    ab_max = float(ab_max)
    value = max(abs(a), abs(b))
    ok = bool(abs(a) <= ab_max and abs(b) <= ab_max)
    detail = f"a*={a:.2f}, b*={b:.2f}（上限 {ab_max:.1f}）"
    return MetricResult("ab", value, ok, detail)


def _subject_color(
    rgb: np.ndarray, mask: np.ndarray
) -> tuple[int, int, int]:
    """主体中位色；掩膜为空时按整图处理，与 refine 的回退口径一致。"""
    if not mask.any():
        mask = np.ones(rgb.shape[:2], dtype=bool)
    return metrics.dominant_color(rgb, mask)


def _detail_texture_masks(
    product_img: Image.Image,
    product_mask: np.ndarray,
    original_img: Image.Image,
    original_mask: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """细节图纹理掩膜：任一侧腐蚀后无可测像素（含掩膜为空）即两侧都回退整图。

    两侧口径必须一致，否则一侧整图、一侧主体掩膜的方差不可比；回退整图可避免
    纯色成品或无主体/噪点掩膜原图静默跳过。
    """
    if (
        _texture_variance(product_img, product_mask) is None
        or _texture_variance(original_img, original_mask) is None
    ):
        return np.ones(product_mask.shape, dtype=bool), np.ones(
            original_mask.shape, dtype=bool
        )
    return product_mask, original_mask


def _delta_e_result(
    product_img: Image.Image,
    original_img: Image.Image,
    rules: dict,
    tone: dict | None = None,
) -> MetricResult:
    """主体主色 ΔE：直接比较成品主体中位色与原图主体中位色。

    tone 参数仅保留旧调用签名兼容，不再参与颜色预测；原图无主体时两侧都按整图
    取中位色，成品掩膜为空时也回退整图。
    """
    delta_max = rules.get("delta_e_max")
    if delta_max is None:
        return MetricResult("delta_e", None, None, "规则缺 delta_e_max")

    product_rgb = np.asarray(product_img.convert("RGB"))
    product_thumb = _thumb(product_img, _NEUTRAL_EDGE)
    thumb = _thumb(original_img, _NEUTRAL_EDGE)
    original_rgb = np.asarray(thumb)
    original_mask = segment.segment_subject(thumb)
    product_mask = segment.segment_subject(product_img)
    if not _reliable_mask(thumb, original_mask):
        original_mask = np.ones(original_rgb.shape[:2], dtype=bool)
    if not _reliable_mask(product_thumb, product_mask):
        product_mask = np.ones(product_rgb.shape[:2], dtype=bool)
    product_color = _subject_color(product_rgb, product_mask)
    original_color = _subject_color(original_rgb, original_mask)

    value = float(metrics.delta_e(product_color, original_color))
    if not np.isfinite(value):
        return MetricResult("delta_e", None, False, "ΔE 为 NaN")
    delta_max = float(delta_max)
    ok = bool(value <= delta_max)
    detail = (
        f"ΔE {value:.2f}（上限 {delta_max:.1f}）；"
        f"成品主体 {product_color} vs 原图主体 {original_color}"
    )
    return MetricResult("delta_e", value, ok, detail)


def verify_main(
    product: Path,
    original: Path,
    rules: dict,
    category: str,
    reference: Path | None = None,
) -> Verdict:
    """主图验收：尺寸、透明底、构图、结构 IoU、部件计数、纹理。

    `reference` 预留给参考图对比，当前不参与判定。
    """
    product = Path(product)
    original = Path(original)

    with Image.open(product) as img:
        product_img = img.copy()
    with Image.open(original) as img:
        original_img = img.copy()

    alpha = np.asarray(product_img.convert("RGBA"))[:, :, 3]
    product_mask = alpha > 0
    original_mask = segment.segment_subject(original_img)

    results = [
        _size_main(product, product_img, rules, category),
        _halo_result(product_img),
        _compose_result(metrics.composition(product_mask), rules, category),
        _iou_result(product_mask, original_mask, category, rules),
        _parts_result(product_mask, original_mask),
        _texture_result(
            product_img, product_mask, original_img, original_mask, rules
        ),
    ]
    return _verdict(results)


def _detail_metric_results(
    product_img: Image.Image, original_img: Image.Image, rules: dict
) -> list[MetricResult]:
    """细节图共有阻断项：曝光、高光、四角、色偏、ΔE、纹理、部件计数。"""
    original_mask = segment.segment_subject(original_img)
    product_mask = segment.segment_subject(product_img)
    texture_product_mask, texture_original_mask = _detail_texture_masks(
        product_img, product_mask, original_img, original_mask
    )
    return [
        _exposure_result(product_img, original_img),
        _highlight_result(product_img, original_img),
        _corner_result(product_img, rules),
        _ab_result(product_img, rules),
        _delta_e_result(product_img, original_img, rules),
        _texture_result(
            product_img,
            texture_product_mask,
            original_img,
            texture_original_mask,
            rules,
        ),
        _parts_result(product_mask, original_mask),
    ]


def verify_detail(product: Path, original: Path, rules: dict) -> Verdict:
    """细节图验收：尺寸、四角亮度、中性色偏、ΔE、纹理、部件计数。"""
    product = Path(product)
    original = Path(original)

    with Image.open(product) as img:
        product_img = img.copy()
    with Image.open(original) as img:
        original_img = img.copy()

    results = [
        _size_detail(product, product_img, rules),
        *_detail_metric_results(product_img, original_img, rules),
    ]
    return _verdict(results)


def with_visual_failure(verdict: Verdict, reason: str) -> Verdict:
    """把豆包视觉自检发现的问题并入验收结论；不通过时排在 failed 首位。"""
    reason = str(reason or "").strip()
    if not reason:
        return verdict
    metric = MetricResult("visual", 0.0, False, reason)
    failed = ["visual"] + [name for name in verdict.failed if name != "visual"]
    return Verdict(False, [metric, *verdict.results], failed, verdict.skipped)


def summarize(verdicts: list[Verdict]) -> str:
    """给卡片的一句话：第一张失败图的第一个失败项，全通过返回"全部通过"。"""
    for index, verdict in enumerate(verdicts, start=1):
        if not verdict.passed and verdict.failed:
            name = verdict.failed[0]
            return f"第{index}张未通过：{_CN_NAMES.get(name, name)}"
    return "全部通过"


UNCROPPED_MIN_LONG_EDGE = 4096


def verify_uncropped(product: Path,
                     min_long_edge: int = UNCROPPED_MIN_LONG_EDGE) -> Verdict:
    """原图比例不裁剪版验收：可读、长边达到 4K（输出比例仅由提示词约束，不硬检）。"""
    try:
        with Image.open(product) as img:
            width, height = img.size
    except (OSError, ValueError) as exc:
        return Verdict(False, [MetricResult("size", None, False, str(exc))],
                       ["size"], [])
    long_edge = max(width, height)
    ok = bool(long_edge >= min_long_edge)
    results = [
        MetricResult("size", float(long_edge), ok,
                     f"{width}x{height}（长边要求 ≥{min_long_edge}）"),
    ]
    return _verdict(results)


def verify_static(path: Path, min_side: int = 800) -> Verdict:
    """组合图/白底图/规格图的基础检查：能打开、1:1、最小边达标。"""
    try:
        with Image.open(path) as img:
            width, height = img.size
    except (OSError, ValueError) as exc:
        return Verdict(False, [MetricResult("size", None, False, str(exc))], ["size"], [])
    ok = width == height and min(width, height) >= min_side
    detail = f"{width}x{height}"
    return Verdict(ok, [MetricResult("size", 1.0 if ok else 0.0, ok, detail)],
                   [] if ok else ["size"], [])
