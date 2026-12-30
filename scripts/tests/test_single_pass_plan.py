import json
import re
import time
from dataclasses import replace
from pathlib import Path
from threading import Lock

import pytest
from PIL import Image

from pipeline import single_pass
from pipeline.brands import BrandHit
from pipeline.select import ColorGroup, Selection
from tests.test_single_pass_job import CROP, _cfg, _image


def _fast_up(img, edge):
    if max(img.size) >= edge:
        return img
    scale = edge / max(img.size)
    return img.resize((max(1, round(img.width * scale)),
                       max(1, round(img.height * scale))),
                      Image.Resampling.LANCZOS)


@pytest.fixture(autouse=True)
def _fast_upscale(monkeypatch):
    from pipeline import single_pass as sp
    monkeypatch.setattr(sp.upscale, "upscale", _fast_up)


def _file_of(prompt: str) -> str:
    match = re.search(r"原图文件名：([^｜\s]+)", prompt)
    return match.group(1) if match else ""


def _pass(name: str) -> str:
    return json.dumps({"results": [{"file": name, "passed": True, "issues": []}]})


def _fail(name: str, issue: str) -> str:
    return json.dumps({"results": [{"file": name, "passed": False,
                                    "issues": [issue]}]})


def _sel(**kw):
    base = dict(main="main.jpg", details=[], category="top", material="cotton")
    base.update(kw)
    return Selection(**base)


def test_plan_items_declaration_order():
    sel = _sel(main="", details=["d.jpg"], purposes={"w.jpg": "wash_label"},
               multi_color=True, primary_color="红色",
               colors=[ColorGroup("红色", "red.jpg"), ColorGroup("蓝色", "blue.jpg")])
    assert single_pass.plan_items(sel) == [
        "主图-红色-成品图", "主图-蓝色-成品图",
        "细节图-1-成品图", "水洗标-1-成品图"]


def test_multicolor_primary_first_shape_ref_and_visual_reference(tmp_path):
    src = tmp_path / "src"
    for name in ("red.jpg", "blue.jpg"):
        _image(src / name)
    sel = _sel(main="", multi_color=True, primary_color="红色",
               colors=[ColorGroup("红色", "red.jpg"), ColorGroup("蓝色", "blue.jpg")])
    order, gen_kwargs, vision_prompts = [], {}, []

    def generate_fn(original, work_dir, prompt, tag, shape_reference=None):
        order.append(Path(original).name)
        gen_kwargs[Path(original).name] = shape_reference
        return original

    def vision_fn(prompt, images, work_dir):
        vision_prompts.append(prompt)
        if "crop_1x1" in prompt:
            return 0, CROP
        return 0, _pass(_file_of(prompt))

    vdir = tmp_path / "vdir"
    result = single_pass.generate(
        src, sel, vdir, tmp_path / "work", _cfg(), {},
        generate_fn=generate_fn, vision_fn=vision_fn, variants=("iron",))
    assert order.index("red.jpg") < order.index("blue.jpg")
    assert gen_kwargs["red.jpg"] is None
    assert gen_kwargs["blue.jpg"] == vdir / "uncropped/red.png"
    blue_checks = [p for p in vision_prompts
                   if "crop_1x1" not in p and "blue.jpg" in p]
    assert blue_checks and "版型基准成品" in blue_checks[0]
    assert (vdir / "refined/主图-红色-成品图.png").is_file()
    assert (vdir / "refined/主图-蓝色-成品图.png").is_file()
    assert (vdir / "refined/白底图-成品图.png").is_file()
    assert (vdir / "refined/规格图-红色-成品图.jpg").is_file()
    assert (vdir / "refined/规格图-蓝色-成品图.jpg").is_file()
    combo = vdir / "refined/主图-组合-成品图.png"
    assert combo.is_file()
    with Image.open(combo) as img:
        assert img.mode == "RGBA" and img.size == (1200, 1200)
        assert img.getpixel((0, 0))[3] == 0, "组合图背景必须透明"
        assert img.getpixel((1199, 1199))[3] == 0
    with Image.open(vdir / "refined/main3x4/主图-组合-成品图.png") as img:
        assert img.size == (900, 1200) and img.mode == "RGBA"
        assert img.getpixel((0, 0))[3] == 0, "3:4 组合图背景必须透明"
        assert img.getpixel((899, 1199))[3] == 0
    assert sum(1 for p in vision_prompts if "crop_1x1" in p) == 2
    assert result.failures == []


