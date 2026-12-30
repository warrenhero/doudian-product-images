"""主图结构校验与局部修补。

结构校验：按原图主体占画面比例归一化后对比原图与成品的外轮廓（长宽比、
相对衣宽、相对衣高），偏差过大时提示需要修补的区域（帽子/领口、袖子/两侧）；
主体整体等比放大/缩小不再误判为版型失真。原图背景无法可靠分割时跳过校验，
由视觉自检负责。

局部修补：把待修正区域从成品裁出作为参考图、原图同位置裁出作为结构依据，
调用一次 Seedream 重绘该局部，再羽化合成回成品，避免整图重抽导致版型漂移。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from pipeline import imaging

_EDGE = 384
_BORDER_RATIO = 0.04
_LAB_DELTA = 20.0
_KMEANS_K = 5
_MIN_FG_RATIO = 0.04
_MAX_FG_RATIO = 0.85
_ASPECT_TOL = 0.12
_SIZE_TOL = 0.15

_REGION_BOXES = {
    "top": (0.18, 0.0, 0.82, 0.42),
    "sides": (0.02, 0.14, 0.98, 0.90),
}
# 只对衣领/肩线等小范围区域做局部修补；sides 占画面 96%×76% 接近整图，
# 模型会重新生成整件居中衣物，贴回后拼接错位，禁止使用。
_REPAIRABLE_REGIONS = frozenset({"top"})
_ALIGN_CENTER_TOL = 0.04
_ALIGN_SIZE_TOL = 0.08
_ALIGN_EDGE_PX = 2
_ALIGN_EDGE_ON = 0.01
_LIGHT_SUBJECT_MIN = 200
_REGION_LABELS = {
    "top": "帽子/领口区域",
    "sides": "袖子与衣身两侧区域",
}
_REGION_KEYWORDS = {
    "top": ("帽", "兜帽", "帽檐", "帽型", "领口", "领型", "内衬", "网眼"),
    "sides": ("袖", "外展", "外撇", "变宽", "偏宽", "变矮", "撑宽", "版型",
              "长宽比例", "比例", "偏窄", "偏长", "肩宽", "衣身", "轮廓",
              "下摆", "衣长"),
}
_FEATHER_RATIO = 0.06
_FEATHER_MAX = 24


@dataclass(frozen=True)
class StructureResult:
    """主图结构校验结论；checked=False 表示原图/成品无法可靠分割，跳过。"""

    checked: bool
    passed: bool
    detail: str = ""
    regions: tuple[str, ...] = ()


def _largest_component(mask: np.ndarray) -> np.ndarray | None:
    count, labels, stats, _ = cv2.connectedComponentsWithStats(
        mask.astype(np.uint8), connectivity=8)
    if count <= 1:
        return None
    index = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    return labels == index


def _fill_holes(mask: np.ndarray) -> np.ndarray:
    """填充不与图像边界连通的内部空洞（挂拍投影、镂空等造成的小洞）。"""
    inverse = (~mask).astype(np.uint8)
    count, labels = cv2.connectedComponents(inverse, connectivity=4)
    if count <= 1:
        return mask
    border = set(labels[0].tolist()) | set(labels[-1].tolist()) | \
        set(labels[:, 0].tolist()) | set(labels[:, -1].tolist())
    holes = np.ones_like(mask, dtype=bool)
    for label in border:
        holes &= labels != label
    return mask | holes


def _border_mask(rgb: np.ndarray) -> np.ndarray | None:
    """用四周背景色聚类提取不透明原图的前景主体掩膜。"""
    height, width = rgb.shape[:2]
    if min(height, width) < 20:
        return None
    lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB).astype(np.float32)
    border = max(2, int(min(height, width) * _BORDER_RATIO))
    samples = np.concatenate([
        lab[:border].reshape(-1, 3),
        lab[-border:].reshape(-1, 3),
        lab[:, :border].reshape(-1, 3),
        lab[:, -border:].reshape(-1, 3),
    ])
    if len(samples) < 10:
        return None
    k = min(_KMEANS_K, len(samples))
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 30, 1.0)
    cv2.setRNGSeed(0)
    _, _, centers = cv2.kmeans(samples, k, None, criteria, 3,
                               cv2.KMEANS_PP_CENTERS)
    distance = np.min(
        np.linalg.norm(lab[:, :, None, :] - centers[None, None, :, :], axis=3),
        axis=2)
    mask = (distance > _LAB_DELTA).astype(np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    return mask.astype(bool)


def _mask_from_image(path: Path) -> np.ndarray | None:
    with imaging.open_upright(Path(path)) as img:
        img = img.copy()
    if imaging.has_real_alpha(img):
        rgba = img.convert("RGBA")
        rgba.thumbnail((_EDGE, _EDGE), Image.Resampling.LANCZOS)
        mask = np.asarray(rgba.getchannel("A")) > 0
    else:
        rgb = img.convert("RGB")
        if max(rgb.size) > _EDGE:
            rgb.thumbnail((_EDGE, _EDGE), Image.Resampling.LANCZOS)
        keyed = imaging.key_plain_background(rgb.convert("RGBA"))
        if keyed is not None:
            mask = np.asarray(keyed.getchannel("A")) > 0
        else:
            mask = _border_mask(np.asarray(rgb))
    if mask is None:
        return None
    mask = _largest_component(_fill_holes(mask))
    if mask is None:
        return None
    ratio = float(mask.mean())
    if ratio < _MIN_FG_RATIO or ratio > _MAX_FG_RATIO:
        return None
    height, width = mask.shape
    ys, xs = np.nonzero(mask)
    if (xs.min() == 0 or ys.min() == 0 or xs.max() == width - 1
            or ys.max() == height - 1):
        return None
    return mask


def _measure(mask: np.ndarray) -> dict[str, float]:
    height, width = mask.shape
    ys, xs = np.nonzero(mask)
    box_width = int(xs.max()) - int(xs.min()) + 1
    box_height = int(ys.max()) - int(ys.min()) + 1
    return {
        "aspect": box_width / box_height,
        "width": box_width / width,
        "height": box_height / height,
    }


def check_structure(candidate: Path, original: Path) -> StructureResult:
    """对比原图与成品的整体外轮廓比例；无法可靠分割时返回 checked=False。"""
    candidate_mask = _mask_from_image(Path(candidate))
    original_mask = _mask_from_image(Path(original))
    if candidate_mask is None or original_mask is None:
        return StructureResult(False, True, "轮廓无法可靠分割，跳过结构校验")
    product = _measure(candidate_mask)
    source = _measure(original_mask)
    if source["aspect"] <= 0 or source["width"] <= 0 or source["height"] <= 0:
        return StructureResult(False, True, "原图外轮廓无效，跳过结构校验")
    scale_width = product["width"] / source["width"]
    scale_height = product["height"] / source["height"]
    # 按原图主体占画面比例归一化：以成品/原图主体占画面宽高比的几何平均作为
    # 整体等比缩放倍数，扣除主体整体放大/缩小后再比较形状。
    scale = math.sqrt(scale_width * scale_height)
    aspect_rel = product["aspect"] / source["aspect"] - 1.0
    width_rel = scale_width / scale - 1.0
    height_rel = scale_height / scale - 1.0
    regions: list[str] = []
    # 仅当外形变窄长且实际占画面高度确实增大时才提示 top；
    # 主体等比放大带来的占比增加不触发。
    if aspect_rel < -_ASPECT_TOL and scale_height > 1.0 + _SIZE_TOL:
        regions.append("top")
    if abs(aspect_rel) > _ASPECT_TOL:
        regions.append("sides")
    detail = (
        f"整体轮廓偏差：长宽比 {aspect_rel:+.0%}"
        f"（成品 {product['aspect']:.2f} vs 原图 {source['aspect']:.2f}），"
        f"衣宽 {width_rel:+.0%}，衣高 {height_rel:+.0%}"
        f"（已按原图主体占画面比例归一化，整体缩放 {scale:.2f} 倍）"
    )
    if not regions:
        return StructureResult(True, True, detail)
    detail += "；请按原图还原整体长宽比例与轮廓，不要压窄拉长或撑宽压短"
    return StructureResult(True, False, detail, tuple(regions))


def choose_regions(issues: str, structure: StructureResult | None = None) -> list[str]:
    """根据视觉自检问题或结构校验结论选出待修补区域，按出现顺序去重。"""
    text = str(issues or "")
    found: dict[str, int] = {}
    for region, keywords in _REGION_KEYWORDS.items():
        positions = [text.find(word) for word in keywords if word in text]
        if positions:
            found[region] = min(positions)
    regions = [region for region, _pos in sorted(found.items(),
                                                  key=lambda item: item[1])]
    if not regions and structure is not None and structure.checked \
            and not structure.passed:
        regions = list(structure.regions)
    return regions


def repair_box(region: str, size: tuple[int, int]) -> tuple[int, int, int, int]:
    """把区域名换算成成品像素裁切框 (left, top, right, bottom)。"""
    width, height = size
    left, top, right, bottom = _REGION_BOXES.get(region, _REGION_BOXES["sides"])
    x0 = max(0, min(width - 1, round(left * width)))
    y0 = max(0, min(height - 1, round(top * height)))
    x1 = max(x0 + 1, min(width, round(right * width)))
    y1 = max(y0 + 1, min(height, round(bottom * height)))
    return x0, y0, x1, y1


def build_repair_prompt(region: str, feedback: str = "") -> str:
    """局部修补用 Seedream 提示词：只重绘指定区域并按原图局部还原。"""
    label = _REGION_LABELS.get(region, _REGION_LABELS["sides"])
    prompt = f"""调用 Seedream 图生图（最高像素输出、最高质量档，显式选择 Seedream 5.5）做局部修补，只输出 1 张局部成品；保持参考图原始宽高比、取景范围与主体位置，不裁切、不扩画幅、不加边、不拉伸。

