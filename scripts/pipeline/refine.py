"""共享图像工具与结果数据结构（单链路生图共用）。

单链路生图在 `single_pass.py`：Seedream 一次生成原比例成品，自检通过后由本地
按裁切框裁出 1:1 / 3:4 并派生白底、规格、组合与水洗标成品；本模块只保留
结果数据结构、颜色锚定、水洗标/白底/规格/组合图落盘与并发配置等共享工具。
"""

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

from pipeline.config import DoubaoConfig
from pipeline.rules import load_rule
from pipeline.select import ColorGroup, Selection

ROOT = Path(__file__).resolve().parents[2]

# 水洗标成品：1:1 白底画布与四周留白（竖向标签也不能被裁掉）
WASH_CANVAS = 1200
WASH_MARGIN = 60

# Seedream 成品颜色锚定：在缩略图上取主体稳健分位数，单通道最大偏移防止过调
_ANCHOR_EDGE = 800
_ANCHOR_MAX_SHIFT = 64.0
_ANCHOR_QUANTILES = (5, 50, 95)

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
    verdicts: list = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _tone_rule(rules: dict) -> dict:
    """取色调规则：优先用传入字典里的 tone / 色调字段，否则读 rules/tone.yaml。"""
    if isinstance(rules.get("tone"), dict):
        return dict(rules["tone"])
    if "brightness_gain" in rules or "contrast_gain" in rules:
        return dict(rules)
    return load_rule("tone", ROOT / "assets" / "rules")


def _anchor_config(tone: dict | None) -> tuple[bool, float]:
    """颜色锚定开关与强度（0–1）；缺省开启、强度 1.0。"""
    tone = tone or {}
    enabled = bool(tone.get("anchor", True))
    try:
        strength = float(tone.get("anchor_strength", 1.0))
    except (TypeError, ValueError):
        strength = 1.0
    return enabled, min(max(strength, 0.0), 1.0)


def _has_alpha(img: Image.Image) -> bool:
    """图片是否带真实透明通道信息（含调色板透明）。"""
    return "A" in img.getbands() or (
        img.mode == "P" and "transparency" in img.info)


def _alpha_mask(img: Image.Image) -> np.ndarray | None:
    """仅从真实透明通道取主体掩膜；全不透明或掩膜为空返回 None。"""
    if not _has_alpha(img):
        return None
    rgba = img.convert("RGBA")
    alpha = np.asarray(rgba)[:, :, 3]
    if int(alpha.min()) >= 250:
        return None
    mask = alpha > 0
    return mask if mask.any() else None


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
    """读取参考图并缩到分析边长；带 alpha 的图保留透明通道，否则转 RGB。"""
    if isinstance(reference, Image.Image):
        small = (reference.convert("RGBA") if _has_alpha(reference)
                 else reference.convert("RGB"))
        small.thumbnail((_ANCHOR_EDGE, _ANCHOR_EDGE), Image.Resampling.LANCZOS)
        return small.copy()
    path = Path(reference)
    if not path.is_file():
        return None
    try:
        with Image.open(path) as raw:
            transparent = _has_alpha(raw)
            # JPEG draft 先按 1/2、1/4… 解码，避免为 800px 统计把 6000×4000 整图读进内存
            if not transparent:
                raw.draft("RGB", (_ANCHOR_EDGE, _ANCHOR_EDGE))
            img = ImageOps.exif_transpose(raw)
            img.thumbnail((_ANCHOR_EDGE, _ANCHOR_EDGE), Image.Resampling.LANCZOS)
            return (img.convert("RGBA") if transparent else img.convert("RGB")).copy()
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
    """把 Seedream 成品颜色锚定到参考原图：校正主体偏色与明暗。

    subject_only=True 时只使用图片自身的真实透明通道（alpha>0）作为主体掩膜，
    任一侧没有透明通道（或全不透明）时原样返回，不再做颜色分割；subject_only=False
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
        ref_mask = _alpha_mask(ref_small)
        prod_mask_full = _alpha_mask(product_img)
        if ref_mask is None or prod_mask_full is None:
            return product_img
        prod_mask_small = _resize_mask(prod_mask_full, prod_small.size)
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
    if _has_alpha(product_img):
        alpha = np.asarray(product_img.convert("RGBA"))[:, :, 3]
        return Image.fromarray(np.dstack([out, alpha]))
    return Image.fromarray(out)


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
