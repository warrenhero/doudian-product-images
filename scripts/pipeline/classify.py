"""分类结果校验、识别清单与分类副本落盘。

分类调用本身由 `build_deps` 发起（与豆包 CLI 交互），本模块只做纯逻辑：
校验模型输出、写 `01_识别/识别清单_<批次>.json`、把原图复制到 `02_已分类/<用途>/`。
"""

import hashlib
import json
import shutil
from pathlib import Path

import numpy as np
from PIL import Image

from pipeline import imaging
from pipeline.intake import PURPOSES, classified_dir, process_dir
from pipeline.select import Selection

PURPOSE_IDS = set(PURPOSES)
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png")
MAX_COLORS = 4
# 重复图复核：同角度连拍/微调才允许去重；角度或颜色明显不同时拒绝模型的重复判定
NEAR_HASH_MAX = 10      # 64 位 dHash 汉明距离上限
NEAR_COLOR_MAX = 12.0   # 8×8 缩略图 RGB 平均绝对差上限


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _image_signature(path: Path) -> tuple[int, np.ndarray] | None:
    """64 位 dHash（结构/角度）+ 8×8 RGB 缩略图（颜色）签名；读图失败返回 None。"""
    try:
        with imaging.open_upright(Path(path)) as img:
            small = img.convert("RGB").resize((32, 32), Image.Resampling.LANCZOS)
            gray = np.asarray(small.convert("L").resize(
                (9, 8), Image.Resampling.LANCZOS), dtype=np.int32)
            bits = 0
            for row in range(8):
                for col in range(8):
                    bits = (bits << 1) | (1 if gray[row, col] > gray[row, col + 1] else 0)
            colors = np.asarray(small.resize((8, 8), Image.Resampling.LANCZOS),
                                dtype=np.float32)
            return bits, colors
    except Exception:
        return None


def images_near_duplicate(a: Path, b: Path) -> bool:
    """两张图是否几乎相同（同一角度/构图连拍且颜色一致）。

    读图失败时保守返回 True（不因为复核失败阻断分类）；完全相同文件直接算重复。
    """
    try:
        if _sha256(Path(a)) == _sha256(Path(b)):
            return True
    except OSError:
        return True
    sig_a, sig_b = _image_signature(a), _image_signature(b)
    if sig_a is None or sig_b is None:
        return True
    hamming = (sig_a[0] ^ sig_b[0]).bit_count()
    color_diff = float(np.abs(sig_a[1] - sig_b[1]).mean())
    return hamming <= NEAR_HASH_MAX and color_diff <= NEAR_COLOR_MAX


def main_image_names(sel: Selection) -> set[str]:
    """选图结果里承担主图身份的原图：单色 main、各色 colors[].main 与用途为 main 的图。"""
    names = {sel.main, *(color.main for color in sel.colors)}
    names |= {name for name, purpose in (sel.purposes or {}).items()
              if purpose == "main"}
    return {name for name in names if name}


def validate_duplicates(sel: Selection, image_paths: dict[str, Path]) -> list[str]:
    """复核模型的 duplicates：明显不同角度或不同颜色的图不得判为重复。"""
    errors: list[str] = []
    for dup, kept in sel.duplicates.items():
        dup_path = image_paths.get(dup)
        kept_path = image_paths.get(kept)
        if dup_path is None or kept_path is None:
            continue
        if not images_near_duplicate(dup_path, kept_path):
            errors.append(
                f"重复判定不可靠：{dup} 与 {kept} 的构图/角度或颜色明显不同，"
                "不同角度、不同颜色不算重复，请分别保留")
    return errors


def canonicalize_selection(sel: Selection, inputs: list[Path]) -> Selection:
    """把模型输出里的文件名对齐到 inputs 的真实文件名。

    缩略图统一存成小写扩展名，模型据此输出的 `.jpg` 可能与原图 `.JPG` 只差大小写；
    Windows 路径不区分大小写，但字符串比较区分。这里按文件名（忽略大小写）对齐，
    再按唯一 stem 兜底（模型漏写扩展名时）。原地修改并返回同一个 Selection。
    """
    by_name = {Path(p).name.lower(): Path(p).name for p in inputs}
    by_stem: dict[str, list[str]] = {}
    for p in inputs:
        by_stem.setdefault(Path(p.name).stem.lower(), []).append(p.name)

    def fix(name: str) -> str:
        base = Path(str(name)).name
        hit = by_name.get(base.lower())
        if hit is not None:
            return hit
        stem_hits = by_stem.get(Path(base).stem.lower()) or []
        return stem_hits[0] if len(stem_hits) == 1 else name

    sel.main = fix(sel.main) if sel.main else sel.main
    sel.details = [fix(name) for name in sel.details]
    sel.purposes = {fix(name): purpose for name, purpose in sel.purposes.items()}
    sel.has_background = {fix(name): flag for name, flag in sel.has_background.items()}
    for color in sel.colors:
        color.main = fix(color.main) if color.main else color.main
        color.images = [fix(name) for name in color.images]
    # 主图只保留主图身份：模型偶尔会把整件正面主图同时列进 details 凑细节图数量，
    # 这里统一剔除，避免同一张原图既做主图又重新生成成细节图。
    mains = main_image_names(sel)
    sel.details = list(dict.fromkeys(name for name in sel.details
                                     if name not in mains))
    sel.dropped = {fix(name): reason for name, reason in sel.dropped.items()}
    sel.duplicates = {fix(name): fix(kept) for name, kept in sel.duplicates.items()}
    return sel


