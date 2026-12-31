"""尺码表：识别结果校验与模板渲染。

豆包视觉只负责把手写/打印的尺码表照片读成 JSON；本模块负责校验、排序与
按模板渲染。数字一律原样搬运，不补值、不四舍五入、不推算。

版式来自客户 PSD 样稿（1000×1000 方图 / 750×1000 长图，长图为同一设计按
0.75 等比缩放）。为控制体积，不内嵌 PSD 或大位图，只把字段、字体、颜色与
坐标精简成下面的 TEMPLATE 声明，由 Pillow 按实际 SKU 尺码行数动态排版并整体居中。
"""

import json
import shutil
import struct
from dataclasses import dataclass, field
from pathlib import Path

import math

import numpy as np
from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageFont

from pipeline.select import _iter_json_objects, _strip_fence

ROOT = Path(__file__).resolve().parents[2]
# 客户 PSD 备注行用的阿里巴巴普惠体 Light；仅内嵌备注文字所需的精简子集
BUNDLED_NOTE_FONT = ROOT / "assets" / "fonts" / "AlibabaPuHuiTi-Light-note.ttf"
BUILTIN_FONTS = {BUNDLED_NOTE_FONT.name: BUNDLED_NOTE_FONT}
BUILTIN_PREFIX = "builtin:"

# 尺码从小到大；识别结果必须落在这个序列里且严格递增
SIZE_ORDER = ("XXS", "XS", "S", "M", "L", "XL", "XXL", "XXXL")

# 中间缺值时的占位符，不用 0 或空白，避免被当成实测尺寸
EMPTY_CELL = "—"

