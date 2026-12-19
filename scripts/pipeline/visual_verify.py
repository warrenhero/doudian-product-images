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


def build_prompt(template: str, category: str, pairs: list[dict]) -> str:
    """替换 {{category}} 与 {{pairs}}；pairs 每项含 file/kind/original/generated。"""
    lines = []
    for index, item in enumerate(pairs, start=1):
        lines.append(
            f"{index}. 原图文件名：{item['file']}｜类型：{item['kind']}｜"
            f"原图：{item['original']}｜成品：{item['generated']}")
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


def parse_results(raw: str, expected_files: list[str]) -> dict[str, list[str]]:
    """解析模型输出，返回 {原图文件名: [问题描述]}，只含未通过的图。

    找不到 results 数组时返回 {}（视为未检出问题，不阻断交付）。
    """
    text = (raw or "").strip()
    text = _FENCE_RE.sub("", text).strip()
    expected = {str(name) for name in expected_files}
    candidates = []
    try:
        candidates.append(json.loads(text))
    except json.JSONDecodeError:
        pass
    candidates.extend(_iter_json_objects(text))
    for data in candidates:
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            continue
        failures: dict[str, list[str]] = {}
        for item in data["results"]:
            if not isinstance(item, dict):
                continue
            name = str(item.get("file") or "").strip()
            if name not in expected:
                continue
            if item.get("passed") is True:
                continue
            issues = item.get("issues")
            if isinstance(issues, str):
                issues = [issues]
            cleaned = [str(x).strip() for x in (issues or []) if str(x).strip()]
            if not cleaned:
                cleaned = ["视觉自检未通过，请对照参考图修正"]
            failures[name] = cleaned
        return failures
    return {}


def prepare_pair(original: Path, generated: Path, dest_dir: Path, index: int,
                 edge: int = _IMAGE_EDGE) -> tuple[str, str]:
    """把原图与成品转成模型可读的对比 JPEG（长边缩到 edge，透明底铺白）。"""
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    names = []
    for tag, path in (("orig", original), ("gen", generated)):
        name = f"{index:02d}_{tag}.jpg"
        with imaging.open_upright(Path(path)) as img:
            if tag == "gen" and img.mode in ("RGBA", "LA", "P"):
                rgba = img.convert("RGBA")
                canvas = Image.new("RGB", rgba.size, (255, 255, 255))
                canvas.paste(rgba, (0, 0), rgba)
                rgb = canvas
            else:
                rgb = img.convert("RGB")
            if max(rgb.size) > edge:
                rgb.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            rgb.save(dest / name, "JPEG", quality=90)
        names.append(f"in/{name}")
    return names[0], names[1]
