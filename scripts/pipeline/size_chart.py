"""尺码表：识别结果校验与模板渲染。

豆包视觉只负责把手写/打印的尺码表照片读成 JSON；本模块负责校验、排序与
按模板渲染。数字一律原样搬运，不补值、不四舍五入、不推算。

模板依据 `docs/商品图出图参考/2/`：
`尺码信息4码数.jpg`（1000×1000）与 `尺码信息长图4码.jpg`（750×1000）。
"""

import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from pipeline.select import _iter_json_objects, _strip_fence

# 尺码从小到大；识别结果必须落在这个序列里且严格递增
SIZE_ORDER = ("XXS", "XS", "S", "M", "L", "XL", "XXL", "XXXL")

# 中间缺值时的占位符，不用 0 或空白，避免被当成实测尺寸
EMPTY_CELL = "—"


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


FONT_ROLES = ("chinese", "chinese_bold", "latin", "latin_bold")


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


def _font(paths, size: int) -> ImageFont.FreeTypeFont:
    """按顺序找第一个可用的字体文件；都没有时报错，不退回点阵字体。"""
    if isinstance(paths, str):
        paths = [paths]
    for path in paths or []:
        if path and Path(path).is_file():
            try:
                return ImageFont.truetype(str(path), size)
            except OSError:
                continue
    raise SizeChartError("找不到可用字体，请检查 rules/size.yaml 的 fonts")


def _tracked(draw: ImageDraw.ImageDraw, text: str, font, cx: float, top: float,
             fill: str, tracking: float) -> None:
    """带字距的居中文本，用于标题 MODEL。"""
    widths = [draw.textlength(ch, font=font) for ch in text]
    total = sum(widths) + tracking * (len(text) - 1)
    x = cx - total / 2
    for ch, width in zip(text, widths):
        draw.text((x, top), ch, font=font, fill=fill)
        x += width + tracking


def _draw_center(draw: ImageDraw.ImageDraw, text: str, font, cx: float, top: float,
                 fill: str) -> None:
    width = draw.textlength(text, font=font)
    draw.text((cx - width / 2, top), text, font=font, fill=fill)


def _render(table: SizeTable, rule: dict, width: int, height: int) -> Image.Image:
    """按参考模板渲染一张；所有坐标按画布高宽比例计算，方图/长图共用。"""
    canvas = Image.new("RGB", (width, height), "#FFFFFF")
    draw = ImageDraw.Draw(canvas)
    fonts = rule.get("fonts") or {}
    colors = rule.get("colors") or {}
    ink = colors.get("ink", "#000000")
    note_ink = colors.get("note", "#8A8A8A")

    def size_of(ratio: float) -> int:
        return max(10, round(height * ratio))

    latin = _font(fonts.get("latin"), size_of(0.052))
    latin_bold = _font(fonts.get("latin_bold"), size_of(0.052))
    cn_title = _font(fonts.get("chinese"), size_of(0.030))
    cn_info = _font(fonts.get("chinese"), size_of(0.021))
    cn_select = _font(fonts.get("chinese"), size_of(0.029))
    cn_note = _font(fonts.get("chinese"), size_of(0.016))
    cn_pill = _font(fonts.get("chinese_bold"), size_of(0.024))

    cx = width / 2
    _tracked(draw, rule.get("title_latin", "MODEL"), latin_bold, cx,
             height * 0.105, ink, size_of(0.052) * 0.16)
    _draw_center(draw, rule.get("title_cn", "模特信息"), cn_title, cx, height * 0.162, ink)

    model = rule.get("model") or {}
    pill_w = width * 0.13
    pill_h = height * 0.050
    pill_top = height * 0.205
    draw.rounded_rectangle([cx - pill_w / 2, pill_top, cx + pill_w / 2, pill_top + pill_h],
                           radius=pill_h / 2, fill=ink)
    _draw_center(draw, str(model.get("name") or ""), cn_pill, cx,
                 pill_top + pill_h * 0.18, "#FFFFFF")

    line1 = "  ".join([
        f"身高:{model.get('height', 0)}cm",
        f"体重:{model.get('weight', 0)}kg",
        f"胸围:{model.get('bust', 0)}cm",
        f"臀围:{model.get('hip', 0)}cm",
    ])
    line2 = "  ".join([
        f"腰围:{model.get('waist', 0)}cm",
        f"本款试穿:{table.trial_size or model.get('trial_default', 'S')}码",
    ])
    _draw_center(draw, line1, cn_info, cx, height * 0.276, ink)
    _draw_center(draw, line2, cn_info, cx, height * 0.322, ink)
    _draw_center(draw, rule.get("select_title", "【选择尺码】"), cn_select, cx,
                 height * 0.420, ink)

    # ---- 表格 ----
    weights = weight_values(table, rule)
    headers = ["尺寸"] + [row.label for row in table.rows]
    if weights:
        headers.append(rule.get("weight_column", "体重"))
    data_rows: list[list[str]] = []
    for index, size in enumerate(table.sizes):
        cells = [size]
        for row in table.rows:
            value = row.values[index]
            cells.append(_fmt(value) if value is not None else EMPTY_CELL)
        if weights:
            cells.append(weights[index])
        data_rows.append(cells)

    table_top = height * 0.505
    note_top = height * 0.880
    table_w = width * 0.826
    left = (width - table_w) / 2
    col_w = table_w / len(headers)
    header_h = height * 0.060
    room = note_top - height * 0.020 - (table_top + header_h)
    row_h = min(height * 0.058, room / max(1, len(data_rows)))
    cell_size = max(11, min(size_of(0.026), int(col_w * 0.42), int(row_h * 0.52)))
    cell_font = _font(fonts.get("chinese"), cell_size)
    head_font = _font(fonts.get("chinese_bold"), max(11, int(cell_size * 1.02)))

    draw.rectangle([left, table_top, left + table_w, table_top + header_h], fill=ink)
    for index, header in enumerate(headers):
        _draw_center(draw, header, head_font, left + col_w * (index + 0.5),
                     table_top + header_h * 0.22, "#FFFFFF")

    row_alt = colors.get("row_alt", "#F2F2F2")
    for r, cells in enumerate(data_rows):
        top = table_top + header_h + r * row_h
        if r % 2 == 1:
            draw.rectangle([left, top, left + table_w, top + row_h], fill=row_alt)
        for c, text in enumerate(cells):
            _draw_center(draw, text, cell_font, left + col_w * (c + 0.5),
                         top + row_h * 0.22, ink)

    note = rule.get("note")
    if note:
        _draw_center(draw, note, cn_note, cx, note_top, note_ink)
    return canvas


def render(table: SizeTable, rule: dict, out_dir: Path) -> list[Path]:
    """渲染规则里列出的所有画幅，返回生成的文件路径（长图在前）。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []
    for spec in (rule.get("canvases") or []):
        width, height = spec["size"]
        image = _render(table, rule, int(width), int(height))
        path = out_dir / spec["file"]
        image.save(path, "JPEG", quality=95, subsampling=0, dpi=(300, 300))
        outputs.append(path)
    if not outputs:
        raise SizeChartError("rules/size.yaml 没有配置任何画幅")
    return outputs
