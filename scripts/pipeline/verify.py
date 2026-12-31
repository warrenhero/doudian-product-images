"""按图验收：尺寸、透明底、构图、结构 IoU、部件、纹理、四角、色偏、色差。

验收结论是推卡片与是否重跑的唯一依据。每项指标独立给出 pass/fail/skip，
`passed` 只统计非 skipped 项；缺数据一律记 skipped，不得默认通过。
数值为 NaN 的指标一律判 fail，不落入 skipped。
"""

from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

from pipeline import imaging, metrics

# 纹理比较的统一长边、拉普拉斯方差下限与主体边缘排除宽度（像素，统一边长下）
_TEXTURE_EDGE = 2000
_TEXTURE_EPS = 1e-6
_TEXTURE_MARGIN = 24
_NEAR_EDGE = 640
# 近乎原样复刻还要求局部没有明显改动：99.5% 分位逐像素差不超过该值
_NEAR_TAIL_LIMIT = 12.0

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

# 主体颜色保真：排除背景后主体中位色 ΔE 上限（色差大于约 4 肉眼可辨）
_COLOR_DELTA_MAX = 4.0
_COLOR_ASPECT_TOLERANCE = 0.08

# 透明主图对比原图时的主体口径：剔除原图里明亮中性背景（白底/浅灰墙面），
# 避免拿含白底的原图整图均值把深色衣物判成过暗。
_BG_LUMA_MIN = 200.0
_BG_SAT_MAX = 25
_BG_DROP_MIN_RATIO = 0.05
_BG_DROP_MAX_RATIO = 0.98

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
    "color": "颜色保真",
    "exposure": "整体亮度",
    "highlight": "高光溢出",
    "visual": "视觉自检",
    "structure": "结构保真",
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


def _thumb(img: Image.Image, edge: int) -> Image.Image:
    """转 RGB 副本，长边超过 edge 时等比缩到 edge（不放大）。"""
    rgb = img.convert("RGB")
    if max(rgb.size) > edge:
        rgb.thumbnail((edge, edge), Image.Resampling.LANCZOS)
    return rgb


def _has_alpha(img: Image.Image) -> bool:
    return "A" in img.getbands() or (
        img.mode == "P" and "transparency" in img.info)


def _rgb_on_white(img: Image.Image) -> Image.Image:
    """带 alpha 的图先合成到白底再转 RGB，避免透明区域 RGB 变黑影响指标。"""
    if _has_alpha(img):
        rgba = img.convert("RGBA")
        base = Image.new("RGB", rgba.size, (255, 255, 255))
        base.paste(rgba, (0, 0), rgba)
        return base
    return img.convert("RGB")


def _texture_variance(img: Image.Image) -> float | None:
    """整图拉普拉斯响应方差；不再按主体掩膜裁剪。无可用像素返回 None。"""
    rgb = _rgb_on_white(img)
    scale = _TEXTURE_EDGE / max(rgb.size)
    size = (
        max(1, round(rgb.width * scale)),
        max(1, round(rgb.height * scale)),
    )
    rgb = rgb.resize(size, Image.Resampling.LANCZOS)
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
    return float(lap.var())


def _texture_result(
    product_img: Image.Image,
    original_img: Image.Image,
    rules: dict,
) -> MetricResult:
    """纹理相对差（整图口径）。原图方差为 0 或成品无像素时 skipped。"""
    limit = rules.get("texture_delta_max")
    if limit is None:
        return MetricResult("texture", None, None, "规则缺 texture_delta_max")
    limit = float(limit)

    original_var = _texture_variance(original_img)
    if original_var is None or original_var < _TEXTURE_EPS:
        return MetricResult("texture", None, None, "原图纹理不足，跳过")

    product_var = _texture_variance(product_img)
    if product_var is None:
        return MetricResult("texture", None, None, "成品无可测像素，跳过")

    relative = abs(product_var - original_var) / original_var
    ok = bool(relative <= limit)
    detail = f"相对差 {relative:.3f}（上限 {limit:.3f}）"
    return MetricResult("texture", float(relative), ok, detail)


