"""分类结果校验、识别清单与分类副本落盘。

分类调用本身由 `build_deps` 发起（与豆包 CLI 交互），本模块只做纯逻辑：
校验模型输出、写 `01_识别/识别清单_<批次>.json`、把原图复制到 `02_已分类/<用途>/`。
"""

import hashlib
import json
import shutil
from pathlib import Path

from pipeline.intake import PURPOSES, classified_dir, process_dir
from pipeline.select import Selection

PURPOSE_IDS = set(PURPOSES)
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png")
MAX_COLORS = 4


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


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
    sel.dropped = {fix(name): reason for name, reason in sel.dropped.items()}
    sel.duplicates = {fix(name): fix(kept) for name, kept in sel.duplicates.items()}
    return sel


def validate_classification(sel: Selection, inputs: list[Path], rule: dict,
                            max_colors: int = MAX_COLORS) -> list[str]:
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
        for color in sel.colors:
            if not color.name:
                errors.append("颜色缺少名称")
            elif color.name in seen:
                errors.append(f"颜色名重复：{color.name}")
            seen.add(color.name)
            if color.main not in names:
                errors.append(f"颜色主图不存在：{color.name}/{color.main}")

    limits = rule.get("details")
    if limits and not (limits[0] <= len(sel.details) <= limits[1]):
        errors.append(f"细节图数量 {len(sel.details)} 不在 {limits[0]}–{limits[1]} 之间")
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
