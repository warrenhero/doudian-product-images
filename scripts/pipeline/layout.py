"""抖音层排版：细节图落版、白底主图、单主图与功能图（全部 PIL 实现）。

画布、dpi、背景色、注释表从 rules/layout.yaml 读取，细节图背景色与上下留白
从工作区 config.yaml 的 detail 段读取，水印文案/字体/字号/颜色/位置从
工作区 config.yaml 的 watermark 段读取。
"""

import io
import os
import re
import sys
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps

from pipeline import imaging, segment
from pipeline.refine import RefineResult

# 抠图主体高占比（相对画布高度）
_SUBJECT_HEIGHT_RATIO = 0.65
# 背景分档亮度阈值（luma = 0.299R + 0.587G + 0.114B）
_LIGHT_LUMA = 200.0
_DARK_LUMA = 45.0
# 主色采样的缩略尺寸（取平均色用，避免对整张大图逐像素计算）
_DOMINANT_SAMPLE = (64, 64)
# 注释字体（需带中文字形）与颜色；缺失时回退 Pillow 默认字体
_NOTE_FONT_NAME = "msyh.ttc"
_NOTE_FONT_SIZE = 40
_NOTE_COLOR = (60, 60, 60)
# 水印两侧最小安全边距与常见字体候选
_WATERMARK_MARGIN = 40
_COMMON_FONTS = (
    ("msyh.ttc", "微软雅黑"),
    ("msyhbd.ttc", "微软雅黑粗体"),
    ("simhei.ttf", "黑体"),
    ("simsun.ttc", "宋体"),
    ("arial.ttf", "Arial"),
    ("arialbd.ttf", "Arial Bold"),
)
# 功能图布局：边距、底部注释带高、面料方图边长
_COLLAGE_MARGIN = 60
_COLLAGE_NOTE_BAND = 120
_COLLAGE_FABRIC_SIZE = 480
_JPEG_QUALITY = 95
_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
# 细节图默认版式（工作区 config.yaml 的 detail 段可覆盖）
_DEFAULT_DETAIL_BG = "#EFEFEF"
_DEFAULT_DETAIL_PADDING = 10
_DETAIL_PADDING_MAX = 300
_DETAIL_PADDING_COLOR = imaging.DETAIL_PADDING_COLOR
# 与 segment/_background_color 一致的四角取色比例
_CORNER_RATIO = 0.08
# 统一背景前的均匀性判定：四角中位色与边缘环偏差超过该值视为满幅/紧裁面料，不改色
_BACKGROUND_UNIFORM_TOLERANCE = 16.0
_BORDER_RATIO = 0.02
# 主体掩膜外取背景色时排除的边缘过渡带（像素）
_BACKGROUND_HALO = 3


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


@lru_cache(maxsize=64)
def resolve_font(font: str) -> Path | None:
    """把字体文件名或绝对路径解析为本机字体文件；找不到返回 None。"""
    name = str(font or "").strip()
    if not name:
        return None
    candidate = Path(name).expanduser()
    if candidate.is_absolute():
        return candidate if candidate.is_file() else None
    if any(sep in name for sep in ("/", "\\")):
        return None
    dirs: list[Path] = []
    if os.name == "nt":
        windir = Path(os.environ.get("WINDIR") or r"C:\Windows")
        dirs.append(windir / "Fonts")
        local = os.environ.get("LOCALAPPDATA")
        if local:
            dirs.append(Path(local) / "Microsoft" / "Windows" / "Fonts")
    elif sys.platform == "darwin":
        dirs.extend([Path("/System/Library/Fonts"), Path("/Library/Fonts"),
                     Path.home() / "Library" / "Fonts"])
    else:
        dirs.extend([Path("/usr/share/fonts"), Path.home() / ".local" / "share" / "fonts"])
    target = name.lower()
    for folder in dirs:
        direct = folder / name
        if direct.is_file():
            return direct
        if folder.is_dir():
            try:
                for path in folder.rglob("*"):
                    if path.is_file() and path.name.lower() == target:
                        return path
            except OSError:
                continue
    return None


