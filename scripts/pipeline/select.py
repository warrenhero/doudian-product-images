import json
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class ColorGroup:
    """多色款的一个颜色：主推主图与属于该颜色的原图。"""

    name: str
    main: str
    images: list[str] = field(default_factory=list)


@dataclass
class Selection:
    """模型选图/分类结果；字段与提示词约定一致。"""

    main: str
    details: list[str] = field(default_factory=list)
    category: str = ""
    material: str = ""
    multi_color: bool = False
    dropped: dict[str, str] = field(default_factory=dict)
    duplicates: dict[str, str] = field(default_factory=dict)
    purposes: dict[str, str] = field(default_factory=dict)
    has_background: dict[str, bool] = field(default_factory=dict)
    colors: list[ColorGroup] = field(default_factory=list)
    primary_color: str = ""

    @classmethod
    def from_dict(cls, data: dict) -> "Selection":
        """从事件 JSON 还原；colors 里的 dict 转回 ColorGroup。"""
        values = dict(data)
        values["colors"] = [c if isinstance(c, ColorGroup) else ColorGroup(**c)
                            for c in (values.get("colors") or [])]
        return cls(**values)


def _strip_fence(text: str) -> str:
    """去掉 Markdown ```json 围栏。"""
    if not text.startswith("```"):
        return text
    text = text[3:]
    if text[:4].lower() == "json":
        text = text[4:]
    text = text.strip()
    if text.endswith("```"):
        text = text[:-3]
    return text.strip()


def _iter_json_objects(text: str):
    """逐个产出文本中的 JSON 对象（包括被散文或额外 JSON 行包围的情况）。"""
    decoder = json.JSONDecoder()
    index = text.find("{")
    while index != -1:
        try:
            obj, end = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            index = text.find("{", index + 1)
            continue
        yield obj
        index = text.find("{", end)


def parse_selection(raw: str) -> Selection:
    """把模型输出解析成 Selection；忽略回答之外的附加 JSON（如 CLI 的 session 行）。"""
    text = _strip_fence(raw.strip())
    try:
        candidate = json.loads(text)
    except json.JSONDecodeError:
        candidate = None
    if isinstance(candidate, dict):
        data = candidate
    else:
        data = next((obj for obj in _iter_json_objects(text)
                     if isinstance(obj, dict)
                     and any(key in obj for key in ("main", "details", "category"))), None)
    if not isinstance(data, dict):
        raise ValueError("模型输出不是有效 JSON")
    purposes = {}
    for item in data.get("images") or []:
        if isinstance(item, dict) and item.get("file"):
            purposes[str(item["file"])] = str(item.get("purpose") or "unknown")
    has_background = {}
    for item in data.get("images") or []:
        if isinstance(item, dict) and item.get("file") and "has_background" in item:
            has_background[str(item["file"])] = bool(item["has_background"])
    colors = [
        ColorGroup(name=str(c.get("name") or ""), main=str(c.get("main") or ""),
                   images=[str(name) for name in (c.get("images") or [])])
        for c in (data.get("colors") or []) if isinstance(c, dict)
    ]
    return Selection(
        main=str(data.get("main") or ""),
        details=[str(name) for name in (data.get("details") or [])],
        category=str(data.get("category") or ""),
        material=str(data.get("material") or ""),
        multi_color=bool(data.get("multi_color", False)),
        dropped=dict(data.get("dropped") or {}),
        duplicates={str(k): str(v) for k, v in (data.get("duplicates") or {}).items()},
        purposes=purposes,
        has_background=has_background,
        colors=colors,
        primary_color=str(data.get("primary_color") or ""),
    )


def validate_selection(sel: Selection, inputs: list[Path], rule: dict) -> list[str]:
    """按品类规则硬校验选图结果；返回违规描述，空列表表示通过。"""
    if rule.get("manual"):
        return ["该品类需人工处理"]
    if not sel.main:
        return ["缺少主图(main)"]

    names = {Path(p).name for p in inputs}
    chosen = [sel.main, *sel.details]

    missing = [Path(name).name for name in chosen if Path(name).name not in names]
    if missing:
        return [f"文件不存在: {name}" for name in missing]

    seen: set[str] = set()
    duplicates: list[str] = []
    for name in chosen:
        base = Path(name).name
        if base in seen and base not in duplicates:
            duplicates.append(base)
        seen.add(base)
    if duplicates:
        return [f"选图有重复: {name}" for name in duplicates]

    lo, hi = rule["details"]
    count = len(sel.details)
    if not lo <= count <= hi:
        return [f"细节图数量 {count} 不在 {lo}-{hi}"]
    return []


def render_prompt(
    template: str,
    inputs: list[Path],
    rule: dict,
    feedback: str = "",
    references: list[Path] | None = None,
) -> str:
    """替换模板中的 {{inputs}}/{{rule}}/{{feedback}}/{{references}} 占位符。"""
    values = {
        "inputs": "\n".join(Path(p).name for p in inputs),
        "rule": json.dumps(rule, ensure_ascii=False),
        "feedback": feedback or "（无）",
        "references": "\n".join(Path(p).name for p in (references or [])) or "（无）",
    }
    for key, value in values.items():
        template = template.replace("{{" + key + "}}", value)
    return template


def find_references(category: str, archive_root: Path, max_images: int) -> list[Path]:
    """从归档目录取同类目、已归档款的最新 PNG，最多 max_images 张。"""
    root = Path(archive_root)
    if max_images <= 0 or not root.is_dir():
        return []

    candidates: list[tuple[str, list[Path]]] = []
    for date_dir in root.iterdir():
        if not date_dir.is_dir():
            continue
        for product in date_dir.iterdir():
            if not product.is_dir():
                continue

            status = product / ".status"
            if not status.is_file():
                continue
            try:
                if status.read_text(encoding="utf-8").strip() != "archived":
                    continue
            except OSError:
                continue

            category_file = product / ".category"
            if category_file.is_file():
                try:
                    if category_file.read_text(encoding="utf-8").strip() != category:
                        continue
                except OSError:
                    continue

            pngs = sorted(
                p.resolve()
                for folder in (product / "03_成图" / "主图", product / "新建文件夹")
                if folder.is_dir()
                for p in folder.glob("*.png")
                if p.is_file()
            )
            if pngs:
                candidates.append((f"{date_dir.name}/{product.name}", pngs))

    candidates.sort(key=lambda item: item[0], reverse=True)
    result: list[Path] = []
    for _, pngs in candidates:
        for png in pngs:
            if len(result) >= max_images:
                return result
            result.append(png)
    return result
