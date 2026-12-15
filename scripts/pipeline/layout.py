"""抖音层排版：细节图落版、白底主图、单主图与功能图（全部 PIL 实现）。

画布、dpi、logo 文案与宽度、背景色、注释表全部从 rules/layout.yaml 读取，
本模块只负责按规则渲染。
"""

from pathlib import Path

import numpy as np
from PIL import Image, ImageColor, ImageDraw, ImageFont

from pipeline import imaging, segment
from pipeline.refine import RefineResult

# 抠图主体高占比（相对画布高度）
_SUBJECT_HEIGHT_RATIO = 0.65
# 背景分档亮度阈值（luma = 0.299R + 0.587G + 0.114B）
_LIGHT_LUMA = 200.0
_DARK_LUMA = 45.0
# 主色采样的缩略尺寸（取平均色用，避免对 6000×4000 逐像素计算）
_DOMINANT_SAMPLE = (64, 64)
# logo 字体（英文）与注释字体（需带中文字形）；缺失时回退 Pillow 默认字体
_LOGO_FONT_NAME = "arialbd.ttf"
_LOGO_FONT_SIZE = 90
_NOTE_FONT_NAME = "msyh.ttc"
_NOTE_FONT_SIZE = 40
_NOTE_COLOR = (60, 60, 60)
# 功能图布局：边距、底部注释带高、面料方图边长
_COLLAGE_MARGIN = 60
_COLLAGE_NOTE_BAND = 120
_COLLAGE_FABRIC_SIZE = 480
_JPEG_QUALITY = 95


def pick_background(dominant: tuple[int, int, int], category: str, rule: dict) -> str:
    """按主色亮度选背景：light / dark / regular；包袋品类恒取 regular。"""
    backgrounds = rule["backgrounds"]
    if category == "bag":
        return backgrounds["regular"]
    r, g, b = dominant
    luma = 0.299 * r + 0.587 * g + 0.114 * b
    if luma >= _LIGHT_LUMA:
        return backgrounds["light"]
    if luma <= _DARK_LUMA:
        return backgrounds["dark"]
    return backgrounds["regular"]


def pick_note(material: str, rule: dict) -> str | None:
    """查 rule["notes"]：品类键（knit/woven）与材质键（wool 等）共用同一张表，缺省 None。"""
    return (rule.get("notes") or {}).get(material)