def test_non_primary_failure_removes_stale_combo(tmp_path):
    src = tmp_path / "src"
    for name in ("red.jpg", "blue.jpg"):
        _image(src / name)
    sel = _sel(main="", multi_color=True, primary_color="红色",
               colors=[ColorGroup("红色", "red.jpg"), ColorGroup("蓝色", "blue.jpg")])

    def generate_fn(original, work_dir, prompt, tag, shape_reference=None):
        return original

    def vision_fn(prompt, images, work_dir):
        if "crop_1x1" in prompt:
            return 0, CROP
        name = _file_of(prompt)
        if name == "blue.jpg":
            return 0, _fail(name, "一只袖子变成两只")
        return 0, _pass(name)

    vdir = tmp_path / "vdir"
    old = vdir / "refined/主图-组合-成品图.png"
    old.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGBA", (10, 10), "white").save(old)
    old_tall = vdir / "refined/main3x4/主图-组合-成品图.png"
    old_tall.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGBA", (9, 12), "white").save(old_tall)
    result = single_pass.generate(
        src, sel, vdir, tmp_path / "work", _cfg(), {},
        generate_fn=generate_fn, vision_fn=vision_fn, variants=("iron",))
    assert [f["key"] for f in result.failures] == ["main:蓝色"]
    assert not old.exists() and not old_tall.exists()


def test_multicolor_primary_failure_degrades_secondary_without_cascade(tmp_path):
    src = tmp_path / "src"
    for name in ("red.jpg", "blue.jpg"):
        _image(src / name)
    sel = _sel(main="", multi_color=True, primary_color="红色",
               colors=[ColorGroup("红色", "red.jpg"), ColorGroup("蓝色", "blue.jpg")])
    order, gen_kwargs, vision_prompts, crops = [], {}, [], []

    def generate_fn(original, work_dir, prompt, tag, shape_reference=None):
        order.append(Path(original).name)
        gen_kwargs[Path(original).name] = shape_reference
        return original

    def vision_fn(prompt, images, work_dir):
        vision_prompts.append(prompt)
        if "crop_1x1" in prompt:
            crops.append(prompt)
            return 0, CROP
        name = _file_of(prompt)
        if name == "red.jpg":
            return 0, _fail(name, "一只袖子变成两只")
        return 0, _pass(name)

    vdir = tmp_path / "vdir"
    result = single_pass.generate(
        src, sel, vdir, tmp_path / "work", _cfg(), {},
        generate_fn=generate_fn, vision_fn=vision_fn, variants=("iron",))
    assert gen_kwargs["blue.jpg"] is None
    assert gen_kwargs["red.jpg"] is None
    blue_checks = [p for p in vision_prompts
                   if "crop_1x1" not in p and "blue.jpg" in p]
    assert blue_checks and "版型基准成品：" not in blue_checks[0]
    assert any(a.kind == "main" and a.color == "蓝色" for a in result.assets)
    assert [f["file"] for f in result.failures] == ["red.jpg"]
    assert result.failures[0]["stage"] == "generate"
    assert any("降级" in note for note in result.notes)
    # 主推色没有通过自检，不存在原比例成品，因此只有蓝色进入裁切规划
    assert len(crops) == 1