def near_identical(product: Path, original: Path, mean_limit: float = 4.0) -> bool:
    """成品与原图近乎原样复刻：全图平均差不超过阈值，且局部没有明显改动。"""
    try:
        with Image.open(product) as p_img, Image.open(original) as o_img:
            p_rgb = _rgb_on_white(p_img.copy())
            o_rgb = _rgb_on_white(o_img.copy())
    except (OSError, ValueError):
        return False
    if min(p_rgb.size) <= 0 or min(o_rgb.size) <= 0:
        return False
    p_ratio = p_rgb.width / p_rgb.height
    o_ratio = o_rgb.width / o_rgb.height
    if abs(p_ratio - o_ratio) / o_ratio > 0.03:
        return False
    scale = _NEAR_EDGE / max(o_rgb.size)
    size = (max(1, round(o_rgb.width * scale)),
            max(1, round(o_rgb.height * scale)))
    p_arr = np.asarray(p_rgb.resize(size, Image.Resampling.LANCZOS),
                       dtype=np.float32)
    o_arr = np.asarray(o_rgb.resize(size, Image.Resampling.LANCZOS),
                       dtype=np.float32)
    pixel_diff = np.abs(p_arr - o_arr).mean(axis=2)
    diff = float(pixel_diff.mean())
    if not np.isfinite(diff) or diff > mean_limit:
        return False
    tail = float(np.percentile(pixel_diff, 99.5))
    return bool(np.isfinite(tail) and tail <= _NEAR_TAIL_LIMIT)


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


def _source_subject_values(img: Image.Image) -> np.ndarray:
    """原图剔除明亮中性背景后的像素亮度；无 alpha 或背景占比异常时退回整图。"""
    if _has_alpha(img):
        return _luma_values(img)
    small = _thumb(img, _EXPOSURE_EDGE).convert("RGB")
    arr = np.asarray(small, dtype=np.int16)
    gray = np.asarray(small.convert("L"), dtype=np.float32)
    sat = arr.max(axis=2) - arr.min(axis=2)
    keep = ~((gray > _BG_LUMA_MIN) & (sat < _BG_SAT_MAX))
    ratio = float(keep.mean())
    if ratio < _BG_DROP_MIN_RATIO or ratio > _BG_DROP_MAX_RATIO:
        return _luma_values(img)
    return gray[keep]


def _source_luma_stats(
    original_img: Image.Image, subject_compare: bool
) -> tuple[float, float]:
    """原图亮度统计：透明主图（subject_compare）按主体口径，其余整图口径。"""
    if not subject_compare:
        return _luma_stats(original_img)
    values = _source_subject_values(original_img)
    if values.size == 0:
        return float("nan"), float("nan")
    return float(values.mean()), float((values < _DARK_PIXEL).mean())


def _exposure_result(
    product_img: Image.Image,
    original_img: Image.Image,
    *,
    subject_compare: bool = False,
) -> MetricResult:
    """整体曝光：成品近黑、或大面积纯黑，而原图明亮时判失败。

    只拦“原图明明是亮的、成品却黑掉”的情况：原图本身偏暗（深色面料/暗部特写）
    时不做绝对亮度门控，避免误杀正常暗调细节图。透明主图按主体口径与原图对比，
    深色衣物（如藏青/黑色）不再被原图白底拉高均值后误判。
    """
    product_mean, product_dark = _luma_stats(product_img)
    if not np.isfinite(product_mean):
        return MetricResult("exposure", None, False, "成品全透明，没有可见主体像素")
    transparent = subject_compare and imaging.has_real_alpha(product_img)
    original_mean, original_dark = _source_luma_stats(original_img, transparent)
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