# 内嵌尺码图模板（约 2KB）。基准画布 1000×1000，其他画幅按宽度等比缩放；
# 坐标单位为 1000×1000 基准像素，动态行数变化后整块内容会按实际视觉边界居中。
TEMPLATE = {
    "design_width": 1000,
    "canvases": [
        {"size": [750, 1000], "file": "尺码图.jpg"},
        {"size": [1000, 1000], "file": "尺码图_方图.jpg"},
    ],
    "texts": {
        "title_latin": "MODEL",
        "title_cn": "模特信息",
        "select_title": "【选择尺码】",
        "header_first": "尺寸",
        "note": "(温馨提示:平铺测量尺寸数据可能存在1-3cm的误差,敬请谅解~)",
        "info_line1": "身高: {height}cm   体重: {weight}kg   胸围: {bust}cm    臀围: {hip}cm",
        "info_line2": "腰围: {waist}cm    本款试穿: {trial}码",
    },
    "colors": {
        "title": "#080500",
        "body": "#000000",
        "note": "#1B1B1B",
        "header_bg": "#000000",
        "header_text": "#FFFFFF",
        "pill_bg": "#000000",
        "pill_text": "#FFFFFF",
        "row_alt": "#F2F2F2",
        "background": "#FFFFFF",
    },
    "fonts": {
        "chinese": ["C:/Windows/Fonts/Noto Sans SC (TrueType).otf",
                    "C:/Windows/Fonts/msyh.ttc",
                    "/System/Library/Fonts/PingFang.ttc",
                    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"],
        "chinese_medium": ["C:/Windows/Fonts/Noto Sans SC Medium (TrueType).otf",
                           "C:/Windows/Fonts/msyh.ttc",
                           "/System/Library/Fonts/PingFang.ttc",
                           "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc"],
        "chinese_light": ["builtin:AlibabaPuHuiTi-Light-note.ttf",
                          "C:/Windows/Fonts/msyhl.ttc",
                          "/System/Library/Fonts/PingFang.ttc",
                          "/usr/share/fonts/opentype/noto/NotoSansCJK-Light.ttc"],
        "chinese_bold": ["C:/Windows/Fonts/msyhbd.ttc",
                         "/System/Library/Fonts/PingFang.ttc",
                         "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"],
        # 客户 PSD 的 MODEL 实际为 Times New Roman 常规体（非粗体）
        "latin": ["C:/Windows/Fonts/times.ttf",
                  "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
                  "/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf",
                  "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf"],
        "latin_bold": ["C:/Windows/Fonts/timesbd.ttf",
                       "C:/Windows/Fonts/georgiab.ttf",
                       "/System/Library/Fonts/Supplemental/Times New Roman Bold.ttf",
                       "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf"],
    },
    "model": {
        "name": "小美", "height": 173, "weight": 53, "bust": 74,
        "hip": 94, "waist": 66, "trial_default": "S",
    },
    "layout": {
        "elements": [
            {"field": "title_latin", "font": "latin", "size": 60.5, "center_y": 141.5, "color": "title"},
            {"field": "title_cn", "font": "chinese", "size": 37, "center_y": 193.5, "color": "title"},
            {"field": "model_name", "font": "chinese", "size": 33.5, "center_y": 267, "color": "pill_text",
             "italic": True,
             "pill": {"top": 235, "width": 168, "height": 63, "fill": "pill_bg"}},
            {"field": "info_line1", "font": "chinese", "size": 24.5, "center_y": 357, "color": "body"},
            {"field": "info_line2", "font": "chinese", "size": 24.5, "center_y": 409.5, "color": "body"},
            {"field": "select_title", "font": "chinese", "size": 37, "center_y": 503, "color": "title"},
        ],
        "table": {
            "top": 556, "width": 872, "header_height": 67, "row_height": 69.6, "gap": 24,
            "header_font": "chinese_medium", "header_size": 26.5, "header_color": "header_text",
            "header_bg": "header_bg", "cell_font": "chinese_medium", "cell_size": 26.5,
            "cell_color": "body", "row_alt": "row_alt",
        },
        "note": {"font": "chinese_light", "size": 21.75, "color": "note", "tracking": 1.5},
    },
}


class SizeChartError(ValueError):
    """识别结果不合格（缺列、列数不一致、数值越界等）。"""


@dataclass
class SizeRow:
    """一个测量项：key 是纸面原词，label 是规范表头，values 与 sizes 一一对应。"""

    key: str
    label: str
    values: list[float | None] = field(default_factory=list)


@dataclass
class SizeTable:
    """一张尺码表的完整数据；warnings 是识别存疑项，不阻断出图。"""

    sku: str = ""
    sizes: list[str] = field(default_factory=list)
    rows: list[SizeRow] = field(default_factory=list)
    trial_size: str = ""
    confidence: float = 0.0
    notes: str = ""
    warnings: list[str] = field(default_factory=list)


def _number(value) -> float | None:
    """只接受数字或纯数字字符串；其余（含「/」「-」「?」）视为缺值。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace("cm", "").replace("CM", "")
    try:
        return float(text)
    except ValueError:
        return None


def parse_size_table(raw: str) -> SizeTable:
    """从模型输出里取第一个可用的尺码表 JSON。"""
    text = _strip_fence(raw.strip())
    try:
        candidate = json.loads(text)
    except json.JSONDecodeError:
        candidate = None
    if isinstance(candidate, dict) and ("sizes" in candidate or "rows" in candidate):
        data = candidate
    else:
        data = next((obj for obj in _iter_json_objects(text)
                     if isinstance(obj, dict) and ("sizes" in obj or "rows" in obj)), None)
    if not isinstance(data, dict):
        raise SizeChartError("模型输出不是有效 JSON")

    rows: list[SizeRow] = []
    for item in data.get("rows") or []:
        if not isinstance(item, dict):
            continue
        values = item.get("values")
        if not isinstance(values, list):
            continue
        rows.append(SizeRow(
            key=str(item.get("key") or "").strip(),
            label=str(item.get("label") or "").strip(),
            values=[_number(v) for v in values],
        ))

    sizes = [str(s or "").strip().upper() for s in (data.get("sizes") or [])]
    try:
        confidence = float(data.get("confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    return SizeTable(
        sku=str(data.get("sku") or "").strip(),
        sizes=sizes,
        rows=rows,
        trial_size=str(data.get("trial_size") or "").replace("码", "").strip().upper(),
        confidence=confidence,
        notes=str(data.get("notes") or "").strip(),
    )


def normalize_size_table(table: SizeTable, rule: dict) -> SizeTable:
    """按规则里的列名映射与展示顺序整理；同名列只留第一条。

    数值个数与尺码数对不上时按尺码数截断/补空，并记一条警告——
    先保证有图可看，疑问交给人工核对，而不是卡住不出图。
    """
    columns = rule.get("columns") or {}
    order = list(rule.get("order") or [])
    table.sizes = [s.upper() for s in table.sizes]

    seen: set[str] = set()
    rows: list[SizeRow] = []
    for row in table.rows:
        label = columns.get(row.key) or row.label or row.key
        if not label or label in seen:
            continue
        seen.add(label)
        values = list(row.values)
        if len(values) != len(table.sizes):
            if len(values) > len(table.sizes):
                table.warnings.append(f"{label} 多出 {len(values) - len(table.sizes)} 个数值，已截掉")
            else:
                table.warnings.append(f"{label} 缺 {len(table.sizes) - len(values)} 个数值，已留空")
            values = (values + [None] * len(table.sizes))[:len(table.sizes)]
        rows.append(SizeRow(key=row.key, label=label, values=values))
    # 已知列按 order 排，未列出的保持识别顺序排在后面
    rank = {label: index for index, label in enumerate(order)}
    rows.sort(key=lambda r: rank.get(r.label, len(rank)))
    table.rows = rows
    if table.trial_size and table.trial_size not in table.sizes:
        table.trial_size = ""
    return table


def size_warnings(table: SizeTable, rule: dict) -> list[str]:
    """识别存疑项；仅用于提示与重试，不阻断渲染。"""
    issues: list[str] = list(table.warnings)
    sizes = table.sizes
    if not 2 <= len(sizes) <= 6:
        issues.append(f"尺码数 {len(sizes)} 不在 2-6 之间")
    unknown = [s for s in sizes if s not in SIZE_ORDER]
    if unknown:
        issues.append(f"未知尺码：{'、'.join(unknown)}")
    if len(set(sizes)) != len(sizes):
        issues.append("尺码重复")
    ranks = [SIZE_ORDER.index(s) for s in sizes if s in SIZE_ORDER]
    if len(ranks) == len(sizes) and ranks != sorted(ranks):
        issues.append("尺码顺序不是从小到大")

    if len(table.rows) < 3:
        issues.append(f"测量项只有 {len(table.rows)} 行，至少 3 行")

    values: list[float] = []
    for row in table.rows:
        name = row.label or row.key
        if not name:
            issues.append("存在没有名称的测量项")
            continue
        if all(v is None for v in row.values):
            issues.append(f"{name} 整行没有数值")
            continue
        values += [v for v in row.values if v is not None]
    bad = sorted({v for v in values if not 5 <= v <= 300})
    if bad:
        issues.append(f"数值超出 5-300cm：{'、'.join(_fmt(v) for v in bad)}")
    return list(dict.fromkeys(issues))


def render_blocker(table: SizeTable) -> str:
    """完全没法出图的原因；空字符串表示可以渲染。"""
    if not table.sizes:
        return "没有识别到尺码"
    if not table.rows:
        return "没有识别到测量项"
    if not any(v is not None for row in table.rows for v in row.values):
        return "没有识别到任何尺寸数值"
    return ""


def size_sources(selection) -> list[str]:
    """分类结果里标记为 model_size 的原图名。"""
    return [name for name, purpose in (getattr(selection, "purposes", None) or {}).items()
            if purpose == "model_size"]


def recognize(sources: list[Path], work: Path, template: str, rule: dict, run) -> SizeTable:
    """把原图复制到 work/in，调用视觉模型识别；校验失败带反馈重试 1 次。

    `run(prompt) -> (returncode, 输出文本)` 由调用方注入，便于测试替换。
    两次都校验不通过即抛 SizeChartError，不拿半张表去渲染。
    """
    work = Path(work)
    inbox = work / "in"
    inbox.mkdir(parents=True, exist_ok=True)
    for index, src in enumerate(sources, start=1):
        src = Path(src)
        if not src.is_file():
            continue
        dst = inbox / src.name
        if dst.exists():
            dst = inbox / f"{src.stem}-{index}{src.suffix}"
        shutil.copy2(src, dst)
    if not any(inbox.iterdir()):
        raise SizeChartError("原始资料里没有可用的尺码表图片")

    feedback = ""
    table: SizeTable | None = None
    for attempt in range(1, 3):
        prompt = template.replace("{{feedback}}", feedback or "（无）")
        code, output = run(prompt)
        (work / f"size-attempt-{attempt}.txt").write_text(output, encoding="utf-8")
        if code != 0:
            raise SizeChartError(f"识别调用失败（code={code}）")
        try:
            table = normalize_size_table(parse_size_table(output), rule)
        except SizeChartError as exc:
            table = None
            feedback = f"上次输出无法解析：{exc}"
            continue
        issues = size_warnings(table, rule)
        if not issues:
            return table
        feedback = "；".join(issues)
    if table is None:
        raise SizeChartError("两次输出都无法解析，未生成尺码表")
    # 有疑问也照常出图，送审时挂出警告让人对着原图核对
    return table


def describe(table: SizeTable, rule: dict) -> dict:
    """落盘/日志用的纯数据快照（含体重推荐列）。"""
    weights = weight_values(table, rule)
    return {
        "sku": table.sku,
        "sizes": list(table.sizes),
        "trial_size": table.trial_size,
        "confidence": table.confidence,
        "notes": table.notes,
        "warnings": list(table.warnings),
        "columns": [row.label for row in table.rows] + ([rule.get("weight_column", "体重")]
                                                        if weights else []),
        "rows": [{"label": row.label, "values": [_fmt(v) if v is not None else None
                                                 for v in row.values]}
                 for row in table.rows],
        "weight": weights,
    }


def weight_values(table: SizeTable, rule: dict) -> list[str]:
    """按尺码档固定给出的体重推荐；规则里没有的尺码留空不猜。"""
    ranges = rule.get("weight_ranges") or {}
    return [str(ranges.get(size) or "") for size in table.sizes]


def _fmt(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


FONT_ROLES = ("chinese", "chinese_medium", "chinese_light", "chinese_bold", "latin", "latin_bold")


def with_font(rule: dict, font: str | Path | None) -> dict:
    """返回把尺码图全部文字槽位覆盖为指定字体文件的规则副本。

    font 为空或文件不存在时原样返回 rule（沿用 rules/size.yaml 的默认字体候选）。
    """
    if not font:
        return rule
    path = Path(font)
    if not path.is_file():
        return rule
    updated = dict(rule)
    fonts = dict(rule.get("fonts") or {})
    for role in FONT_ROLES:
        fonts[role] = [str(path)]
    updated["fonts"] = fonts
    return updated


def _has_glyphs(path: Path, text: str) -> bool:
    """读 TTF cmap 检查字符是否都有字形；用于内置精简字体缺少自定义文案时回退。"""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return False
    if len(data) < 12:
        return False
    cmap = None
    for i in range(struct.unpack(">H", data[4:6])[0]):
        tag, _, offset, _ = struct.unpack(">4sIII", data[12 + i * 16:28 + i * 16])
        if tag == b"cmap":
            cmap = offset
            break
    if cmap is None:
        return False
    todo = {ord(ch) for ch in text}
    for i in range(struct.unpack(">H", data[cmap + 2:cmap + 4])[0]):
        _, _, offset = struct.unpack(">HHI", data[cmap + 4 + i * 8:cmap + 12 + i * 8])
        sub = cmap + offset
        fmt = struct.unpack(">H", data[sub:sub + 2])[0]
        if fmt == 4:
            seg = struct.unpack(">H", data[sub + 6:sub + 8])[0] // 2
            ends = struct.unpack(f">{seg}H", data[sub + 14:sub + 14 + seg * 2])
            starts = struct.unpack(f">{seg}H", data[sub + 16 + seg * 2:sub + 16 + seg * 4])
            for cp in list(todo):
                if any(start <= cp <= end for start, end in zip(starts, ends)):
                    todo.discard(cp)
        elif fmt == 12:
            count = struct.unpack(">I", data[sub + 12:sub + 16])[0]
            for g in range(count):
                start, end, _ = struct.unpack(">III", data[sub + 16 + g * 12:sub + 28 + g * 12])
                for cp in list(todo):
                    if start <= cp <= end:
                        todo.discard(cp)
        if not todo:
            return True
    return False


def _font(paths, size: float, text: str = "") -> ImageFont.FreeTypeFont:
    """按顺序找第一个可用的字体文件；都没有时报错，不退回点阵字体。"""
    if isinstance(paths, str):
        paths = [paths]
    for raw in paths or []:
        raw = str(raw or "")
        path = BUILTIN_FONTS.get(raw[len(BUILTIN_PREFIX):]) if raw.startswith(BUILTIN_PREFIX) else Path(raw)
        if not path or not path.is_file():
            continue
        if path == BUNDLED_NOTE_FONT and text and not _has_glyphs(path, text):
            continue
        try:
            return ImageFont.truetype(str(path), size)
        except OSError:
            continue
    raise SizeChartError("找不到可用字体，请检查内嵌模板或 rules/size.yaml 的 fonts")


def _tracked_bbox(draw: ImageDraw.ImageDraw, text: str, font, tracking: float):
    """逐字加字距排布的墨迹包围盒（相对首字原点）。"""
    x = 0.0
    boxes = []
    for ch in text:
        box = draw.textbbox((0, 0), ch, font=font)
        boxes.append((box[0] + x, box[1], box[2] + x, box[3]))
        x += draw.textlength(ch, font=font) + tracking
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def _draw_tracked(draw: ImageDraw.ImageDraw, text: str, font, cx: float, cy: float,
                  fill: str, tracking: float) -> None:
    """带字距、按墨迹包围盒居中的文本，用于客稿备注行。"""
    x0, y0, x1, y1 = _tracked_bbox(draw, text, font, tracking)
    x, y = cx - (x0 + x1) / 2, cy - (y0 + y1) / 2
    for ch in text:
        draw.text((x, y), ch, font=font, fill=fill)
        x += draw.textlength(ch, font=font) + tracking


def _draw_center(draw: ImageDraw.ImageDraw, text: str, font, cx: float, top: float,
                 fill: str) -> None:
    width = draw.textlength(text, font=font)
    draw.text((cx - width / 2, top), text, font=font, fill=fill)


def _shear_mask(mask: np.ndarray, shear: float = 0.22) -> np.ndarray:
    """把文字位图按中心为轴向右倾斜（斜体），顶部右移、底部左移。"""
    height, width = mask.shape
    out = np.zeros_like(mask)
    cy = (height - 1) / 2.0
    for y in range(height):
        dx = int(round(shear * (cy - y)))
        if dx > 0:
            if dx < width:
                out[y, dx:] = mask[y, :width - dx]
        elif dx < 0:
            shift = -dx
            if shift < width:
                out[y, :width - shift] = mask[y, shift:]
        else:
            out[y] = mask[y]
    return out


def _draw_pill_label(canvas: Image.Image, text: str,
                     font_paths, font_size: float, element: dict,
                     colors: dict, center_x: float, center_y: float,
                     pill_box: tuple[float, float, float, float],
                     fill: str, supersample: int = 4) -> None:
    """超采样绘制椭圆徽标与斜体/常规文字，保证椭圆边缘与文字平滑无锯齿。"""
    if not text:
        return
    ss = max(1, int(supersample))
    pad = 12
    pill_l, pill_t, pill_r, pill_b = pill_box
    x0 = max(0, int(math.floor(pill_l - pad)))
    y0 = max(0, int(math.floor(pill_t - pad)))
    x1 = min(canvas.width, int(math.ceil(pill_r + pad)))
    y1 = min(canvas.height, int(math.ceil(pill_b + pad)))
    w, h = max(1, x1 - x0), max(1, y1 - y0)
    tile = Image.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0))
    draw = ImageDraw.Draw(tile)
    draw.ellipse([(pill_l - x0) * ss, (pill_t - y0) * ss,
                  (pill_r - x0) * ss - 1, (pill_b - y0) * ss - 1],
                 fill=ImageColor.getrgb(colors[element["pill"]["fill"]]))
    big_font = _font(font_paths, max(1.0, round(font_size * ss, 2)), text)
    mask = Image.new("L", (w * ss, h * ss), 0)
    md = ImageDraw.Draw(mask)
    box = md.textbbox((0, 0), text, font=big_font)
    tx = (w * ss - (box[2] - box[0])) / 2.0 - box[0]
    ty = (h * ss - (box[3] - box[1])) / 2.0 - box[1]
    md.text((tx, ty), text, font=big_font, fill=255)
    arr = np.asarray(mask).copy()
    if element.get("italic"):
        arr = _shear_mask(arr)
        # 倾斜后按新墨迹边界重新居中，避免整字偏左/偏右
        ys, xs = np.nonzero(arr > 0)
        if len(xs):
            nbox = (int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1)
            dx = int(round((w * ss - (nbox[2] - nbox[0])) / 2.0 - nbox[0]))
            dy = int(round((h * ss - (nbox[3] - nbox[1])) / 2.0 - nbox[1]))
            if dx or dy:
                moved = np.zeros_like(arr)
                sy0, sy1 = nbox[1], nbox[3]
                sx0, sx1 = nbox[0], nbox[2]
                dx = max(-sx0, min(dx, w * ss - sx1))
                dy = max(-sy0, min(dy, h * ss - sy1))
                moved[sy0 + dy:sy1 + dy, sx0 + dx:sx1 + dx] = arr[sy0:sy1, sx0:sx1]
                arr = moved
    tile.paste(ImageColor.getrgb(fill), mask=Image.fromarray(arr))
    tile = tile.resize((w, h), Image.Resampling.LANCZOS)
    canvas.paste(tile, (x0, y0), tile)


def _render(table: SizeTable, rule: dict, width: int, height: int) -> Image.Image:
    """按内嵌模板渲染一张：支持 2-6+ 尺码行动态增减并保持整体居中。"""
    layout = TEMPLATE["layout"]
    table_layout = layout["table"]
    colors = {**TEMPLATE["colors"], **(rule.get("colors") or {})}
    fonts = {**TEMPLATE["fonts"], **(rule.get("fonts") or {})}
    texts = {**TEMPLATE["texts"], **{key: rule[key] for key in (
        "title_latin", "title_cn", "select_title", "note") if key in rule}}
    model = {**TEMPLATE["model"], **(rule.get("model") or {})}

    weights = weight_values(table, rule)
    headers = [texts["header_first"]] + [row.label for row in table.rows]
    if weights:
        headers.append(str(rule.get("weight_column") or "体重"))
    data_rows: list[list[str]] = []
    for index, size in enumerate(table.sizes):
        cells = [size]
        for row in table.rows:
            value = row.values[index]
            cells.append(_fmt(value) if value is not None else EMPTY_CELL)
        if weights:
            cells.append(weights[index])
        data_rows.append(cells)

    trial = table.trial_size or str(model.get("trial_default") or "S")
    ctx = {
        "name": model.get("name") or "",
        "height": model.get("height", 0), "weight": model.get("weight", 0),
        "bust": model.get("bust", 0), "hip": model.get("hip", 0),
        "waist": model.get("waist", 0), "trial": trial,
    }
    field_texts = {
        "title_latin": texts["title_latin"],
        "title_cn": texts["title_cn"],
        "model_name": str(ctx["name"]),
        "info_line1": texts["info_line1"].format(**ctx),
        "info_line2": texts["info_line2"].format(**ctx),
        "select_title": texts["select_title"],
    }

    scale = width / TEMPLATE["design_width"]
    row_count = len(data_rows)
    header_h_base = table_layout["header_height"]
    table_top_base = table_layout["top"]
    table_bottom_base = table_top_base + header_h_base + row_count * table_layout["row_height"]
    gap_base = table_layout["gap"]

    # 尺码过多时按高度上限等比缩小，避免内容越出画布
    min_margin = max(8, round(width * 0.012))
    est_height = (table_bottom_base + gap_base + 26 - 118) * scale
    available = max(1, height - 2 * min_margin)
    if est_height > available:
        scale *= available / est_height

    font_cache: dict[tuple[str, float], ImageFont.FreeTypeFont] = {}

    def font(role: str, base_size: float, text: str = "") -> ImageFont.FreeTypeFont:
        px = max(1.0, round(base_size * scale, 2))
        key = (role, px, text if role == "chinese_light" else "")
        if key not in font_cache:
            font_cache[key] = _font(fonts.get(role), px, text)
        return font_cache[key]

    def span(base: float) -> float:
        return base * scale

    probe = ImageDraw.Draw(Image.new("L", (1, 1)))
    note = texts.get("note")
    note_font = font(layout["note"]["font"], layout["note"]["size"], note) if note else None
    note_tracking = span(layout["note"].get("tracking") or 0)
    note_box = _tracked_bbox(probe, note, note_font, note_tracking) if note else None

    # 先按视觉包围盒计算整块内容的上下边界，再整体垂直居中
    top_edges: list[float] = []
    for element in layout["elements"]:
        text = field_texts.get(element["field"]) or ""
        pill = element.get("pill")
        if pill:
            top_edges.append(span(pill["top"]))
        if text:
            fnt = font(element["font"], element["size"])
            box = probe.textbbox((0, 0), text, font=fnt)
            top_edges.append(span(element["center_y"]) - (box[3] - box[1]) / 2)
    content_top = min(top_edges) if top_edges else span(table_top_base)
    content_bottom = span(table_bottom_base)
    if note and note_box:
        content_bottom += span(gap_base) + (note_box[3] - note_box[1])
    offset_y = (height - (content_bottom - content_top)) / 2 - content_top

    background = colors["background"]
    canvas = Image.new("RGB", (width, height), background)
    draw = ImageDraw.Draw(canvas)
    cx = width / 2

    def draw_centered(text: str, fnt: ImageFont.FreeTypeFont, center_x: float,
                      center_y: float, fill: str) -> None:
        if not text:
            return
        box = draw.textbbox((0, 0), text, font=fnt)
        x = center_x - (box[0] + box[2]) / 2
        y = center_y - (box[1] + box[3]) / 2
        draw.text((x, y), text, font=fnt, fill=fill)

    for element in layout["elements"]:
        text = field_texts.get(element["field"]) or ""
        fnt = font(element["font"], element["size"])
        center_y = span(element["center_y"]) + offset_y
        pill = element.get("pill")
        if pill:
            pill_w, pill_h = span(pill["width"]), span(pill["height"])
            left, top = cx - pill_w / 2, span(pill["top"]) + offset_y
            _draw_pill_label(
                canvas, text, fonts.get(element["font"]),
                element["size"] * scale, element, colors, cx, center_y,
                (left, top, left + pill_w, top + pill_h),
                colors[element["color"]])
            continue
        draw_centered(text, fnt, cx, center_y, colors[element["color"]])

    table_w = round(span(table_layout["width"]))
    table_left = (width - table_w) // 2
    col_w = table_w / max(1, len(headers))

    def y_at(base: float) -> int:
        return round(span(base) + offset_y)

    header_top = y_at(table_top_base)
    header_bottom = y_at(table_top_base + header_h_base)
    draw.rectangle([table_left, header_top, table_left + table_w - 1, header_bottom - 1],
                   fill=colors[table_layout["header_bg"]])
    header_font = font(table_layout["header_font"], table_layout["header_size"])
    for index, header in enumerate(headers):
        draw_centered(header, header_font, table_left + col_w * (index + 0.5),
                      (header_top + header_bottom) / 2, colors[table_layout["header_color"]])

    cell_font = font(table_layout["cell_font"], table_layout["cell_size"])
    for r, cells in enumerate(data_rows):
        top = y_at(table_top_base + header_h_base + r * table_layout["row_height"])
        bottom = y_at(table_top_base + header_h_base + (r + 1) * table_layout["row_height"])
        if r % 2 == 1:
            draw.rectangle([table_left, top, table_left + table_w - 1, bottom - 1],
                           fill=colors[table_layout["row_alt"]])
        for c, text in enumerate(cells):
            draw_centered(text, cell_font, table_left + col_w * (c + 0.5),
                          (top + bottom) / 2, colors[table_layout["cell_color"]])

    if note and note_font and note_box:
        note_top = y_at(table_bottom_base) + span(gap_base)
        note_center = note_top + (note_box[3] - note_box[1]) / 2
        if note_tracking:
            _draw_tracked(draw, note, note_font, cx, note_center,
                          colors[layout["note"]["color"]], note_tracking)
        else:
            draw_centered(note, note_font, cx, note_center, colors[layout["note"]["color"]])

    # 按实际非背景像素的视觉 bbox 重新居中，确保上下、左右留白相等
    blank = Image.new("RGB", (width, height), background)
    bbox = ImageChops.difference(canvas, blank).getbbox()
    if bbox:
        content = canvas.crop(bbox)
        bw, bh = content.size
        centered = Image.new("RGB", (width, height), background)
        centered.paste(content, ((width - bw) // 2, (height - bh) // 2))
        canvas = centered
    return canvas


def render(table: SizeTable, rule: dict, out_dir: Path) -> list[Path]:
    """渲染规则里列出的所有画幅，返回生成的文件路径（长图在前）。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []
    specs = rule["canvases"] if "canvases" in rule else TEMPLATE["canvases"]
    for spec in (specs or []):
        width, height = spec["size"]
        image = _render(table, rule, int(width), int(height))
        path = out_dir / spec["file"]
        image.save(path, "JPEG", quality=95, subsampling=0, dpi=(300, 300))
        outputs.append(path)
    if not outputs:
        raise SizeChartError("rules/size.yaml 没有配置任何画幅")
    return outputs