def test_failed_detail_isolated_and_failures_merge_on_only_rerun(tmp_path):
    src = tmp_path / "src"
    for name in ("main.jpg", "d1.jpg", "d2.jpg"):
        _image(src / name)
    sel = _sel(main="main.jpg", details=["d1.jpg", "d2.jpg"])
    mode = {"d2_fail": True, "d1_fail": False}
    gen_names, vision_calls = [], []

    def generate_fn(original, work_dir, prompt, tag, shape_reference=None):
        gen_names.append(Path(original).name)
        return original

    def vision_fn(prompt, images, work_dir):
        if "crop_1x1" in prompt:
            return 0, CROP
        name = _file_of(prompt)
        vision_calls.append(name)
        failed = ((name == "d2.jpg" and mode["d2_fail"])
                  or (name == "d1.jpg" and mode["d1_fail"]))
        return 0, (_fail(name, "纹理错误") if failed else _pass(name))

    vdir, work = tmp_path / "vdir", tmp_path / "work"
    first = single_pass.generate(
        src, sel, vdir, work, _cfg(), {},
        generate_fn=generate_fn, vision_fn=vision_fn, variants=("iron",))
    assert {a.kind for a in first.assets} >= {"main", "detail", "uncropped"}
    assert [f["key"] for f in first.failures] == ["detail:2"]
    data = json.loads((vdir / "failures.json").read_text(encoding="utf-8"))
    assert [f["key"] for f in data] == ["detail:2"]

    mode["d2_fail"] = False
    gen_names.clear()
    vision_calls.clear()
    second = single_pass.generate(
        src, sel, vdir, work, _cfg(), {},
        generate_fn=generate_fn, vision_fn=vision_fn, variants=("iron",),
        only=["d2.jpg"])
    assert gen_names == ["d2.jpg"]
    assert {a.kind for a in second.assets} >= {"main", "detail", "uncropped"}
    assert {a.index for a in second.assets if a.kind == "detail"} == {1, 2}
    assert second.failures == []
    assert json.loads((vdir / "failures.json").read_text(encoding="utf-8")) == []

    mode["d1_fail"] = True
    gen_names.clear()
    vision_calls.clear()
    third = single_pass.generate(
        src, sel, vdir, work, _cfg(), {},
        generate_fn=generate_fn, vision_fn=vision_fn, variants=("iron",),
        only=["d1.jpg"])
    assert set(gen_names) == {"d1.jpg"}
    assert [f["key"] for f in third.failures] == ["detail:1"]
    data = json.loads((vdir / "failures.json").read_text(encoding="utf-8"))
    assert [f["file"] for f in data] == ["d1.jpg"]
    assert not any(f["file"] == "d2.jpg" for f in data)


def test_reuse_skips_seedream_and_vision_calls_and_backfills_assets(tmp_path):
    src = tmp_path / "src"
    for name in ("main.jpg", "d1.jpg", "w.jpg"):
        _image(src / name)
    sel = _sel(main="main.jpg", details=["d1.jpg"],
               purposes={"w.jpg": "wash_label"})
    gen_calls, vision_calls = [], []

    def generate_fn(original, work_dir, prompt, tag, shape_reference=None):
        gen_calls.append(Path(original).name)
        return original

    def vision_fn(prompt, images, work_dir):
        vision_calls.append(prompt)
        if "crop_1x1" in prompt:
            return 0, CROP
        return 0, _pass(_file_of(prompt))

    vdir, work = tmp_path / "vdir", tmp_path / "work"
    single_pass.generate(
        src, sel, vdir, work, _cfg(), {},
        generate_fn=generate_fn, vision_fn=vision_fn, variants=("iron",))
    gen_calls.clear()
    vision_calls.clear()
    (vdir / "refined/白底图-成品图.png").unlink()
    result = single_pass.generate(
        src, sel, vdir, work, _cfg(), {},
        generate_fn=generate_fn, vision_fn=vision_fn, variants=("iron",),
        reuse=True)
    assert gen_calls == [] and vision_calls == []
    assert {a.kind for a in result.assets} >= {
        "main", "detail", "wash", "uncropped", "white", "spec"}
    assert (vdir / "refined/白底图-成品图.png").is_file()
    assert result.failures == []


