"""暂存版本目录、幂等归档与送审预览。

archive 只复制，从不移动或删除源与目标；目标写失败直接抛出 OSError，由编排器转 failed。
"""

import hashlib
import shutil
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

from pipeline import segment

VERSION_SUBDIRS = ("work", "out", "refined", "layout", "detail3x4",
                   "uncropped", "preview", "size")
FINALS_SUBDIR = "03_成图"
UNCROPPED_SUBDIR = "uncropped"
UNCROPPED_FINAL_SUBDIR = "00_新建文件夹"
PRODUCT_SUBDIR = "新建文件夹"
DOUYIN_SUBDIR = "抖音"
PRODUCT_LONG_SIDE = 1200
ORIGINAL_LONG_SIDE = 1600
PREVIEW_QUALITY = 90
CONTACT_QUALITY = 82
CONTACT_GAP = 8
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png")


@dataclass
class ArchiveReport:
    """归档结果；文件名均为不含目录的名称。copied 含覆盖写入的文件，backed_up 为其中被备份的子集。"""

    copied: list[str]
    kept: list[str]
    backed_up: list[str]


@dataclass
class PreviewSet:
    """送审预览：成品预览、原图预览与左右对照图。"""

    products: list[Path]
    originals: list[Path]
    contact_sheet: Path


def new_version_dir(staging_root: Path, product: str, version: int) -> Path:
    """创建 <staging_root>/<product>/v<version>/ 及其标准子目录，返回版本目录。"""
    version_dir = Path(staging_root) / product / f"v{version}"
    for sub in VERSION_SUBDIRS:
        (version_dir / sub).mkdir(parents=True, exist_ok=True)
    return version_dir


def md5(path: Path) -> str:
    """分块计算文件 md5，用于归档幂等比对。"""
    digest = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sync_dir(src_dir: Path, dst_dir: Path, backup_dir: Path, name: str,
              report: ArchiveReport) -> None:
    """把 src_dir 下的文件逐个复制到 dst_dir：md5 相同跳过，不同则先备份到 backup_dir/<name>/再覆盖。"""
    if not src_dir.is_dir():
        return
    dst_dir.mkdir(parents=True, exist_ok=True)
    for src in sorted(p for p in src_dir.iterdir() if p.is_file()):
        dst = dst_dir / src.name
        if dst.exists():
            if md5(dst) == md5(src):
                report.kept.append(src.name)
                continue
            (backup_dir / name).mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, backup_dir / name / src.name)
            report.backed_up.append(src.name)
        shutil.copy2(src, dst)
        report.copied.append(src.name)


def _sync_selected(src_dir: Path, dst_dir: Path, backup_dir: Path, name: str,
                   selected: set[str], report: ArchiveReport) -> None:
    """只复制 selected 里的文件名；其余语义与 _sync_dir 相同。"""
    if not src_dir.is_dir():
        return
    dst_dir.mkdir(parents=True, exist_ok=True)
    for src in sorted(p for p in src_dir.iterdir() if p.is_file() and p.name in selected):
        dst = dst_dir / src.name
        if dst.exists():
            if md5(dst) == md5(src):
                report.kept.append(src.name)
                continue
            (backup_dir / name).mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, backup_dir / name / src.name)
            report.backed_up.append(src.name)
        shutil.copy2(src, dst)
        report.copied.append(src.name)


def archive(staging_dir: Path, product_dir: Path, backup_dir: Path,
            category: str | None = None) -> ArchiveReport:
    """把 refined/ 复制到 <款名>/新建文件夹/，layout/ 复制到 <款名>/抖音/。

    category 非 None 时在款目录写入 .category（供同类目参考图检索）。
    .status 不在此写入，由编排器在归档成功后写 archived。
    """
    staging_dir = Path(staging_dir)
    product_dir = Path(product_dir)
    backup_dir = Path(backup_dir)
    report = ArchiveReport(copied=[], kept=[], backed_up=[])
    _sync_dir(staging_dir / "refined", product_dir / PRODUCT_SUBDIR, backup_dir,
              PRODUCT_SUBDIR, report)
    _sync_dir(staging_dir / "layout", product_dir / DOUYIN_SUBDIR, backup_dir,
              DOUYIN_SUBDIR, report)
    if category is not None:
        (product_dir / ".category").write_text(category, encoding="utf-8")
    return report