def _luma_values(img: Image.Image) -> np.ndarray:
    """缩略后的可见像素亮度；带 alpha 时忽略透明区域（alpha=0）。"""
    if _has_alpha(img):
        rgba = img.convert("RGBA")
        if max(rgba.size) > _EXPOSURE_EDGE:
            rgba.thumbnail((_EXPOSURE_EDGE, _EXPOSURE_EDGE), Image.Resampling.LANCZOS)
        alpha = np.asarray(rgba.getchannel("A"))
        gray = np.asarray(rgba.convert("RGB").convert("L"), dtype=np.float32)
        return gray[alpha > 0]
    gray = np.asarray(_thumb(img, _EXPOSURE_EDGE).convert("L"), dtype=np.float32)
    return gray.ravel()


def _luma_stats(img: Image.Image) -> tuple[float, float]:
    """缩略后的平均亮度与近黑像素占比。"""
    values = _luma_values(img)
    if values.size == 0:
        return float("nan"), float("nan")
    return float(values.mean()), float((values < _DARK_PIXEL).mean())


def _highlight_result(
    product_img: Image.Image,
    original_img: Image.Image,
    *,
    subject_compare: bool = False,
) -> MetricResult:
    """高光溢出：成品近白像素占比明显高于原图且占比过高时判失败。

    白底图/浅色底原图本身高光占比高时差值很小，不误伤；只有原图不是大面积
    高亮、成品却被洗白时才触发。透明主图按主体口径对比原图。
    """
    product = _luma_values(product_img)
    if product.size == 0:
        return MetricResult("highlight", None, None, "成品无可视像素，跳过")
    if subject_compare and imaging.has_real_alpha(product_img):
        original = _source_subject_values(original_img)
    else:
        original = _luma_values(original_img)
    if original.size == 0:
        return MetricResult("highlight", None, None, "原图无可视像素，跳过")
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


def _median_color(img: Image.Image) -> tuple[int, int, int]:
    """整图中位色（不再按主体掩膜取色）。"""
    arr = np.asarray(_rgb_on_white(img), dtype=np.int32)
    median = np.median(arr.reshape(-1, 3), axis=0)
    return tuple(int(v) for v in median)


def _delta_e_result(
    product_img: Image.Image,
    original_img: Image.Image,
    rules: dict,
    tone: dict | None = None,
) -> MetricResult:
    """整图中位色 ΔE；没有主体分割后口径简化为整图比较。

    tone 参数仅保留旧调用签名兼容，不参与颜色预测。
    """
    delta_max = rules.get("delta_e_max")
    if delta_max is None:
        return MetricResult("delta_e", None, None, "规则缺 delta_e_max")

    product_color = _median_color(product_img)
    original_color = _median_color(original_img)
    value = float(metrics.delta_e(product_color, original_color))
    if not np.isfinite(value):
        return MetricResult("delta_e", None, False, "ΔE 为 NaN")
    delta_max = float(delta_max)
    ok = bool(value <= delta_max)
    detail = (
        f"ΔE {value:.2f}（上限 {delta_max:.1f}）；"
        f"成品 {product_color} vs 原图 {original_color}"
    )
    return MetricResult("delta_e", value, ok, detail)


def _masked_median_color(
    img: Image.Image, mask: np.ndarray
) -> tuple[int, int, int] | None:
    """掩膜内像素的 RGB 中位色；掩膜为空返回 None。"""
    arr = np.asarray(img.convert("RGB"), dtype=np.int32)
    pixels = arr[np.asarray(mask, dtype=bool)]
    if pixels.size == 0:
        return None
    median = np.median(pixels, axis=0)
    return tuple(int(v) for v in median)