def font_available(font: str) -> bool:
    return resolve_font(font) is not None


def common_fonts() -> list[dict[str, str]]:
    """本机可用的常见字体，供控制台水印字体下拉使用。"""
    return [{"value": value, "label": label}
            for value, label in _COMMON_FONTS if resolve_font(value) is not None]


# 自定义字体：由控制台上传到工作区 fonts 目录，下拉里以绝对路径保存
_CUSTOM_FONT_SUFFIXES = {".ttf", ".ttc", ".otf"}
_MAX_FONT_BYTES = 30 * 1024 * 1024
_FONT_NAME_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff._ -]+")


def custom_fonts(fonts_dir: Path) -> list[dict[str, str]]:
    """列出工作区 fonts 目录里已添加的自定义字体。"""
    folder = Path(fonts_dir)
    if not folder.is_dir():
        return []
    items: list[dict[str, str]] = []
    try:
        paths = sorted(folder.iterdir(), key=lambda p: p.name.casefold())
    except OSError:
        return []
    for path in paths:
        if (path.is_file() and path.suffix.lower() in _CUSTOM_FONT_SUFFIXES
                and not path.name.startswith(".")):
            items.append({"value": str(path.resolve()), "label": path.name})
    return items


def font_options(fonts_dir: Path) -> list[dict[str, str]]:
    """控制台字体下拉候选：常见系统字体 + 已添加的自定义字体。"""
    options = common_fonts()
    seen = {item["value"] for item in options}
    for item in custom_fonts(fonts_dir):
        if item["value"] not in seen:
            options.append(item)
            seen.add(item["value"])
    return options


def save_font(fonts_dir: Path, filename: str, data: bytes) -> dict[str, str]:
    """保存上传的字体文件到工作区 fonts 目录并返回 {value,label}。

    校验扩展名、大小与能否被 Pillow/FreeType 正常加载；同名文件保留旧版，
    新文件自动加 -2/-3 后缀，避免覆盖其他款正在用的字体。
    """
    folder = Path(fonts_dir)
    raw = str(filename or "").strip().replace("\\", "/").rsplit("/", 1)[-1]
    suffix = Path(raw).suffix.lower()
    if not raw or suffix not in _CUSTOM_FONT_SUFFIXES:
        raise ValueError("字体文件需为 .ttf / .ttc / .otf")
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("字体文件为空")
    if len(data) > _MAX_FONT_BYTES:
        raise ValueError("字体文件不能超过 30MB")
    try:
        ImageFont.truetype(io.BytesIO(data), 20)
    except OSError as exc:
        raise ValueError("无法读取字体文件，请确认字体未损坏且格式受支持") from exc
    stem = _FONT_NAME_RE.sub("_", Path(raw).stem).strip(" ._-") or "font"
    if stem.upper() in {"CON", "PRN", "AUX", "NUL"} or stem.upper().startswith(
            ("COM", "LPT")):
        stem = f"font_{stem}"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        candidate = folder / f"{stem}{suffix}"
        index = 2
        while candidate.exists():
            if candidate.is_file() and candidate.read_bytes() == bytes(data):
                return {"value": str(candidate.resolve()), "label": candidate.name}
            candidate = folder / f"{stem}-{index}{suffix}"
            index += 1
        tmp = folder / f".{candidate.name}.{os.getpid()}.tmp"
        try:
            tmp.write_bytes(bytes(data))
            os.replace(tmp, candidate)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError as exc:
        raise ValueError(f"保存字体文件失败：{exc}") from exc
    return {"value": str(candidate.resolve()), "label": candidate.name}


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
    arr = np.asarray(rgba)
    if (arr[:, :, 3] < 250).any():
        # 已是抠图产物：沿用既有不透明主体 alpha，不再按颜色距离二次抠图，
        # 避免把主体高光、阴影等受保护像素从 alpha 里清掉。
        mask = arr[:, :, 3] > 0
    else:
        mask = segment.segment_subject(rgba)
    if not mask.any():
        mask = arr[:, :, 3] > 0
    if not mask.any():
        mask = np.ones(rgba.size[::-1], dtype=bool)
    rows = np.flatnonzero(mask.any(axis=1))
    cols = np.flatnonzero(mask.any(axis=0))
    arr = arr.copy()
    arr[:, :, 3] = np.where(mask, arr[:, :, 3], 0)
    return Image.fromarray(arr).crop((cols[0], rows[0], cols[-1] + 1, rows[-1] + 1))