def test_progress_and_declaration_order_under_concurrency(tmp_path):
    src = tmp_path / "src"
    for name in ("main.jpg", "d1.jpg", "d2.jpg", "w.jpg"):
        _image(src / name)
    sel = _sel(main="main.jpg", details=["d1.jpg", "d2.jpg"],
               purposes={"w.jpg": "wash_label"})
    cfg = replace(_cfg(), parallel_tasks=2)
    lock = Lock()
    active = {"now": 0, "max": 0}

    def generate_fn(original, work_dir, prompt, tag, shape_reference=None):
        with lock:
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
        time.sleep(0.1)
        with lock:
            active["now"] -= 1
        return original

    def vision_fn(prompt, images, work_dir):
        if "crop_1x1" in prompt:
            return 0, CROP
        name = _file_of(prompt)
        if name in {"d1.jpg", "d2.jpg"}:
            return 0, _fail(name, "复制部件")
        return 0, _pass(name)

    progress_calls = []
    vdir = tmp_path / "vdir"
    result = single_pass.generate(
        src, sel, vdir, tmp_path / "work", cfg, {},
        generate_fn=generate_fn, vision_fn=vision_fn, variants=("iron",),
        progress=lambda done, total, current: progress_calls.append(
            (done, total, current)))
    assert progress_calls[0] == (0, 4, "")
    assert progress_calls[-1][:2] == (4, 4)
    assert [f["key"] for f in result.failures] == ["detail:1", "detail:2"]
    kinds = [a.kind for a in result.assets]
    assert kinds[:3] == ["uncropped", "main", "main3x4"]
    wash_at = kinds.index("wash")
    assert kinds[wash_at - 1] == "uncropped"
    assert active["max"] >= 2


def test_brand_hit_keeps_logo_and_avoids_it_by_crop(tmp_path):
    src = tmp_path / "src"
    _image(src / "d.jpg")
    with Image.open(src / "d.jpg") as img:
        from PIL import ImageDraw
        ImageDraw.Draw(img).rectangle((80, 60, 240, 180), fill=(255, 0, 0))
        img.save(src / "d.jpg")
    sel = _sel(main="", details=["d.jpg"], has_background={"d.jpg": True})
    hit = BrandHit(file="d.jpg", brand_id="b", brand_name="B",
                   boxes=((0.1, 0.1, 0.2, 0.2),))
    gen_prompts, sizes, check_prompts, crop_prompts = [], [], [], []

    def generate_fn(original, work_dir, prompt, tag, shape_reference=None):
        gen_prompts.append(prompt)
        with Image.open(original) as img:
            sizes.append(img.size)
        return original

    def vision_fn(prompt, images, work_dir):
        if "crop_1x1" in prompt:
            crop_prompts.append(prompt)
            return 0, CROP
        check_prompts.append(prompt)
        return 0, _pass(_file_of(prompt))

    vdir = tmp_path / "vdir"
    result = single_pass.generate(
        src, sel, vdir, tmp_path / "work", _cfg(), {},
        generate_fn=generate_fn, vision_fn=vision_fn, variants=("iron",),
        brand_avoid={"d.jpg": hit})
    # 生成阶段不再要求扣除商标；裁切规划提示词带上商标坐标要求避开
    assert "品牌标志避让" not in gen_prompts[0]
    assert all(size == (800, 600) for size in sizes)
    assert crop_prompts and "商标避让" in crop_prompts[0]
    assert "[0.100,0.100,0.200,0.200]" in crop_prompts[0]
    assert "不得要求擦除" in crop_prompts[0]
    # 视觉自检仍标记品牌命中，但要求原比例成品完整保留商标
    assert check_prompts and "品牌标志避让" in check_prompts[0]
    assert "不得移除" in check_prompts[0]
    assert result.failures == []

    # 原比例成品保留红色商标；1:1 与 3:4 裁切成品都已避开该区域
    import numpy as np

    def red_count(path):
        with Image.open(path) as img:
            arr = np.asarray(img.convert("RGB"))
        return int(((arr[:, :, 0] > 180) & (arr[:, :, 1] < 80)
                    & (arr[:, :, 2] < 80)).sum())

    assert red_count(vdir / "uncropped" / "d.jpg") > 0
    for rel in ("refined/细节图-1-成品图.jpg", "detail3x4/细节图-1-成品图.jpg"):
        assert red_count(vdir / rel) == 0, rel