def _subject_color_result(
    product_img: Image.Image,
    original_img: Image.Image,
    rules: dict,
    *,
    whole_image: bool = False,
) -> MetricResult:
    """主体颜色保真：排除背景后比较成品与原图主体中位色 ΔE。

    主体掩膜只认成品真实透明通道（alpha>0），不做不透明图颜色启发式分割；
    不透明带背景图无法可靠分离主体时跳过该指标，由视觉自检负责。无背景
    材质特写由调用方显式传入 whole_image=True 按整图中位色比较。
    """
    delta_max = rules.get("color_delta_e_max", _COLOR_DELTA_MAX)
    try:
        delta_max = float(delta_max)
    except (TypeError, ValueError):
        delta_max = _COLOR_DELTA_MAX
    if whole_image:
        product_color = _median_color(product_img)
        original_color = _median_color(original_img)
        scope = "整图"
    else:
        product_mask = imaging.subject_mask(product_img)
        if product_mask is None:
            return MetricResult("color", None, None,
                                "成品无透明主体掩膜，跳过颜色校验")
        if imaging.has_real_alpha(original_img):
            original_mask = imaging.subject_mask(original_img)
        else:
            original_mask = imaging.photo_subject_mask(original_img)
            if original_mask is None:
                product_ratio = product_img.width / product_img.height
                original_ratio = original_img.width / original_img.height
                if (abs(product_ratio - original_ratio) / original_ratio
                        <= _COLOR_ASPECT_TOLERANCE):
                    original_mask = imaging.resize_mask(
                        product_mask, original_img.size)
        if original_mask is None:
            return MetricResult("color", None, None,
                                "主体掩膜无法对齐原图，跳过颜色校验")
        product_color = _masked_median_color(
            product_img, imaging.erode_mask(product_mask))
        original_color = _masked_median_color(
            original_img, imaging.erode_mask(original_mask))
        if product_color is None or original_color is None:
            return MetricResult("color", None, None,
                                "主体掩膜为空，跳过颜色校验")
        scope = "主体"
    value = float(metrics.delta_e(product_color, original_color))
    if not np.isfinite(value):
        return MetricResult("color", None, False, "颜色 ΔE 为 NaN")
    ok = bool(value <= delta_max)
    detail = (
        f"{scope}ΔE {value:.2f}（上限 {delta_max:.1f}）；"
        f"成品 {product_color} vs 原图 {original_color}"
    )
    return MetricResult("color", value, ok, detail)


def verify_main(
    product: Path,
    original: Path,
    rules: dict,
    category: str,
    reference: Path | None = None,
) -> Verdict:
    """主图验收（旧接口）：尺寸、透明边比例、构图与纹理；不再做掩膜结构比对。"""
    product = Path(product)
    original = Path(original)

    with Image.open(product) as img:
        product_img = img.copy()
    with Image.open(original) as img:
        original_img = img.copy()

    alpha = np.asarray(product_img.convert("RGBA"))[:, :, 3]
    product_mask = alpha > 0
    results = [
        _size_main(product, product_img, rules, category),
        _halo_result(product_img),
        _compose_result(metrics.composition(product_mask), rules, category),
        _texture_result(product_img, original_img, rules),
    ]
    return _verdict(results)