def _fit_within(img: Image.Image, box_w: int, box_h: int) -> Image.Image:
    """等比缩放到能装进 box_w×box_h 的最大尺寸。"""
    scale = min(box_w / img.width, box_h / img.height)
    size = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
    return img.resize(size, Image.Resampling.LANCZOS)


def _draw_watermark(canvas: Image.Image, watermark: dict, rule: dict) -> None:
    """按水印配置绘制文字：空文案不画；超出可用宽度时等比缩宽后水平居中。

    字体/字号/颜色/位置均来自 watermark 配置；字体缺失时依次回退微软雅黑、
    Arial Bold 与 Pillow 默认字体，保证出图不中断。
    """
    text = str(watermark.get("text") or "").strip()
    if not text:
        return
    font_name = str(watermark.get("font") or "").strip()
    try:
        size = int(watermark.get("size", 68))
    except (TypeError, ValueError):
        size = 68
    size = min(300, max(12, size))
    font_path = resolve_font(font_name) or resolve_font("msyh.ttc") or resolve_font("arialbd.ttf")
    if font_path is not None:
        font = _load_font(str(font_path), size)
    else:
        font = ImageFont.load_default(size)
    left, top, right, bottom = font.getbbox(text)
    text_w, text_h = right - left, bottom - top
    if text_w <= 0 or text_h <= 0:
        return
    ink = Image.new("L", (text_w, text_h), 0)
    ImageDraw.Draw(ink).text((-left, -top), text, font=font, fill=255)
    max_width = max(1, canvas.width - 2 * _WATERMARK_MARGIN)
    if text_w > max_width:
        scale = max_width / text_w
        ink = ink.resize((max_width, max(1, round(text_h * scale))),
                         Image.Resampling.LANCZOS)
    width, height = ink.size
    x = (canvas.width - width) // 2
    try:
        position_y = min(1.0, max(0.0, float(watermark.get("position_y", 0.5))))
    except (TypeError, ValueError):
        position_y = 0.5
    y = round(canvas.height * position_y - height / 2)
    y = min(max(y, 0), max(0, canvas.height - height))
    try:
        color = ImageColor.getrgb(str(watermark.get("color") or "#FFFFFF"))
    except ValueError:
        color = (255, 255, 255)
    canvas.paste(Image.new("RGB", ink.size, color), (x, y), ink)


def _detail_options(detail: dict | None) -> tuple[str, tuple[int, int]]:
    """取出细节图背景色与上下留白；非法值回落默认。"""
    raw = detail if isinstance(detail, dict) else {}
    bg = str(raw.get("background") or "").strip()
    if not _COLOR_RE.match(bg):
        bg = _DEFAULT_DETAIL_BG
    bg = bg.upper()

    def padding(key: str) -> int:
        value = raw.get(key, _DEFAULT_DETAIL_PADDING)
        if isinstance(value, bool):
            return _DEFAULT_DETAIL_PADDING
        if isinstance(value, int):
            number = value
        elif isinstance(value, float) and value.is_integer():
            number = int(value)
        elif isinstance(value, str):
            text = value.strip()
            if not (text.isascii() and text.isdigit() and len(text) <= 4):
                return _DEFAULT_DETAIL_PADDING
            number = int(text)
        else:
            return _DEFAULT_DETAIL_PADDING
        if 0 <= number <= _DETAIL_PADDING_MAX:
            return number
        return _DEFAULT_DETAIL_PADDING

    return bg, (padding("padding_top"), padding("padding_bottom"))