def selected_filenames(selection, selected: dict[str, str],
                       variants: tuple[str, ...]) -> tuple[set[str], set[str]]:
    """按看板选择生成 (新建文件夹文件名, 抖音文件名)。

    选择键：main / main:<颜色> / detail:<序号>；白底、规格、组合跟随对应主图版本。
    未给出的键回落到第一个版本，保证旧页面或缺项也能归档。
    """
    from pipeline.refine import variant_label

    label_of = {v: variant_label(v) for v in variants}
    default = variants[0]
    groups = selection.colors if selection.multi_color and selection.colors \
        else [type("G", (), {"name": "", "main": selection.main})()]
    primary = selection.primary_color or (groups[0].name if groups else "")
    product: set[str] = set()
    douyin: set[str] = set()
    main_variant: dict[str, str] = {}

    for group in groups:
        key = f"main:{group.name}" if group.name else "main"
        variant = selected.get(key, default)
        if variant not in label_of:
            variant = default
        main_variant[group.name] = variant
        label = label_of[variant]
        stem = f"主图-{label}" if not group.name else f"主图-{group.name}-{label}"
        product.add(f"{stem}.png")
        spec = f"规格图-{label}" if not group.name else f"规格图-{group.name}-{label}"
        product.add(f"{spec}.jpg")

    white_variant = main_variant.get(primary, default)
    product.add(f"白底图-{label_of[white_variant]}.png")
    if selection.multi_color and len(groups) > 1:
        product.add(f"主图-组合-{label_of[white_variant]}.png")

    for index, _name in enumerate(selection.details, start=1):
        variant = selected.get(f"detail:{index}", default)
        if variant not in label_of:
            variant = default
        label = label_of[variant]
        product.add(f"细节图-{index}-{label}.jpg")
        douyin.add(f"细节图-{index}-{label}.jpg")
    return product, douyin


def archive_selected(staging_dir: Path, product_dir: Path, backup_dir: Path,
                     category: str | None, selection, selected: dict[str, str],
                     variants: tuple[str, ...]) -> ArchiveReport:
    """按逐图选择归档：主图/白底/规格/组合进 新建文件夹，选中的排版细节图进 抖音。"""
    staging_dir = Path(staging_dir)
    product_dir = Path(product_dir)
    backup_dir = Path(backup_dir)
    product, douyin = selected_filenames(selection, selected, variants)
    report = ArchiveReport(copied=[], kept=[], backed_up=[])
    _sync_selected(staging_dir / "refined", product_dir / PRODUCT_SUBDIR, backup_dir,
                   PRODUCT_SUBDIR, product, report)
    _sync_selected(staging_dir / "layout", product_dir / DOUYIN_SUBDIR, backup_dir,
                   DOUYIN_SUBDIR, douyin, report)
    if category is not None:
        (product_dir / ".category").write_text(category, encoding="utf-8")
    return report


MAIN_3X4_RATIO = 0.75
MAIN_3X4_DIR = "main3x4"