参考图：`in/参考图.jpg`（当前成品的{label}局部裁切，需要修正）。
版型参考：`in/版型参考.jpg`（原图同一位置、同一取景的局部，唯一结构依据）。

## 局部修补要求（最高优先级）

- 只修正 `in/参考图.jpg` 中{label}的错误部分，严格按 `in/版型参考.jpg` 的轮廓、结构、比例、位置、褶皱与表面还原；不得新增原图没有的折线、分片、缝线、帽檐、装饰或部件。
- 除被修正的{label}外，其余内容、颜色、纹理与位置尽量与 `in/参考图.jpg` 保持一致。
- 背景为均匀纯白（#FFFFFF），无阴影、渐变、杂物；不要把背景颜色涂到主体或主体边缘。
- 只调用一次 Seedream 图生图，将最终局部成图保存到当前工作目录 `out/` 下（如 `out/局部修补.png`），确认文件写入后立即返回；禁止调用其他工具或编写运行程序。
"""
    if feedback.strip():
        prompt += f"\n## 本次需要修正的问题\n{feedback.strip()}\n"
    return prompt


def repairable(region: str) -> bool:
    """该区域是否允许局部修补（仅小范围区域，sides 等大面积区域走整图重生成）。"""
    return region in _REPAIRABLE_REGIONS


def _subject_is_light(rgba: Image.Image) -> bool:
    """主体是否接近白色/极浅色：白底白衣服无法靠去白底抠出补丁，局部修补不可用。"""
    arr = np.asarray(rgba)
    opaque = arr[:, :, 3] > 128
    if not opaque.any():
        return False
    rgb = arr[:, :, :3][opaque].astype(np.int16)
    return float(np.median(rgb.min(axis=1))) >= _LIGHT_SUBJECT_MIN


def _clean_original(original: Path) -> Image.Image:
    """把原图主体抠到白底，去掉衣架、背景杂物，作为局部修补的版型参考。"""
    with imaging.open_upright(Path(original)) as img:
        orig = img.convert("RGB").copy()
    mask = _mask_from_image(Path(original))
    if mask is None:
        return orig
    enlarged = Image.fromarray(mask.astype(np.uint8) * 255).resize(
        orig.size, Image.Resampling.BILINEAR)
    keep = np.asarray(enlarged) > 127
    arr = np.asarray(orig).copy()
    arr[~keep] = 255
    return Image.fromarray(arr)


def _foreground_mask(rgb: Image.Image) -> np.ndarray | None:
    """白底参考图中非白色前景掩膜（取最大连通域并填洞）。"""
    arr = np.asarray(rgb.convert("RGB")).astype(np.int16)
    near_white = ((arr.min(axis=2) >= 236)
                  & ((arr.max(axis=2) - arr.min(axis=2)) <= 14))
    mask = ~near_white
    if mask.mean() < 0.005:
        return None
    mask = _largest_component(_fill_holes(mask))
    if mask is None or mask.mean() < 0.005:
        return None
    return mask


def _norm_bbox(mask: np.ndarray) -> tuple[float, float, float, float]:
    height, width = mask.shape
    ys, xs = np.nonzero(mask)
    return (float(xs.min()) / width, float(ys.min()) / height,
            float(xs.max() + 1) / width, float(ys.max() + 1) / height)


def _edge_contacts(mask: np.ndarray) -> dict[str, bool]:
    """裁切框四条边是否被前景压到：原裁切切过衣物时补丁必须同样延伸出边。"""
    px = _ALIGN_EDGE_PX
    bands = {
        "top": mask[:px, :],
        "bottom": mask[-px:, :],
        "left": mask[:, :px],
        "right": mask[:, -px:],
    }
    return {name: float(band.mean()) >= _ALIGN_EDGE_ON
            for name, band in bands.items()}


def _patch_aligned(patch: Image.Image, reference_rgb: Image.Image) -> bool:
    """补丁主体外框是否与输入裁切框的前景外框位置、大小、出边一致。"""
    height, width = reference_rgb.height, reference_rgb.width
    patch_img = patch.convert("RGBA")
    if patch_img.size != (width, height):
        patch_img = patch_img.resize((width, height), Image.Resampling.LANCZOS)
    patch_mask = np.asarray(patch_img.getchannel("A")) > 128
    ref_mask = _foreground_mask(reference_rgb)
    if ref_mask is None or not patch_mask.any():
        return False
    r = _norm_bbox(ref_mask)
    p = _norm_bbox(patch_mask)
    rcx, rcy = (r[0] + r[2]) / 2, (r[1] + r[3]) / 2
    pcx, pcy = (p[0] + p[2]) / 2, (p[1] + p[3]) / 2
    if abs(pcx - rcx) > _ALIGN_CENTER_TOL or abs(pcy - rcy) > _ALIGN_CENTER_TOL:
        return False
    if abs((p[2] - p[0]) - (r[2] - r[0])) > _ALIGN_SIZE_TOL:
        return False
    if abs((p[3] - p[1]) - (r[3] - r[1])) > _ALIGN_SIZE_TOL:
        return False
    if _edge_contacts(ref_mask) != _edge_contacts(patch_mask):
        return False
    return True


def _crop_inputs(candidate: Path, original: Path, region: str, dest_dir: Path
                 ) -> tuple[Path, Path, tuple[int, int, int, int]]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    with imaging.open_upright(Path(candidate)) as img:
        cand_img = img.convert("RGBA")
    orig_img = _clean_original(original)
    box = repair_box(region, cand_img.size)
    cand_crop = cand_img.crop(box)
    flat = Image.new("RGB", cand_crop.size, (255, 255, 255))
    flat.paste(cand_crop, (0, 0), cand_crop)
    cand_path = dest_dir / "局部参考.png"
    flat.save(cand_path, "PNG")
    x0, y0, x1, y1 = box
    width, height = cand_img.size
    orig_w, orig_h = orig_img.size
    orig_box = (
        round(x0 / width * orig_w), round(y0 / height * orig_h),
        round(x1 / width * orig_w), round(y1 / height * orig_h),
    )
    orig_crop = orig_img.crop(orig_box).resize(cand_crop.size,
                                               Image.Resampling.LANCZOS)
    orig_path = dest_dir / "原图局部.jpg"
    orig_crop.save(orig_path, "JPEG", quality=95)
    return cand_path, orig_path, box


def _key_light_background(img: Image.Image) -> Image.Image | None:
    """局部修补裁切会切断主体，边框不再是单一纯色：按浅白背景连通域抠图。"""
    rgba = img.convert("RGBA")
    rgb = np.asarray(rgba)[:, :, :3].astype(np.int16)
    near_white = (
        (rgb.min(axis=2) >= 225)
        & ((rgb.max(axis=2) - rgb.min(axis=2)) <= 24)
    )
    count, labels = cv2.connectedComponents(near_white.astype(np.uint8),
                                            connectivity=4)
    if count <= 1:
        return None
    border = set(labels[0].tolist()) | set(labels[-1].tolist()) | \
        set(labels[:, 0].tolist()) | set(labels[:, -1].tolist())
    border.discard(0)
    if not border:
        return None
    background = np.isin(labels, list(border))
    ratio = float(background.mean())
    if ratio < 0.02 or ratio > 0.98:
        return None
    foreground = (~background).astype(np.uint8)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(
        foreground, connectivity=8)
    if count <= 1:
        return None
    min_area = max(64, int(foreground.size * 0.002))
    keep = np.zeros_like(foreground)
    for index in range(1, count):
        if stats[index, cv2.CC_STAT_AREA] >= min_area:
            keep[labels == index] = 1
    if not keep.any():
        return None
    core = cv2.erode(keep, np.ones((3, 3), np.uint8))
    alpha = cv2.GaussianBlur(keep.astype(np.float32), (3, 3), 0.8)
    alpha = np.where(core > 0, 1.0, alpha)
    alpha = np.where(alpha < 0.02, 0.0, np.clip(alpha, 0.0, 1.0))
    a3 = alpha[:, :, None]
    source = rgb.astype(np.float32)
    recovered = (source - (1.0 - a3) * 255.0) / np.maximum(a3, 0.2)
    out_rgb = np.where(
        (a3 > 0.0) & (a3 < 0.999), np.clip(recovered, 0.0, 255.0), source)
    out_rgb = np.where(a3 <= 0.0, 0.0, out_rgb)
    return Image.fromarray(np.dstack([
        np.clip(out_rgb, 0.0, 255.0).round().astype(np.uint8),
        (alpha * 255.0).round().astype(np.uint8),
    ]), "RGBA")


def _extract_patch(path: Path, size: tuple[int, int]) -> Image.Image | None:
    with imaging.open_upright(Path(path)) as img:
        img = img.copy()
    if imaging.has_real_alpha(img):
        rgba = img.convert("RGBA")
    else:
        rgba = imaging.key_plain_background(img.convert("RGBA"))
        if rgba is None:
            rgba = _key_light_background(img)
        if rgba is None:
            return None
    if rgba.size != size:
        rgba = rgba.resize(size, Image.Resampling.LANCZOS)
    return rgba


def _composite(base_path: Path, patch: Image.Image,
               box: tuple[int, int, int, int], dest: Path) -> Path:
    with imaging.open_upright(Path(base_path)) as img:
        base = img.convert("RGBA").copy()
    x0, y0, x1, y1 = box
    width, height = x1 - x0, y1 - y0
    old = np.asarray(base.crop(box)).astype(np.float32)
    new = np.asarray(patch.convert("RGBA").resize((width, height),
                                                  Image.Resampling.LANCZOS)
                     ).astype(np.float32)
    ramp = max(2, min(_FEATHER_MAX, int(min(width, height) * _FEATHER_RATIO)))
    xi = np.minimum(np.arange(width), width - 1 - np.arange(width)).astype(np.float32)
    yi = np.minimum(np.arange(height), height - 1 - np.arange(height)).astype(np.float32)
    fx = np.clip(xi / ramp, 0.0, 1.0)
    fy = np.clip(yi / ramp, 0.0, 1.0)
    weight = np.minimum(fy[:, None], fx[None, :])[:, :, None]
    weight = weight * weight * (3.0 - 2.0 * weight)
    old_alpha = old[:, :, 3:4] / 255.0
    new_alpha = new[:, :, 3:4] / 255.0
    alpha = (1.0 - weight) * old_alpha + weight * new_alpha
    premul = ((1.0 - weight) * old[:, :, :3] * old_alpha
              + weight * new[:, :, :3] * new_alpha)
    rgb = np.where(alpha > 1e-6, premul / np.maximum(alpha, 1e-6), 0.0)
    merged = np.dstack([
        np.clip(rgb, 0.0, 255.0),
        np.clip(alpha * 255.0, 0.0, 255.0),
    ]).round().astype(np.uint8)
    base.paste(Image.fromarray(merged, "RGBA"), (x0, y0))
    dest.parent.mkdir(parents=True, exist_ok=True)
    base.save(dest, "PNG", dpi=(300, 300))
    return dest


def local_repair(candidate: Path, original: Path, region: str, feedback: str,
                 generate_fn, work_dir: Path, tag: str, dest: Path) -> Path | None:
    """裁出局部调用一次 Seedream 修补并合成回成品；区域不允许、主体过浅、
    无法分离修补结果或补丁与原区域未对齐时返回 None，由调用方回退整图重生成。"""
    if not repairable(region):
        return None
    with imaging.open_upright(Path(candidate)) as img:
        if _subject_is_light(img.convert("RGBA")):
            return None
    work_dir = Path(work_dir)
    cand_crop, orig_crop, box = _crop_inputs(
        Path(candidate), Path(original), region, work_dir / "in")
    prompt = build_repair_prompt(region, feedback)
    product = generate_fn(cand_crop, work_dir, prompt, tag,
                          shape_reference=orig_crop)
    patch = _extract_patch(Path(product), (box[2] - box[0], box[3] - box[1]))
    if patch is None:
        return None
    with Image.open(cand_crop) as ref_img:
        if not _patch_aligned(patch, ref_img.convert("RGB")):
            return None
    return _composite(Path(candidate), patch, box, Path(dest))