def detail_padding(detail: dict | None) -> tuple[int, int]:
    """读取配置中的上下留白（默认各 10px），供 1:1 排版与 3:4 成品共用。"""
    return _detail_options(detail)[1]


def _corner_color(rgb: np.ndarray) -> np.ndarray:
    """四角小方块的逐通道中位色，作为当前背景色。"""
    height, width = rgb.shape[:2]
    bh = max(1, int(height * _CORNER_RATIO))
    bw = max(1, int(width * _CORNER_RATIO))
    corners = np.concatenate(
        [rgb[:bh, :bw], rgb[:bh, -bw:], rgb[-bh:, :bw], rgb[-bh:, -bw:]], axis=0
    ).reshape(-1, 3)
    return np.median(corners, axis=0).astype(np.float32)


def _uniform_border(rgb: np.ndarray) -> bool:
    """四角与边缘环颜色足够均匀时返回 True；否则视为满幅/紧裁面料。

    这是是否执行背景统一的守卫条件；实际背景色在主体掩膜之外统计，
    避免四角/边缘的阴影或局部偏色直接决定整幅背景的平移量。
    """
    height, width = rgb.shape[:2]
    bh = max(1, int(height * _CORNER_RATIO))
    bw = max(1, int(width * _CORNER_RATIO))
    corners = [rgb[:bh, :bw], rgb[:bh, -bw:], rgb[-bh:, :bw], rgb[-bh:, -bw:]]
    medians = np.array([
        np.median(part.reshape(-1, 3), axis=0) for part in corners
    ], dtype=np.float32)
    if float(np.ptp(medians, axis=0).max()) > _BACKGROUND_UNIFORM_TOLERANCE:
        return False
    reference = np.median(np.concatenate(
        [part.reshape(-1, 3) for part in corners], axis=0), axis=0
    ).astype(np.float32)
    ring = max(1, int(min(height, width) * _BORDER_RATIO))
    border = np.concatenate([
        rgb[:ring, :].reshape(-1, 3), rgb[-ring:, :].reshape(-1, 3),
        rgb[:, :ring].reshape(-1, 3), rgb[:, -ring:].reshape(-1, 3),
    ], axis=0).astype(np.float32)
    deviation = np.abs(border - reference).max(axis=1)
    return float(np.percentile(deviation, 90)) <= _BACKGROUND_UNIFORM_TOLERANCE


def _background_outside_subject(
    rgb: np.ndarray, mask: np.ndarray
) -> np.ndarray | None:
    """主体掩膜外背景像素的逐通道中位色；排除紧邻主体的抗锯齿/光晕过渡带。

    背景候选不足（主体占满画面）时返回 None。
    """
    if _BACKGROUND_HALO > 0:
        kernel = np.ones((_BACKGROUND_HALO * 2 + 1,) * 2, np.uint8)
        protected = cv2.dilate(mask.astype(np.uint8), kernel) > 0
    else:
        protected = mask.astype(bool)
    background = ~protected
    if int(background.sum()) < max(64, int(mask.size * 0.02)):
        return None
    return np.median(rgb[background], axis=0).astype(np.float32)


def _unify_background(img: Image.Image, target: tuple[int, int, int]) -> Image.Image:
    """把主体外的背景按当前底色整体平移到目标色，保留主体与阴影层次。

    当前底色取主体掩膜外背景像素的中位色（排除主体边缘过渡带）：
    无主体（满幅面料特写）或边缘颜色不均匀（紧裁衣身/面料）时原样返回，
    不误改面料像素。
    """
    rgb = np.asarray(img.convert("RGB"))
    if not _uniform_border(rgb):
        return img.convert("RGB")
    mask = segment.segment_subject(img)
    if not mask.any():
        return img.convert("RGB")
    current = _background_outside_subject(rgb, mask)
    if current is None:
        return img.convert("RGB")
    delta = np.array(target, dtype=np.float32) - current
    arr = rgb.astype(np.float32)
    background = ~mask
    arr[background] = np.clip(arr[background] + delta, 0.0, 255.0)
    return Image.fromarray(np.round(arr).astype(np.uint8))