def test_unlisted_emblem_does_not_push_detail_crop_away_from_focus(tmp_path):
    from pipeline import brands
    src = tmp_path / "src"
    _image(src / "d.jpg")
    with Image.open(src / "d.jpg") as img:
        from PIL import ImageDraw
        ImageDraw.Draw(img).rectangle((300, 250, 500, 350), fill=(255, 0, 0))
        img.save(src / "d.jpg")
    sel = _sel(main="", details=["d.jpg"], has_background={"d.jpg": True})
    hit = BrandHit(
        file="d.jpg", brand_id=brands.UNLISTED_BRAND_ID,
        brand_name=brands.UNLISTED_BRAND.name,
        boxes=((0.375, 0.417, 0.25, 0.167),))
    check_prompts, crop_prompts = [], []

    def generate_fn(original, work_dir, prompt, tag, shape_reference=None):
        return original

    def vision_fn(prompt, images, work_dir):
        if "crop_1x1" in prompt:
            crop_prompts.append(prompt)
            return 0, CROP
        check_prompts.append(prompt)
        return 0, _pass(_file_of(prompt))

    vdir = tmp_path / "vdir"
    result = single_pass.generate(
        src, sel, vdir, tmp_path / "work", _cfg(), {},
        generate_fn=generate_fn, vision_fn=vision_fn, variants=("iron",),
        brand_avoid={"d.jpg": hit})
    assert result.failures == []
    assert crop_prompts and "商标避让" not in crop_prompts[0]
    assert check_prompts and "品牌标志避让" in check_prompts[0]

    import numpy as np

    def red_count(path):
        with Image.open(path) as img:
            arr = np.asarray(img.convert("RGB"))
        return int(((arr[:, :, 0] > 180) & (arr[:, :, 1] < 80)
                    & (arr[:, :, 2] < 80)).sum())

    for rel in ("refined/细节图-1-成品图.jpg", "detail3x4/细节图-1-成品图.jpg"):
        assert red_count(vdir / rel) > 0, rel


def test_crop_failure_preserves_uncropped_and_other_images_continue(tmp_path):
    src = tmp_path / "src"
    for name in ("main.jpg", "d1.jpg"):
        _image(src / name)
    sel = _sel(main="main.jpg", details=["d1.jpg"])

    def generate_fn(original, work_dir, prompt, tag, shape_reference=None):
        return original

    def vision_fn(prompt, images, work_dir):
        if "crop_1x1" in prompt:
            return 0, ("bad" if "图片类型是：细节图" in prompt else CROP)
        return 0, _pass(_file_of(prompt))

    vdir = tmp_path / "vdir"
    result = single_pass.generate(
        src, sel, vdir, tmp_path / "work", _cfg(), {},
        generate_fn=generate_fn, vision_fn=vision_fn, variants=("iron",))
    assert (vdir / "refined/主图-成品图.png").is_file()
    assert (vdir / "refined/main3x4/主图-成品图.png").is_file()
    assert (vdir / "uncropped/d1.jpg").is_file()
    assert not (vdir / "refined/细节图-1-成品图.jpg").exists()
    assert not (vdir / "detail3x4/细节图-1-成品图.jpg").exists()
    assert (vdir / "refined/白底图-成品图.png").is_file()
    assert (vdir / "refined/规格图-成品图.jpg").is_file()
    assert [(f["file"], f["stage"]) for f in result.failures] == [("d1.jpg", "crop")]
    assert any(a.kind == "uncropped" and a.original == "d1.jpg"
               for a in result.assets)


