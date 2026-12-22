"""多色款主图一致性：先生成主推色主图作为版型基准，其他颜色只换色不改版型。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from pipeline import refine
from pipeline.doubao import RunResult
from pipeline.refine import refine_product
from pipeline.select import ColorGroup, Selection


@pytest.fixture(autouse=True)
def _fast_images(monkeypatch):
    monkeypatch.setattr(refine, "MAIN_CANVAS", (64, 64))
    monkeypatch.setattr(refine, "DETAIL_SIZE", (64, 64))
    monkeypatch.setattr(refine, "DETAIL_3X4_SIZE", (48, 64))
    monkeypatch.setattr(
        refine, "normalize_composition",
        lambda rgba, canvas, height_range: rgba.convert("RGBA"))
    monkeypatch.setattr(refine.softkey, "to_rgba", lambda img: img.convert("RGBA"))
    monkeypatch.setattr(
        refine.ImageOps, "fit", lambda img, size, method=None, **kwargs: img)
    monkeypatch.setattr(refine, "_anchor_color", lambda img, *a, **kw: img)


def _garment(color):
    img = Image.new("RGB", (160, 160), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    draw.polygon([(50, 30), (110, 30), (130, 120), (30, 120)], fill=color)
    return img


def _setup(tmp_path):
    original = tmp_path / "src"
    original.mkdir()
    _garment((200, 30, 30)).save(original / "red.jpg")
    _garment((30, 60, 200)).save(original / "blue.jpg")
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "seedream.md").write_text(
        "{{part}} {{color}} {{background}} {{iron}}", encoding="utf-8")
    selection = Selection(
        main="", details=[], multi_color=True, primary_color="红色",
        colors=[ColorGroup("红色", "red.jpg"), ColorGroup("蓝色", "blue.jpg")])
    cfg = SimpleNamespace(work_max_edge=1000, parallel_tasks=2)
    return original, prompts, selection, cfg


def _runner(tmp_path, records):
    def run_fn(work, prompt, _cfg):
        work = Path(work)
        in_dir = work / "in"
        tag = work.name
        ref_pixel = None
        color_pixel = None
        if (in_dir / "参考图.jpg").is_file():
            with Image.open(in_dir / "参考图.jpg") as img:
                rgb = img.convert("RGB")
                ref_pixel = rgb.getpixel((rgb.width // 2, rgb.height // 2))
        if (in_dir / "颜色参考.jpg").is_file():
            with Image.open(in_dir / "颜色参考.jpg") as img:
                rgb = img.convert("RGB")
                color_pixel = rgb.getpixel((rgb.width // 2, rgb.height // 2))
        records.append({
            "tag": tag, "prompt": prompt,
            "files": sorted(p.name for p in in_dir.iterdir()),
            "ref_pixel": ref_pixel, "color_pixel": color_pixel,
        })
        out = work / "out"
        out.mkdir(parents=True, exist_ok=True)
        color = ((200, 30, 30) if "红色" in tag else
                 (30, 60, 200) if "蓝色" in tag else (210, 215, 220))
        Image.new("RGB", (64, 64), color).save(out / "result.jpg")
        return RunResult(ok=True, products=sorted(out.iterdir()),
                         error=None, elapsed_s=0.0, attempts=1)
    return run_fn


def test_non_primary_color_uses_primary_main_as_shape_reference(tmp_path):
    original, prompts, selection, cfg = _setup(tmp_path)
    records = []
    result = refine_product(
        original, selection, tmp_path / "work", cfg, {},
        run_fn=_runner(tmp_path, records), variants=("iron",),
        prompts_root=prompts)

    assert result.failures == []
    tags = [r["tag"] for r in records]
    assert tags[0] == "main-红色-iron", "必须先完成主推色主图作为版型基准"
    assert "main-蓝色-iron" in tags
    red_call = records[0]
    blue_call = next(r for r in records if r["tag"] == "main-蓝色-iron")
    assert red_call["files"] == ["参考图.jpg"]
    assert red_call["ref_pixel"][0] > 180 and red_call["ref_pixel"][2] < 100
    assert "多色主图一致性" not in red_call["prompt"]

    assert blue_call["files"] == ["参考图.jpg", "颜色参考.jpg"]
    assert blue_call["ref_pixel"][0] > 180 and blue_call["ref_pixel"][2] < 100, \
        "非主推色的版型参考图应是主推色成品，而非该颜色自己"
    assert blue_call["color_pixel"][2] > 150 and blue_call["color_pixel"][0] < 100
    assert "多色主图一致性" in blue_call["prompt"]
    assert "红色" in blue_call["prompt"] and "蓝色" in blue_call["prompt"]
    names = sorted(a.path.name for a in result.assets if a.kind == "main")
    assert names == ["主图-红色-成品图.png", "主图-蓝色-成品图.png"]


def test_partial_rerun_of_other_color_reuses_existing_primary_base(tmp_path):
    original, prompts, selection, cfg = _setup(tmp_path)
    refined = tmp_path / "work" / "refined"
    refined.mkdir(parents=True)
    primary_png = refined / "主图-红色-成品图.png"
    _garment((200, 30, 30)).save(primary_png)
    records = []

    result = refine_product(
        original, selection, tmp_path / "work", cfg, {},
        run_fn=_runner(tmp_path, records), variants=("iron",),
        prompts_root=prompts, only=["blue.jpg"])

    assert result.failures == []
    assert [r["tag"] for r in records] == ["main-蓝色-iron"]
    call = records[0]
    assert call["files"] == ["参考图.jpg", "颜色参考.jpg"]
    assert call["ref_pixel"][0] > 180 and call["ref_pixel"][2] < 100
    assert "多色主图一致性" in call["prompt"]