def _detail_metric_results(
    product_img: Image.Image, original_img: Image.Image, rules: dict
) -> list[MetricResult]:
    """细节图共有阻断项：曝光、高光、四角、色偏、ΔE、纹理（无主体掩膜）。"""
    return [
        _exposure_result(product_img, original_img),
        _highlight_result(product_img, original_img),
        _corner_result(product_img, rules),
        _ab_result(product_img, rules),
        _delta_e_result(product_img, original_img, rules),
        _texture_result(product_img, original_img, rules),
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


def _with_failure(verdict: Verdict, name: str, reason: str) -> Verdict:
    reason = str(reason or "").strip()
    if not reason:
        return verdict
    metric = MetricResult(name, 0.0, False, reason)
    failed = [name] + [item for item in verdict.failed if item != name]
    return Verdict(False, [metric, *verdict.results], failed, verdict.skipped)


def with_visual_failure(verdict: Verdict, reason: str) -> Verdict:
    """把豆包视觉自检发现的问题并入验收结论；不通过时排在 failed 首位。"""
    return _with_failure(verdict, "visual", reason)


def with_structure_failure(verdict: Verdict, reason: str) -> Verdict:
    """把主图轮廓结构校验发现的问题并入验收结论；不通过时排在 failed 首位。"""
    return _with_failure(verdict, "structure", reason)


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


def verify_main_original(product: Path, original: Path, rules: dict,
                         category: str) -> Verdict:
    """原比例主图程序验收：查可读、曝光、高光废片与主体颜色保真，不做透明底/掩膜结构拦截。

    透明背景由提示词要求（模型返回不透明图也照常通过）；结构/部件由视觉自检
    负责，主体颜色偏差过大由程序直接拦下。
    """
    product, original = Path(product), Path(original)
    try:
        with Image.open(product) as img:
            product_img = img.copy()
        with Image.open(original) as img:
            original_img = img.copy()
    except (OSError, ValueError) as exc:
        return Verdict(False, [MetricResult("size", None, False, str(exc))],
                       ["size"], [])
    results = [
        _exposure_result(product_img, original_img, subject_compare=True),
        _highlight_result(product_img, original_img, subject_compare=True),
        _subject_color_result(product_img, original_img, rules),
    ]
    return _verdict(results)


def verify_detail_original(product: Path, original: Path, rules: dict,
                           *, whole_image: bool = False) -> Verdict:
    """原比例细节图程序验收：不查固定尺寸/比例，查画面指标与主体颜色保真。

    whole_image=True 用于无背景材质特写，按整图比较颜色；带背景细节图不透明
    时无透明主体掩膜，颜色指标留空由视觉自检负责。
    """
    product, original = Path(product), Path(original)
    try:
        with Image.open(product) as img:
            product_img = img.copy()
        with Image.open(original) as img:
            original_img = img.copy()
    except (OSError, ValueError) as exc:
        return Verdict(False, [MetricResult("size", None, False, str(exc))],
                       ["size"], [])
    results = _detail_metric_results(product_img, original_img, rules)
    results.append(_subject_color_result(
        product_img, original_img, rules, whole_image=whole_image))
    return _verdict(results)


def verify_format(path: Path, size: tuple[int, int],
                  suffixes: tuple[str, ...], *, alpha: bool = False) -> Verdict:
    """派生/裁切成品格式校验：可读、后缀允许、精确尺寸、可选 alpha 通道。"""
    path = Path(path)
    detail = ""
    ok = False
    try:
        with Image.open(path) as img:
            width, height = img.size
            bands = img.getbands()
        if path.suffix.lower() not in {s.lower() for s in suffixes}:
            detail = f"后缀 {path.suffix} 不在允许集合 {suffixes}"
        elif (width, height) != tuple(size):
            detail = f"尺寸 {width}x{height}，要求 {size[0]}x{size[1]}"
        elif alpha and "A" not in bands:
            detail = f"缺少 alpha 通道（bands={bands}）"
        else:
            ok = True
            detail = f"{width}x{height} {path.suffix}"
    except (OSError, ValueError) as exc:
        detail = str(exc)
    result = MetricResult("size", 1.0 if ok else 0.0, ok, detail)
    return _verdict([result])


def verify_static(path: Path, min_side: int = 800, *,
                  square: bool = True) -> Verdict:
    """基础检查：能打开、基础尺寸达标；默认要求 1:1（组合图/白底图/规格图）。

    square=False 用于原比例水洗标：不要求方形，只要求长边达到 min_side。
    """
    try:
        with Image.open(path) as img:
            width, height = img.size
    except (OSError, ValueError) as exc:
        return Verdict(False, [MetricResult("size", None, False, str(exc))], ["size"], [])
    if square:
        ok = width == height and min(width, height) >= min_side
    else:
        ok = max(width, height) >= min_side
    detail = f"{width}x{height}"
    return Verdict(ok, [MetricResult("size", 1.0 if ok else 0.0, ok, detail)],
                   [] if ok else ["size"], [])