def crop_main_3x4(src: Path, out: Path) -> Path:
    """把 1:1 主图（1200×1200）裁成 3:4（900×1200）：保持全高，从主体中心取宽度。

    主体按 alpha 求 bbox；主体比裁切窗口宽时整体等比缩小后居中，
    保证左右不切掉主体（模板要求 3:4 不得切画面主体）。
    """
    src = Path(src)
    out = Path(out)
    with Image.open(src) as img:
        rgba = img.convert("RGBA")
    width, height = rgba.size
    crop_w = max(1, round(height * MAIN_3X4_RATIO))
    alpha = rgba.getchannel("A")
    box = alpha.getbbox()
    if not box:
        box = (0, 0, width, height)
    left, right = box[0], box[2]
    subject_w = right - left

    if crop_w >= width:
        canvas = Image.new("RGBA", (crop_w, height), (255, 255, 255, 0))
        canvas.paste(rgba, ((crop_w - width) // 2, 0))
    elif subject_w > crop_w:
        scale = crop_w / subject_w
        scaled = rgba.resize((max(1, round(width * scale)),
                              max(1, round(height * scale))), Image.LANCZOS)
        canvas = Image.new("RGBA", (crop_w, height), (255, 255, 255, 0))
        canvas.paste(scaled, ((crop_w - scaled.width) // 2,
                              (height - scaled.height) // 2))
    else:
        center = (left + right) // 2
        x0 = min(max(center - crop_w // 2, 0), width - crop_w)
        canvas = rgba.crop((x0, 0, x0 + crop_w, height))
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out, "PNG", dpi=(300, 300))
    return out


DETAIL_3X4_RATIO = 0.75
DETAIL_3X4_BG = (220, 219, 213)


def _corner_color(rgb: Image.Image) -> tuple[int, int, int]:
    """四角小方块各自缩成 1 像素后取中位色，作为补齐画布的背景色。"""
    width, height = rgb.size
    size = max(1, min(width, height) // 50)
    boxes = (
        (0, 0, size, size),
        (width - size, 0, width, size),
        (0, height - size, size, height),
        (width - size, height - size, width, height),
    )
    samples = [rgb.crop(box).resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))
               for box in boxes]
    return tuple(sorted(sample[channel] for sample in samples)[1]
                 for channel in range(3))


def _subject_span(mask: np.ndarray) -> tuple[int, int] | None:
    """主体掩膜的最左、最右列（含端点）；掩膜为空返回 None。"""
    cols = np.flatnonzero(np.any(mask, axis=0))
    if cols.size == 0:
        return None
    return int(cols[0]), int(cols[-1])


def crop_detail_3x4(src: Path, out: Path) -> Path:
    """把 1:1 细节图裁成 3:4（900×1200）：保持全高，按主体位置取宽。

    背景色距离法自动识别主体：主体比裁切窗口窄时窗口对准主体中心，保证
    关键展示部位完整；主体比窗口宽且未贴边时整图等比缩小、上下补背景色，
    不硬裁主体；铺满画面的贴边特写照常居中裁切，不缩成带边框的小图。
    """
    src = Path(src)
    out = Path(out)
    with Image.open(src) as img:
        rgb = img.convert("RGB")
    width, height = rgb.size
    crop_w = max(1, round(height * DETAIL_3X4_RATIO))
    bg = _corner_color(rgb)
    if crop_w >= width:
        canvas = Image.new("RGB", (crop_w, height), bg)
        canvas.paste(rgb, ((crop_w - width) // 2, 0))
    else:
        span = _subject_span(segment.segment_subject(rgb))
        left, right = span if span is not None else (0, width - 1)
        subject_w = right - left + 1
        touches_edge = left <= 1 or right >= width - 2
        if subject_w > crop_w and not touches_edge:
            scale = crop_w / subject_w
            scaled = rgb.resize(
                (max(1, round(width * scale)), max(1, round(height * scale))),
                Image.Resampling.LANCZOS,
            )
            x0 = min(max(round(left * scale), 0), max(0, scaled.width - crop_w))
            window = scaled.crop((x0, 0, x0 + crop_w, scaled.height))
            canvas = Image.new("RGB", (crop_w, height), bg)
            canvas.paste(window, (0, (height - scaled.height) // 2))
        else:
            center = (left + right + 1) // 2
            x0 = min(max(center - crop_w // 2, 0), width - crop_w)
            canvas = rgb.crop((x0, 0, x0 + crop_w, height))
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out, "JPEG", quality=95, dpi=(300, 300))
    return out


# 尺码表按画幅分目录：1:1 方图进 `模特尺码图/`，3:4 长图进 `模特尺码图3x4/`；
# 没有识别结果时文件不存在，自动跳过
SIZE_FINAL_TARGETS = (
    ("尺码图_方图.jpg", "模特尺码图/尺码图.jpg"),
    ("尺码图.jpg", "模特尺码图3x4/尺码图.jpg"),
)


def _has_size(selection) -> bool:
    """分类结果里是否有手写尺码表原图，用于判断会不会产出尺码图。"""
    return any(purpose == "model_size"
               for purpose in (selection.purposes or {}).values())


def uncropped_names(selection) -> list[str]:
    """需要生成原图同比例不裁剪版本的原图文件名（每色主图、细节图、水洗标）。"""
    groups = (selection.colors
              if selection.multi_color and selection.colors
              else [type("G", (), {"name": "", "main": selection.main})()])
    names = [Path(group.main).name for group in groups if group.main]
    names += [Path(name).name for name in selection.details]
    names += sorted(Path(name).name for name, purpose
                    in (selection.purposes or {}).items()
                    if purpose == "wash_label")
    return list(dict.fromkeys(names))


def _final_items(selection, variants: tuple[str, ...],
                 pick: Callable[[str], str]) -> list[tuple[str, str, str, str]]:
    """(review 键, 暂存子目录, 暂存文件名, 03_成图 相对路径) 清单。

    命名遵循 00_说明/图片要求.md：主图先组合图再每色一张，每张 1:1 主图
    对应一张同名 3:4；白底、规格、细节按商详顺序编号；细节图用 1200×1200
    排版层（商详宽度要求 620–1290）。pick(键) 返回该键使用的版本。
    """
    from pipeline.refine import variant_label

    label_of = {v: variant_label(v) for v in variants}
    default = variants[0]
    groups = selection.colors if selection.multi_color and selection.colors \
        else [type("G", (), {"name": "", "main": selection.main})()]
    primary = selection.primary_color or (groups[0].name if groups else "")
    multi = bool(selection.multi_color and len(groups) > 1)

    items: list[tuple[str, str, str, str]] = []

    def add_main(key: str, src_name: str, rel: str) -> None:
        """1:1 主图 + 同名 3:4（3:4 由 1:1 成品裁切，随所选版本）。"""
        items.append((key, "refined", src_name, rel))
        items.append((key, "refined_3x4", src_name, f"主图3x4/{Path(rel).name}"))

    if multi:
        key = f"main:{primary}"
        combo = label_of[pick(key)]
        add_main(key, f"主图-组合-{combo}.png", "主图/01_组合图.png")
    for index, group in enumerate(groups, start=1):
        key = f"main:{group.name}" if group.name else "main"
        label = label_of[pick(key)]
        if multi:
            add_main(key, f"主图-{group.name}-{label}.png",
                     f"主图/{index + 1:02d}_{group.name}.png")
        else:
            add_main(key, f"主图-{label}.png", "主图/01_主图.png")

    white_key = f"main:{primary}" if multi else "main"
    white = label_of[pick(white_key)]
    if multi:
        items.append((white_key, "refined", f"白底图-{white}.png",
                      f"白底图/白底图_{primary}.png"))
    else:
        items.append(("main", "refined", f"白底图-{white}.png", "白底图/白底图.png"))

    for group in groups:
        key = f"main:{group.name}" if group.name else "main"
        label = label_of[pick(key)]
        if multi:
            items.append((key, "refined", f"规格图-{group.name}-{label}.jpg",
                          f"规格图/{group.name}.jpg"))
        else:
            items.append(("main", "refined", f"规格图-{label}.jpg",
                          "规格图/规格图.jpg"))

    # 原图同比例不裁剪版本：独立目录，按原文件名归档
    for group in groups:
        if not group.main:
            continue
        key = f"main:{group.name}" if group.name else "main"
        src_name = Path(group.main).name
        items.append((key, UNCROPPED_SUBDIR, src_name,
                      f"{UNCROPPED_FINAL_SUBDIR}/{src_name}"))

    for index, _name in enumerate(selection.details, start=1):
        key = f"detail:{index}"
        label = label_of[pick(key)]
        items.append((key, "layout", f"细节图-{index}-{label}.jpg",
                      f"细节图/{index:02d}_细节图.jpg"))
        # 3:4 由 Seedream 同一轮基于提示词生成（保留主体完整构图），
        # 代码校验比例后缩放至 900×1200；与 细节图/ 同名同序
        items.append((key, "detail3x4", f"细节图-{index}-{label}.jpg",
                      f"细节图3x4/{index:02d}_细节图.jpg"))
        src_name = Path(_name).name
        items.append((key, UNCROPPED_SUBDIR, src_name,
                      f"{UNCROPPED_FINAL_SUBDIR}/{src_name}"))

    # 水洗标：美化成品直接按 01_水洗标.jpg 归档（只使用首个版本）
    wash_names = sorted(Path(name).name for name, purpose in selection.purposes.items()
                        if purpose == "wash_label")
    for index, name in enumerate(wash_names, start=1):
        items.append((f"wash:{index}", "refined",
                      f"水洗标-{index}-{label_of[default]}.jpg",
                      f"水洗标/{index:02d}_水洗标.jpg"))
        items.append((f"wash:{index}", UNCROPPED_SUBDIR, name,
                      f"{UNCROPPED_FINAL_SUBDIR}/{name}"))

    for src_name, rel in SIZE_FINAL_TARGETS:
        items.append(("size", "size", src_name, rel))
    return items


def final_targets(selection, selected: dict[str, str],
                  variants: tuple[str, ...]) -> list[tuple[str, str, str]]:
    """按看板选择生成 (暂存子目录, 暂存文件名, 03_成图 相对路径) 清单。

    未给出的键回落到首个版本；命名细节见 _final_items。
    """
    from pipeline.refine import variant_label

    label_of = {v: variant_label(v) for v in variants}
    default = variants[0]

    def pick(key: str) -> str:
        variant = selected.get(key, default)
        return variant if variant in label_of else default

    return [(sub, src_name, rel)
            for _key, sub, src_name, rel in _final_items(selection, variants, pick)]


def final_targets_by_key(selection,
                         variants: tuple[str, ...]) -> dict[str, list[str]]:
    """review 键 -> 03_成图 相对路径列表。

    键：main / main:<颜色> / detail:<序号> / wash:<序号> / size。
    最终相对路径不含版本标签，版本只影响来源文件，故统一按首个版本取。
    主图键含主图、主图3x4、白底、规格；主推色键额外含组合图；
    细节图键含细节图与细节图3x4；水洗标键含对应水洗标成品；
    size 键只在分类结果带尺码表原图时出现。
    """
    default = variants[0]
    targets: dict[str, list[str]] = {}
    for key, _sub, _src_name, rel in _final_items(selection, variants,
                                                  lambda _key: default):
        if key == "size" and not _has_size(selection):
            continue
        targets.setdefault(key, []).append(rel)
    return targets


def required_finals(selection, variants: tuple[str, ...]) -> list[str]:
    """除尺码图外的必需成品相对路径；用于自动归档完整性校验。"""
    default = variants[0]
    return [rel for key, _sub, _src_name, rel in _final_items(
        selection, variants, lambda _key: default) if key != "size"]


def move_rejected_finals(product_dir: Path,
                         targets_by_key: dict[str, list[str]],
                         keys: Iterable[str],
                         dest_root: Path) -> list[str]:
    """把选中的成品从 03_成图 移到 dest_root，缺失跳过，返回移动的相对路径。

    保留相对目录结构；目标已存在时覆盖；不删除源空目录；未选中的键不动。
    """
    product_dir = Path(product_dir)
    dest_root = Path(dest_root)
    source_root = product_dir / FINALS_SUBDIR
    moved: list[str] = []
    for key in keys:
        for rel in targets_by_key.get(key, []):
            src = source_root / rel
            if not src.is_file():
                continue
            dst = dest_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                dst.unlink()
            shutil.move(str(src), str(dst))
            moved.append(rel)
    return moved


def archive_finals(staging_dir: Path, product_dir: Path, backup_dir: Path,
                   selection, selected: dict[str, str],
                   variants: tuple[str, ...]) -> ArchiveReport:
    """把所选版本按商详命名复制到 03_成图/；同名不同内容先备份到 backup_dir。

    selection.category 非空时在款目录写 .category，供 find_references 按类目检索。
    """
    staging_dir = Path(staging_dir)
    product_dir = Path(product_dir)
    root = product_dir / FINALS_SUBDIR
    backup_root = Path(backup_dir)
    report = ArchiveReport(copied=[], kept=[], backed_up=[])
    for sub, src_name, rel in final_targets(selection, selected, variants):
        if sub == "refined_3x4":
            source = staging_dir / "refined" / src_name
            if not source.is_file():
                continue
            src = crop_main_3x4(source, staging_dir / sub / src_name)
        elif sub == "detail3x4":
            # 直接使用模型同次生成的 3:4 成品，不再从 1:1 排版图裁切派生
            src = staging_dir / "detail3x4" / src_name
            if not src.is_file():
                continue
        else:
            src = staging_dir / sub / src_name
            if not src.is_file():
                continue
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            if md5(dst) == md5(src):
                report.kept.append(rel)
                continue
            backup = backup_root / Path(rel).parent
            backup.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, backup / Path(rel).name)
            report.backed_up.append(rel)
        shutil.copy2(src, dst)
        report.copied.append(rel)
    if getattr(selection, "category", ""):
        (product_dir / ".category").write_text(selection.category, encoding="utf-8")
    return report


def _fit_long_side(img: Image.Image, long_side: int) -> Image.Image:
    """等比缩放到长边为 long_side。"""
    width, height = img.size
    scale = long_side / max(width, height)
    size = (max(1, round(width * scale)), max(1, round(height * scale)))
    return img.resize(size, Image.LANCZOS)


def _open_rgb(path: Path) -> Image.Image:
    with Image.open(path) as img:
        return img.convert("RGB")


def make_previews(staging_dir: Path, originals: list[Path],
                  extras: list[Path] | None = None) -> PreviewSet:
    """生成送审预览到 staging_dir/preview/。

    成品取 layout/ 下的图片与 extras（主图/白底/规格/组合），长边 1200；
    原图长边 1600，对照图为首张成品在左、首张原图在右。
    layout/ 无成品且 extras 为空，或 originals 为空时抛 ValueError。
    """
    staging_dir = Path(staging_dir)
    preview_dir = staging_dir / "preview"
    preview_dir.mkdir(parents=True, exist_ok=True)
    # 每轮预览集合必须与本次 sources 一致，先清掉上一轮遗留的预览文件
    for stale in preview_dir.iterdir():
        if stale.is_file():
            stale.unlink()

    layout_dir = staging_dir / "layout"
    sources = list(extras or []) + sorted(
        p for p in (layout_dir.iterdir() if layout_dir.is_dir() else [])
        if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES
    )
    if not sources or not originals:
        raise ValueError("make_previews 需要至少一张成品与一张原图")

    products: list[Path] = []
    for src in sources:
        out = preview_dir / f"{src.stem}.jpg"
        _fit_long_side(_open_rgb(src), PRODUCT_LONG_SIDE).save(
            out, "JPEG", quality=PREVIEW_QUALITY)
        products.append(out)

    preview_originals: list[Path] = []
    for index, src in enumerate(originals, start=1):
        out = preview_dir / f"原图-{index}.jpg"
        _fit_long_side(_open_rgb(Path(src)), ORIGINAL_LONG_SIDE).save(
            out, "JPEG", quality=PREVIEW_QUALITY)
        preview_originals.append(out)

    left = _open_rgb(products[0])
    right = _open_rgb(preview_originals[0])
    canvas = Image.new(
        "RGB",
        (left.width + CONTACT_GAP + right.width, max(left.height, right.height)),
        (255, 255, 255),
    )
    canvas.paste(left, (0, 0))
    canvas.paste(right, (left.width + CONTACT_GAP, 0))
    contact_sheet = preview_dir / "对照.jpg"
    _fit_long_side(canvas, ORIGINAL_LONG_SIDE).save(
        contact_sheet, "JPEG", quality=CONTACT_QUALITY)

    return PreviewSet(products=products, originals=preview_originals,
                      contact_sheet=contact_sheet)