def validate_classification(sel: Selection, inputs: list[Path], rule: dict,
                            max_colors: int = MAX_COLORS,
                            image_paths: dict[str, Path] | None = None) -> list[str]:
    """返回违规描述；空列表表示通过。"""
    errors: list[str] = []
    names = {Path(p).name for p in inputs}

    if not sel.main and not sel.colors:
        errors.append("缺少主图(main)")
    if sel.main and sel.main not in names:
        errors.append(f"主图不存在：{sel.main}")
    for name in sel.details:
        if name not in names:
            errors.append(f"细节图不存在：{name}")
    mains = main_image_names(sel)
    overlap = sorted({name for name in sel.details if name in mains})
    if overlap:
        errors.append(
            f"主图不能同时作为细节图：{'、'.join(overlap)}；"
            "请从 details 移除，只保留主图身份")

    chosen = {name for name in (sel.main, *sel.details,
                                *(color.main for color in sel.colors)) if name}
    color_images = {name for color in sel.colors for name in color.images}
    for dup, kept in sel.duplicates.items():
        if dup not in names:
            errors.append(f"重复图不存在：{dup}")
        if kept not in names:
            errors.append(f"保留图不存在：{kept}")
        if dup == kept or kept in sel.duplicates:
            errors.append(f"保留图本身也是重复图：{kept}")
    still_chosen = sorted(set(sel.duplicates) & (chosen | color_images))
    if still_chosen:
        errors.append(f"重复图仍被选入主图/细节图/颜色分组：{'、'.join(still_chosen)}")
    if image_paths:
        errors.extend(validate_duplicates(sel, image_paths))

    if sel.purposes:
        missing = sorted(names - set(sel.purposes))
        extra = sorted(set(sel.purposes) - names)
        if missing:
            errors.append(f"未分类的图片：{'、'.join(missing)}")
        if extra:
            errors.append(f"分类结果包含不存在的图片：{'、'.join(extra)}")
        bad = sorted({p for p in sel.purposes.values() if p not in PURPOSE_IDS})
        if bad:
            errors.append(f"未知用途：{'、'.join(bad)}")

    if sel.multi_color:
        if not sel.colors:
            errors.append("多色款缺少颜色分组")
        if len(sel.colors) > max_colors:
            errors.append(f"颜色数超过上限 {max_colors}：{len(sel.colors)}")
        seen: set[str] = set()
        seen_mains: set[str] = set()
        for color in sel.colors:
            if not color.name:
                errors.append("颜色缺少名称")
            elif color.name in seen:
                errors.append(f"颜色名重复：{color.name}")
            seen.add(color.name)
            if color.main not in names:
                errors.append(f"颜色主图不存在：{color.name}/{color.main}")
            bad_images = sorted(name for name in color.images if name not in names)
            if bad_images:
                errors.append(f"颜色分组包含不存在的图片：{color.name}/{'、'.join(bad_images)}")
            if color.main:
                if color.main in seen_mains:
                    errors.append(f"不同颜色不能共用同一张主图：{color.main}")
                seen_mains.add(color.main)

    limits = rule.get("details")
    if limits:
        lo, hi = limits
        # 原图里真正可用的细节图不足下限时（例如只有 2 张局部特写、其余都是主图），
        # 下限按实际可用的细节图数量收紧，不能用主图或无关图片凑数。
        if sel.purposes:
            candidates = {name for name, purpose in sel.purposes.items()
                          if purpose == "detail" and name in names and name not in mains}
        else:
            candidates = names - mains
        effective_lo = min(lo, len(candidates))
        if not (effective_lo <= len(sel.details) <= hi):
            errors.append(
                f"细节图数量 {len(sel.details)} 不在 {effective_lo}–{hi} 之间")
    if not sel.details and not limits:
        errors.append("缺少细节图(details)")
    return errors


def _copy_classified(product_dir: Path, src: Path, purpose: str) -> dict:
    dst_dir = classified_dir(product_dir, purpose)
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / src.name
    digest = _sha256(src)
    if dst.exists() and _sha256(dst) == digest:
        return {"file": src.name, "purpose": purpose, "dst": str(dst), "action": "kept"}
    shutil.copy2(src, dst)
    return {"file": src.name, "purpose": purpose, "dst": str(dst), "action": "copied"}


def write_identified(product_dir: Path, batch: str, selection: Selection,
                     report, classified: list[dict]) -> Path:
    """写识别清单并返回路径。"""
    path = process_dir(product_dir) / "01_识别" / f"识别清单_{batch}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "batch": batch,
        "tables": report.tables,
        "images": report.images,
        "skipped": report.skipped,
        "selection": {
            "main": selection.main,
            "details": selection.details,
            "category": selection.category,
            "material": selection.material,
            "multi_color": selection.multi_color,
            "primary_color": selection.primary_color,
            "colors": [{"name": c.name, "main": c.main, "images": c.images}
                       for c in selection.colors],
        },
        "purposes": selection.purposes,
        "has_background": selection.has_background,
        "dropped": selection.dropped,
        "duplicates": selection.duplicates,
        "classified": classified,
        "unknown": sorted(name for name, purpose in selection.purposes.items()
                          if purpose == "unknown"),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def materialize(product_dir: Path, batch: str, selection: Selection,
                report, input_dir: Path) -> tuple[Path, list[dict]]:
    """按用途复制原图并写识别清单；返回（清单路径，复制记录）。"""
    names = {Path(p).name for p in input_dir.iterdir()
             if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES}
    classified: list[dict] = []
    for name in sorted(names):
        purpose = selection.purposes.get(name, "unknown")
        kept = selection.duplicates.get(name)
        if kept:
            classified.append({"file": name, "purpose": purpose,
                               "action": "duplicate", "kept": kept})
            continue
        classified.append(_copy_classified(product_dir, input_dir / name, purpose))
    return write_identified(product_dir, batch, selection, report, classified), classified