def _load_font(name: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        return ImageFont.truetype(name, size)
    except OSError:
        return ImageFont.load_default(size)


def _save(img: Image.Image, out: Path, dpi: int) -> Path:
    out = Path(out)
    if out.suffix.lower() in {".jpg", ".jpeg"}:
        img.save(out, "JPEG", quality=_JPEG_QUALITY, dpi=(dpi, dpi))
    else:
        img.save(out, dpi=(dpi, dpi))
    return out


def _dominant_color(path: Path) -> tuple[int, int, int]:
    """主色取缩略图的平均色。"""
    with Image.open(path) as img:
        small = img.convert("RGB").resize(_DOMINANT_SAMPLE, Image.Resampling.BOX)
    r, g, b = np.asarray(small, dtype=np.float32).reshape(-1, 3).mean(axis=0)
    return int(round(r)), int(round(g)), int(round(b))


def _subject_rgba(png: Path) -> Image.Image:
    """抠图 PNG 裁到主体 bbox，掩膜外 alpha 置 0；掩膜为空时以整图（alpha>0）为主体。"""
    with Image.open(png) as img:
        rgba = img.convert("RGBA")
    mask = segment.segment_subject(rgba)
    if not mask.any():
        mask = np.asarray(rgba)[:, :, 3] > 0
    if not mask.any():
        mask = np.ones(rgba.size[::-1], dtype=bool)
    rows = np.flatnonzero(mask.any(axis=1))
    cols = np.flatnonzero(mask.any(axis=0))
    arr = np.asarray(rgba).copy()
    arr[:, :, 3] = np.where(mask, arr[:, :, 3], 0)
    return Image.fromarray(arr).crop((cols[0], rows[0], cols[-1] + 1, rows[-1] + 1))


def _fit_within(img: Image.Image, box_w: int, box_h: int) -> Image.Image:
    """等比缩放到能装进 box_w×box_h 的最大尺寸。"""
    scale = min(box_w / img.width, box_h / img.height)
    size = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
    return img.resize(size, Image.Resampling.LANCZOS)


def _draw_logo(canvas: Image.Image, text: str, center_y: int, rule: dict) -> None:
    """文字先用字体栅格化并裁到墨迹 bbox，再按比例缩放到 logo_width（Image.resize，LANCZOS），水平居中、纵向中心落在 center_y。"""
    font = _load_font(_LOGO_FONT_NAME, _LOGO_FONT_SIZE)
    left, top, right, bottom = font.getbbox(text)
    text_w, text_h = right - left, bottom - top
    ink = Image.new("L", (text_w, text_h), 0)
    ImageDraw.Draw(ink).text((-left, -top), text, font=font, fill=255)
    width = rule["logo_width"]
    height = max(1, round(text_h * width / text_w))
    ink = ink.resize((width, height), Image.Resampling.LANCZOS)
    x = (canvas.width - width) // 2
    y = round(center_y - height / 2)
    color = ImageColor.getrgb(rule.get("logo_color", "#FFFFFF"))
    canvas.paste(Image.new("RGB", ink.size, color), (x, y), ink)


def render_detail(src: Path, out: Path, bg: str, logo: str, rule: dict) -> Path:
    """源图按主体居中裁 1:1 → 缩放到画布 → 铺背景 → 叠 logo。

    6000×4000 裁成方形时只能留中间 4000 宽，按主体 bbox 中心取窗口，
    保证本张要展示的部位（袖口/领口）不被居中裁掉。
    """
    w, h = rule["canvas"]
    with Image.open(src) as img:
        rgb = img.convert("RGB")
    side = min(rgb.size)
    left = (rgb.width - side) // 2
    mask = segment.segment_subject(rgb)
    if mask.any():
        cols = np.flatnonzero(mask.any(axis=0))
        center_x = (int(cols[0]) + int(cols[-1])) // 2
        left = min(max(center_x - side // 2, 0), rgb.width - side)
    top = (rgb.height - side) // 2
    square = rgb.crop((left, top, left + side, top + side)).convert("RGBA")
    square = square.resize((w, h), Image.Resampling.LANCZOS)
    base = Image.new("RGB", (w, h), ImageColor.getrgb(bg))
    base.paste(square, (0, 0), square)
    _draw_logo(base, logo, rule["logo_y_default"], rule)
    return _save(base, out, rule["dpi"])


def render_white_main(png: Path, out: Path, rule: dict) -> Path:
    """抠图主体高占比约 0.65 居中贴白底，不画字。"""
    w, h = rule["canvas"]
    subject = _fit_within(_subject_rgba(png), w, round(h * _SUBJECT_HEIGHT_RATIO))
    base = Image.new("RGB", (w, h), ImageColor.getrgb(rule["backgrounds"]["white"]))
    base.paste(subject, ((w - subject.width) // 2, (h - subject.height) // 2), subject)
    return _save(base, out, rule["dpi"])


def render_single_main(png: Path, out: Path, bg: str, logo: str, rule: dict) -> Path:
    """主体居中于 logo_y_single 处（主体中部），logo 叠在同一纵坐标。"""
    w, h = rule["canvas"]
    center_y = rule["logo_y_single"]
    subject = _fit_within(_subject_rgba(png), w, round(h * _SUBJECT_HEIGHT_RATIO))
    base = Image.new("RGB", (w, h), ImageColor.getrgb(bg))
    base.paste(subject, ((w - subject.width) // 2, round(center_y - subject.height / 2)), subject)
    _draw_logo(base, logo, center_y, rule)
    return _save(base, out, rule["dpi"])


def _draw_centered_text(draw: ImageDraw.ImageDraw, text: str, font, cx: int, cy: int) -> None:
    left, top, right, bottom = font.getbbox(text)
    draw.text((cx - (left + right) / 2, cy - (top + bottom) / 2), text, font=font, fill=_NOTE_COLOR)


def render_feature_collage(png: Path, fabric: Path | None, note: str | None,
                           out: Path, rule: dict) -> Path | None:
    """左产品 + 右面料方图 + 底部注释；fabric 为 None 时不产出，返回 None。"""
    if fabric is None:
        return None
    w, h = rule["canvas"]
    margin = _COLLAGE_MARGIN
    band = _COLLAGE_NOTE_BAND
    fabric_size = _COLLAGE_FABRIC_SIZE
    base = Image.new("RGB", (w, h), ImageColor.getrgb(rule["backgrounds"]["white"]))

    box_w = w // 2 - margin
    box_h = h - band - 2 * margin
    product = _fit_within(_subject_rgba(png), box_w, box_h)
    base.paste(product, (margin + (box_w - product.width) // 2,
                         margin + (box_h - product.height) // 2), product)

    with imaging.open_upright(fabric) as img:
        side = min(img.size)
        left = (img.width - side) // 2
        top = (img.height - side) // 2
        square = img.crop((left, top, left + side, top + side)).convert("RGB")
    square = square.resize((fabric_size, fabric_size), Image.Resampling.LANCZOS)
    base.paste(square, (w - margin - fabric_size, (h - band - fabric_size) // 2))

    if note:
        font = _load_font(_NOTE_FONT_NAME, _NOTE_FONT_SIZE)
        _draw_centered_text(ImageDraw.Draw(base), note, font, w // 2, h - band // 2)
    return _save(base, out, rule["dpi"])


def render_all(refined: RefineResult, out_dir: Path, category: str, material: str,
               rule: dict) -> list[Path]:
    """细节图按各自主色选背景排版为 细节图-1..N；main_png 非 None 时白底图续编为 细节图-(N+1)（纯白无 logo）。

    material 参数当前未使用：功能图不在此产出，由调用方另行调用 render_feature_collage。
    main_png 为 None 时只返回细节图；单主图同样由调用方产出。
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []
    if refined.assets:
        # 按版本：细节图逐版各出一张 1200，背景统一客户浅灰
        bg = rule["backgrounds"]["light"]
        for asset in refined.assets:
            if asset.kind != "detail":
                continue
            outputs.append(render_detail(asset.path, out_dir / f"{asset.path.stem}.jpg",
                                         bg, rule["logo_text"], rule))
        return outputs
    for index, src in enumerate(refined.detail_jpgs, start=1):
        bg = pick_background(_dominant_color(src), category, rule)
        outputs.append(render_detail(src, out_dir / f"细节图-{index}.jpg", bg,
                                     rule["logo_text"], rule))
    if refined.main_png is not None:
        white_index = len(refined.detail_jpgs) + 1
        outputs.append(render_white_main(refined.main_png,
                                         out_dir / f"细节图-{white_index}.jpg", rule))
    return outputs