def _brand_origin_and_generated(tmp_path):
    """原图主体为紫色、生成图为绿色且分辨率更低，用来区分裁切来源。"""
    from PIL import ImageDraw

    src = tmp_path / "src"
    src.mkdir(parents=True, exist_ok=True)
    orig = Image.new("RGB", (1800, 1200), (245, 245, 245))
    draw = ImageDraw.Draw(orig)
    draw.rectangle((500, 350, 1300, 850), fill=(140, 20, 200))
    draw.rectangle((30, 24, 170, 130), fill=(255, 0, 0))
    orig.save(src / "d.jpg", quality=95)
    generated = tmp_path / "generated.jpg"
    gen = Image.new("RGB", (600, 400), (245, 245, 245))
    ImageDraw.Draw(gen).rectangle((166, 116, 433, 283), fill=(20, 160, 20))
    gen.save(generated, quality=95)
    return src, generated


def test_brand_hit_detail_crops_original_with_brand_marked_preview(tmp_path):
    src, generated = _brand_origin_and_generated(tmp_path)
    sel = _sel(main="", details=["d.jpg"], has_background={"d.jpg": True})
    hit = BrandHit(file="d.jpg", brand_id="b", brand_name="B",
                   boxes=((0.02, 0.02, 0.08, 0.08),))
    crop_previews = []

    def generate_fn(original, work_dir, prompt, tag, shape_reference=None):
        return generated

    def vision_fn(prompt, images, work_dir):
        if "crop_1x1" in prompt:
            crop_previews.append(Path(images[0]))
            return 0, CROP
        return 0, _pass(_file_of(prompt))

    vdir = tmp_path / "vdir"
    result = single_pass.generate(
        src, sel, vdir, tmp_path / "work", _cfg(), {},
        generate_fn=generate_fn, vision_fn=vision_fn, variants=("iron",),
        brand_avoid={"d.jpg": hit})
    assert result.failures == []
    assert len(crop_previews) == 1
    with Image.open(crop_previews[0]) as img:
        preview = img.convert("RGB")
    assert max(preview.size) <= 1280
    r, g, b = preview.getpixel((preview.width // 2, preview.height // 2))
    assert r > 100 and b > 150 and g < 80, (r, g, b)
    reds = [preview.getpixel((x, y))
            for x in range(round(0.15 * preview.width))
            for y in range(round(0.2 * preview.height))]
    assert any(px[0] > 160 and px[1] < 110 and px[2] < 110 for px in reds)

    for rel, size, point in (
            ("refined/细节图-1-成品图.jpg", (1200, 1200), (600, 600)),
            ("detail3x4/细节图-1-成品图.jpg", (900, 1200), (450, 600))):
        with Image.open(vdir / rel) as img:
            assert img.size == size
            r, g, b = img.convert("RGB").getpixel(point)
        assert r > 100 and b > 150 and g < 80, (rel, (r, g, b))


def test_non_brand_detail_still_crops_generated_image(tmp_path):
    src, generated = _brand_origin_and_generated(tmp_path)
    sel = _sel(main="", details=["d.jpg"], has_background={"d.jpg": True})

    def generate_fn(original, work_dir, prompt, tag, shape_reference=None):
        return generated

    def vision_fn(prompt, images, work_dir):
        if "crop_1x1" in prompt:
            return 0, CROP
        return 0, _pass(_file_of(prompt))

    vdir = tmp_path / "vdir"
    result = single_pass.generate(
        src, sel, vdir, tmp_path / "work", _cfg(), {},
        generate_fn=generate_fn, vision_fn=vision_fn, variants=("iron",))
    assert result.failures == []
    with Image.open(vdir / "refined/细节图-1-成品图.jpg") as img:
        r, g, b = img.convert("RGB").getpixel((600, 600))
    assert g > 120 and r < 80 and b < 80, (r, g, b)
