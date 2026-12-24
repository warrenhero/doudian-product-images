"""生成后视觉自检：用豆包对比原图与成品，发现材质/部件/缝线/背景等问题并反馈重跑。

只负责纯逻辑（拼质检提示词、解析 JSON、准备对比图）；调用豆包 CLI 由 deps.py 完成。
模型调用失败、超时或输出无法解析时不阻断交付，按“未检出问题”处理并记审计。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from PIL import Image

from pipeline import imaging

_IMAGE_EDGE = 1280
_FENCE_RE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")
# 3:4 细节图 / 原图比例不裁剪版视觉自检项在原图文件名后加后缀，避免重名
SUFFIX_3X4 = "（3:4）"
SUFFIX_UNCROPPED = "（原图比例）"


def build_prompt(template: str, category: str, pairs: list[dict]) -> str:
    """替换 {{category}} 与 {{pairs}}；pairs 每项含 file/kind/original/generated。

    optional reference 仅用于多色主图的「版型基准成品」。
    """
    lines = []
    for index, item in enumerate(pairs, start=1):
        ref_label = "版型基准成品"
        line = (
            f"{index}. 原图文件名：{item['file']}｜类型：{item['kind']}｜"
            f"原图：{item['original']}｜"
            + (f"{ref_label}：{item['reference']}｜" if item.get("reference") else "")
            + f"成品：{item['generated']}")
        if item.get("brand_avoid"):
            line += ("｜品牌标志避让：是（本图命中预设品牌商标，商标只会在后续裁切时"
                     "通过取景避开；此处对比的原比例成品必须与原图一致，完整保留原图中的品牌标志、"
                     "三角标、字母与带标志的纽扣，不得移除、抠除、抹平、替换成素面或改写；"
                     "拉链头/拉片上的原有图案、字母、数字、刻纹应原样保留）")
        if item.get("reference") and item["kind"] == "主图":
            line += ("｜多色版型一致性：是（成品必须与版型基准成品的版型、轮廓、姿势、构图、"
                     "主体大小与位置完全一致，只把颜色换成该项原图对应的颜色；"
                     "版型改变或颜色未换对该颜色都判不合格；"
                     "商标、logo、品牌标志、三角标、印花、文字图案只按该项原图判断，"
                     "不得从版型基准成品复制到该项原图没有这些标志的位置）")
        lines.append(line)
    return (template
            .replace("{{category}}", category or "未指定")
            .replace("{{pairs}}", "\n".join(lines)))


def _iter_json_objects(text: str):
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


def parse_results(raw: str, expected_files: list[str]) -> dict[str, list[str]] | None:
    """解析模型输出，返回 {原图文件名: [问题描述]}，只含未通过的图。

    找不到含 results 数组的 JSON、缺少任一期望文件、passed 非布尔值均返回 None，
    由调用方决定重试或判该图失败，不得静默当作通过。
    """
    text = (raw or "").strip()
    text = _FENCE_RE.sub("", text).strip()
    expected = [str(name) for name in expected_files]
    candidates = []
    try:
        candidates.append(json.loads(text))
    except json.JSONDecodeError:
        pass
    candidates.extend(_iter_json_objects(text))
    for data in candidates:
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            continue
        by_name: dict[str, dict] = {}
        for item in data["results"]:
            if not isinstance(item, dict):
                return None
            name = str(item.get("file") or "").strip()
            if name in expected:
                by_name[name] = item
        failures: dict[str, list[str]] = {}
        for name in expected:
            item = by_name.get(name)
            if item is None or not isinstance(item.get("passed"), bool):
                return None
            if item["passed"] is True:
                continue
            issues = item.get("issues")
            if isinstance(issues, str):
                issues = [issues]
            cleaned = [str(x).strip() for x in (issues or []) if str(x).strip()]
            if not cleaned:
                cleaned = ["视觉自检未通过，请对照参考图修正"]
            failures[name] = cleaned
        return failures
    return None


def prepare_pair(original: Path, generated: Path, dest_dir: Path, index: int,
                 edge: int = _IMAGE_EDGE,
                 reference: Path | None = None) -> tuple[str, str, str | None]:
    """把原图、可选参考 1:1 成品与成品转成模型可读的对比 JPEG（长边缩到 edge）。"""
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    items: list[tuple[str, Path]] = [("orig", original)]
    if reference is not None:
        items.append(("ref", reference))
    items.append(("gen", generated))
    rels: dict[str, str] = {}
    for tag, path in items:
        name = f"{index:02d}_{tag}.jpg"
        with imaging.open_upright(Path(path)) as img:
            if tag != "orig" and img.mode in ("RGBA", "LA", "P"):
                rgba = img.convert("RGBA")
                canvas = Image.new("RGB", rgba.size, (255, 255, 255))
                canvas.paste(rgba, (0, 0), rgba)
                rgb = canvas
            else:
                rgb = img.convert("RGB")
            if max(rgb.size) > edge:
                rgb.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            rgb.save(dest / name, "JPEG", quality=90)
        rels[tag] = f"in/{name}"
    return rels["orig"], rels["gen"], rels.get("ref")