def render_detail(src: Path, out: Path, bg: str, watermark: dict, rule: dict,
                  padding: tuple[int, int] = (0, 0),
                  unify_background: bool = True) -> Path:
    """源图按主体居中裁 1:1 → 统一背景色 → 上下留纯白边 → 叠水印。

    细节图精修产物已是 1200×1200 时不做裁切，只统一背景并叠水印；
    源图不是方形时按主体 bbox 中心取窗口，保证本张要展示的部位不被居中裁掉。
    unify_background 为假（无背景材质特写）时不改动原图颜色。
    """
    w, h = rule["canvas"]
    pad_top = max(0, int(padding[0]))
    pad_bottom = max(0, int(padding[1]))
    content_h = max(1, h - pad_top - pad_bottom)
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
    square = rgb.crop((left, top, left + side, top + side))
    content = ImageOps.fit(square, (w, content_h), Image.Resampling.LANCZOS)
    if unify_background:
        bg_rgb = ImageColor.getrgb(bg)
        content = _unify_background(content, bg_rgb)
    # 留白边固定纯白，不随细节图背景色变化
    base = imaging.detail_canvas(content, (w, h), (pad_top, pad_bottom))
    _draw_watermark(base, watermark, rule)
    return _save(base, out, rule["dpi"])


def render_white_main(png: Path, out: Path, rule: dict) -> Path:
    """抠图主体高占比约 0.65 居中贴白底，不画字。"""
    w, h = rule["canvas"]
    subject = _fit_within(_subject_rgba(png), w, round(h * _SUBJECT_HEIGHT_RATIO))
    base = Image.new("RGB", (w, h), ImageColor.getrgb(rule["backgrounds"]["white"]))
    base.paste(subject, ((w - subject.width) // 2, (h - subject.height) // 2), subject)
    return _save(base, out, rule["dpi"])


def render_single_main(png: Path, out: Path, bg: str, watermark: dict, rule: dict) -> Path:
    """主体居中单主图；保留水印绘制能力，当前主流程未调用。"""
    w, h = rule["canvas"]
    center_y = round(h * min(1.0, max(0.0, float(watermark.get("position_y", 0.5)))))
    subject = _fit_within(_subject_rgba(png), w, round(h * _SUBJECT_HEIGHT_RATIO))
    base = Image.new("RGB", (w, h), ImageColor.getrgb(bg))
    base.paste(subject, ((w - subject.width) // 2, round(center_y - subject.height / 2)), subject)
    _draw_watermark(base, watermark, rule)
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
               rule: dict, watermark: dict, detail: dict | None = None) -> list[Path]:
    """细节图统一背景色与上下留白排版为 细节图-1..N；main_png 非 None 时白底图续编（纯白无水印）。

    material 参数当前未使用：功能图不在此产出，由调用方另行调用 render_feature_collage。
    main_png 为 None 时只返回细节图；单主图同样由调用方产出。
    detail 为 config.yaml 的 detail 段：background / padding_top / padding_bottom。
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []
    bg, padding = _detail_options(detail)
    if refined.assets:
        # 按版本：细节图逐版各出一张 1200，背景统一为客户配置色
        for asset in refined.assets:
            if asset.kind != "detail":
                continue
            outputs.append(render_detail(
                asset.path, out_dir / f"{asset.path.stem}.jpg", bg, watermark, rule,
                padding=padding,
                unify_background=bool(getattr(asset, "has_background", True))))
        return outputs
    for index, src in enumerate(refined.detail_jpgs, start=1):
        outputs.append(render_detail(src, out_dir / f"细节图-{index}.jpg", bg,
                                     watermark, rule, padding=padding))
    if refined.main_png is not None:
        white_index = len(refined.detail_jpgs) + 1
        outputs.append(render_white_main(refined.main_png,
                                         out_dir / f"细节图-{white_index}.jpg", rule))
    return outputs
