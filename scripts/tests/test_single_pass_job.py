import json
from pathlib import Path
import pytest
from PIL import Image, ImageDraw
from pipeline import single_pass
from pipeline.config import DoubaoConfig
from pipeline.select import Selection

CROP = '{"crop_1x1":[0.1,0.1,0.8,0.8],"crop_3x4":[0.1,0.1,0.8,0.8]}'


def _cfg():
    return DoubaoConfig(cli="doubao.cmd", timeout_seconds=60, occupied_retries=0,
                        occupied_retry_delay=0, kill_gui=False, kill_image="",
                        work_max_edge=2000, daily_task_limit=10)


def _image(path, bg=(255, 255, 255), size=(800, 600), shape=(30, 60, 200)):
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, bg)
    w, h = size
    ImageDraw.Draw(img).rectangle(
        (round(w * 0.25), round(h * 0.25), round(w * 0.75), round(h * 0.75)),
        fill=shape)
    img.save(path)
    return path


def _transparent(path, size=(800, 600)):
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    w, h = size
    ImageDraw.Draw(img).rectangle(
        (round(w * 0.25), round(h * 0.25), round(w * 0.75), round(h * 0.75)),
        fill=(30, 60, 200, 255))
    img.save(path)
    return path


def _run(tmp_path, prod, **kw):
    orig_root = tmp_path / "src"
    prod(orig_root)
    name = kw.pop("name")
    sel = Selection(main=name if kw.pop("main", False) else "",
                    details=[name] if kw.pop("detail", False) else [],
                    purposes={name: "wash_label"} if kw.pop("wash", False) else {},
                    category="top", material=kw.pop("material", "cotton"),
                    has_background={name: kw.pop("has_background", True)})
    calls = {"gen": 0, "vision": [], "shape": [], "prompts": []}

    def generate_fn(original, work_dir, prompt, tag, shape_reference=None):
        calls["gen"] += 1
        calls["shape"].append(shape_reference)
        calls["prompts"].append(prompt)
        output = kw.get("output")
        if callable(output):
            return output(calls["gen"], original)
        return output or original

    def vision_fn(prompt, images, work_dir):
        kind = "crop" if "crop_1x1" in prompt else "check"
        calls["vision"].append((kind, prompt))
        if kind == "crop":
            n = sum(1 for k, _ in calls["vision"] if k == "crop")
            return kw["crop_fn"](n) if "crop_fn" in kw else (0, CROP)
        n = sum(1 for k, _ in calls["vision"] if k == "check")
        return kw["check_fn"](prompt, n) if "check_fn" in kw else (0, json.dumps(
            {"results": [{"file": name, "passed": True, "issues": []}]}))

    vdir = tmp_path / "vdir"
    work = tmp_path / "work"
    result = single_pass.generate(
        orig_root, sel, vdir, work, _cfg(), {}, generate_fn=generate_fn,
        vision_fn=vision_fn, variants=("iron",), progress=None, reuse=False,
        verify_rules={"visual_check": True})
    return result, calls, vdir


def test_main_full_path_outputs_and_call_counts(tmp_path):
    generated = _transparent(tmp_path / "generated.png")
    result, calls, vdir = _run(tmp_path, lambda r: _image(r / "m.jpg"),
                               name="m.jpg", main=True, output=generated)
    assert calls["gen"] == 1
    assert [k for k, _ in calls["vision"]] == ["check", "crop"]
    assert result.failures == []
    with Image.open(vdir / "uncropped/m.png") as img:
        assert max(img.size) >= 4096
        assert "A" in img.getbands() and img.getpixel((0, 0))[3] == 0
    with Image.open(vdir / "refined/主图-成品图.png") as img:
        assert img.size == (1200, 1200) and "A" in img.getbands()
        assert img.getpixel((0, 0))[3] == 0
        assert img.getpixel((600, 600))[3] > 0
    with Image.open(vdir / "refined/main3x4/主图-成品图.png") as img:
        assert img.size == (900, 1200) and "A" in img.getbands()
    assert (vdir / single_pass.MARKER).is_file()
    assert json.loads((vdir / "failures.json").read_text(encoding="utf-8")) == []


def test_opaque_main_output_is_not_rejected_for_missing_transparency(tmp_path, monkeypatch):
    from pipeline import single_pass as sp_mod

    def fake_up(img, edge):
        scale = edge / max(img.size)
        return img.resize((max(1, round(img.width * scale)),
                           max(1, round(img.height * scale))),
                          Image.Resampling.LANCZOS)

    monkeypatch.setattr(sp_mod.upscale, "upscale", fake_up)
    result, calls, vdir = _run(tmp_path, lambda r: _image(r / "m.jpg"),
                               name="m.jpg", main=True)
    assert calls["gen"] == 1 and result.failures == []
    with Image.open(vdir / "uncropped/m.png") as img:
        assert img.format == "PNG" and max(img.size) >= 4096
    with Image.open(vdir / "refined/主图-成品图.png") as img:
        assert img.size == (1200, 1200) and img.mode == "RGBA"


def test_main_black_background_output_is_keyed_and_passes_once(tmp_path, monkeypatch):
    from pipeline import single_pass as sp_mod

    def fake_up(img, edge):
        scale = edge / max(img.size)
        return img.resize((max(1, round(img.width * scale)),
                           max(1, round(img.height * scale))),
                          Image.Resampling.LANCZOS)

    monkeypatch.setattr(sp_mod.upscale, "upscale", fake_up)

    def output(_n, original):
        img = Image.new("RGB", (800, 600), (0, 0, 0))
        ImageDraw.Draw(img).rectangle((200, 150, 600, 450), fill=(38, 40, 53))
        path = tmp_path / "black_bg.png"
        img.save(path)
        return path

    result, calls, vdir = _run(tmp_path, lambda r: _image(r / "m.jpg", shape=(38, 40, 53)),
                               name="m.jpg", main=True, output=output)
    assert calls["gen"] == 1 and calls["vision"][0][0] == "check"
    assert result.failures == []
    with Image.open(vdir / "refined/主图-成品图.png") as img:
        assert img.mode == "RGBA" and img.getpixel((0, 0))[3] == 0
        assert img.getpixel((600, 600))[3] > 0


def test_main_white_background_output_is_keyed_and_passes_once(tmp_path, monkeypatch):
    from pipeline import single_pass as sp_mod

    def fake_up(img, edge):
        scale = edge / max(img.size)
        return img.resize((max(1, round(img.width * scale)),
                           max(1, round(img.height * scale))),
                          Image.Resampling.LANCZOS)

    monkeypatch.setattr(sp_mod.upscale, "upscale", fake_up)

    def output(_n, original):
        img = Image.new("RGB", (800, 600), (254, 254, 254))
        ImageDraw.Draw(img).rectangle((200, 150, 600, 450), fill=(38, 40, 53))
        path = tmp_path / "white_bg.png"
        img.save(path)
        return path

    result, calls, vdir = _run(tmp_path, lambda r: _image(r / "m.jpg", shape=(38, 40, 53)),
                               name="m.jpg", main=True, output=output)
    assert calls["gen"] == 1 and result.failures == []
    with Image.open(vdir / "refined/主图-成品图.png") as img:
        assert img.mode == "RGBA" and img.getpixel((0, 0))[3] == 0
        assert img.getpixel((600, 600))[3] > 0


def _wide_subject_png(path, size=(1000, 600), box=(100, 100, 900, 560),
                      fill=(38, 40, 53, 255)):
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(img).rectangle((box[0], box[1], box[2] - 1, box[3] - 1),
                                  fill=fill)
    img.save(path)
    return path


def test_main_3x4_extends_background_when_subject_cannot_fit(tmp_path, monkeypatch):
    from pipeline import single_pass as sp_mod

    def fake_up(img, edge):
        scale = edge / max(img.size)
        return img.resize((max(1, round(img.width * scale)),
                           max(1, round(img.height * scale))),
                          Image.Resampling.LANCZOS)

    monkeypatch.setattr(sp_mod.upscale, "upscale", fake_up)

    def make_original(root):
        path = root / "m.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        img = Image.new("RGB", (1000, 600), (255, 255, 255))
        ImageDraw.Draw(img).rectangle((100, 100, 899, 559), fill=(38, 40, 53))
        img.save(path)
        return path

    def output(_n, _original):
        return _wide_subject_png(tmp_path / "wide.png")

    result, calls, vdir = _run(tmp_path, make_original, name="m.jpg",
                               main=True, output=output)
    assert calls["gen"] == 1 and result.failures == []
    with Image.open(vdir / "refined/main3x4/主图-成品图.png") as img:
        assert img.size == (900, 1200) and img.mode == "RGBA"
        alpha = img.getchannel("A")
        left, top, right, bottom = alpha.getbbox()
        assert left > 0 and top > 0 and right < 900 and bottom < 1200
        assert right - left == pytest.approx(900 * 0.92, abs=12)
        assert (right - left) / (bottom - top) == pytest.approx(800 / 460, abs=0.05)


def test_main_3x4_expands_box_to_keep_subject_within_source(tmp_path, monkeypatch):
    from pipeline import single_pass as sp_mod

    def fake_up(img, edge):
        scale = edge / max(img.size)
        return img.resize((max(1, round(img.width * scale)),
                           max(1, round(img.height * scale))),
                          Image.Resampling.LANCZOS)

    monkeypatch.setattr(sp_mod.upscale, "upscale", fake_up)

    def make_original(root):
        path = root / "m.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        img = Image.new("RGB", (1000, 800), (255, 255, 255))
        ImageDraw.Draw(img).rectangle((350, 150, 649, 599), fill=(38, 40, 53))
        img.save(path)
        return path

    def output(_n, _original):
        return _wide_subject_png(tmp_path / "tall.png", size=(1000, 800),
                                 box=(350, 150, 650, 600))

    # 识图模型给了偏离主体的裁切框（漏掉主体上半部分）
    tiny_crop = '{"crop_1x1":[0.35,0.35,0.35,0.35],"crop_3x4":[0.35,0.35,0.35,0.35]}'
    result, calls, vdir = _run(tmp_path, make_original, name="m.jpg",
                               main=True, output=output,
                               crop_fn=lambda n: (0, tiny_crop))
    assert calls["gen"] == 1 and result.failures == []
    with Image.open(vdir / "refined/main3x4/主图-成品图.png") as img:
        assert img.size == (900, 1200) and img.mode == "RGBA"
        alpha = img.getchannel("A")
        left, top, right, bottom = alpha.getbbox()
        # 竖长主体（300×450）在 3:4 画布中按高度受限完整缩放，没有被截断
        assert (right - left) / (bottom - top) == pytest.approx(300 / 450, abs=0.05)
        assert bottom - top >= 1100


def test_main_edge_touch_keeps_subject_touching_without_extra_blank(
        tmp_path, monkeypatch):
    from pipeline import single_pass as sp_mod

    def fake_up(img, edge):
        scale = edge / max(img.size)
        return img.resize((max(1, round(img.width * scale)),
                           max(1, round(img.height * scale))),
                          Image.Resampling.LANCZOS)

    monkeypatch.setattr(sp_mod.upscale, "upscale", fake_up)

    def output(_n, _original):
        return _wide_subject_png(tmp_path / "edge.png", size=(1000, 600),
                                 box=(0, 60, 1000, 600))

    result, _calls, vdir = _run(
        tmp_path, lambda r: _image(r / "m.jpg", bg=(239, 239, 239)),
        name="m.jpg", main=True, output=output)
    assert result.failures == []
    for path, (width, height) in (
            (vdir / "refined/主图-成品图.png", (1200, 1200)),
            (vdir / "refined/main3x4/主图-成品图.png", (900, 1200))):
        with Image.open(path) as img:
            assert img.size == (width, height)
            left, top, right, bottom = img.getchannel("A").getbbox()
            # 原图左/右/下贴边，扩画布后仍贴边；只有原本有留白的顶部补透明画布
            assert (left, right, bottom) == (0, width, height)
            assert top > 0


def test_detail_background_edge_touch_extends_with_bg_color(tmp_path, monkeypatch):
    from pipeline import single_pass as sp_mod

    def fake_up(img, edge):
        scale = edge / max(img.size)
        return img.resize((max(1, round(img.width * scale)),
                           max(1, round(img.height * scale))),
                          Image.Resampling.LANCZOS)

    monkeypatch.setattr(sp_mod.upscale, "upscale", fake_up)

    def output(_n, _original):
        path = tmp_path / "detail_edge.jpg"
        img = Image.new("RGB", (1000, 600), (239, 239, 239))
        ImageDraw.Draw(img).rectangle((0, 60, 999, 599), fill=(30, 60, 200))
        img.save(path)
        return path

    result, _calls, vdir = _run(tmp_path, lambda r: _image(r / "d.jpg"),
                                name="d.jpg", detail=True, output=output)
    assert result.failures == []
    with Image.open(vdir / "refined/细节图-1-成品图.jpg") as img:
        assert img.size == (1200, 1200)
        bg = img.getpixel((600, 10))
        subject = img.getpixel((5, 1195))
        assert bg == pytest.approx((239, 239, 239), abs=8)
        assert subject == pytest.approx((30, 60, 200), abs=25)
    with Image.open(vdir / "detail3x4/细节图-1-成品图.jpg") as img:
        assert img.size == (900, 1200)
        # 上下 10px 为细节图标准白边，主体底部保持贴边不被白边裁掉
        assert img.getpixel((5, 1195)) == pytest.approx((255, 255, 255), abs=5)
        assert img.getpixel((5, 1180)) == pytest.approx((30, 60, 200), abs=25)
        assert img.getpixel((600, 80)) == pytest.approx((239, 239, 239), abs=8)


def test_detail_crop_keeps_planned_framing_when_foreground_touches_all_edges():
    from pipeline import crop_plan, single_pass as sp_mod

    img = Image.new("RGB", (1000, 600), (30, 60, 200))
    ImageDraw.Draw(img).rectangle((0, 0, 299, 299), fill=(220, 30, 30))
    box = crop_plan.CropBox(0.0, 0.0, 0.3, 0.5)
    out = sp_mod._detail_crop(
        img, box, (1200, 1200), (0, 0, 1000, 600), (239, 239, 239), (10, 10))
    assert out.size == (1200, 1200)
    # 四边都贴边的细节前景没有可补空白的边，直接按模型框取景（左上红块）
    r, g, b = out.getpixel((100, 100))
    assert r > 180 and b < 80


def test_detail_crop_protects_non_touching_foreground_edge():
    from pipeline import crop_plan, single_pass as sp_mod

    img = Image.new("RGB", (1000, 600), (239, 239, 239))
    ImageDraw.Draw(img).rectangle((0, 100, 999, 599), fill=(30, 60, 200))
    box = crop_plan.CropBox(0.3, 0.3, 0.4, 400 / 600)
    out = sp_mod._detail_crop(
        img, box, (1200, 1200), (0, 100, 1000, 600), (239, 239, 239), (10, 10))
    # 顶部原本有背景留白，模型框不能裁掉前景顶部；扩框保留顶部边界并带背景
    assert out.getpixel((600, 10)) == pytest.approx((239, 239, 239), abs=10)
    assert out.getpixel((600, 100)) == pytest.approx((30, 60, 200), abs=10)


def test_detail_without_background_skips_foreground_extension(tmp_path, monkeypatch):
    from pipeline import single_pass as sp_mod

    calls = []
    monkeypatch.setattr(
        sp_mod.imaging, "foreground_bbox",
        lambda *a, **kw: calls.append((a, kw)) or (100, 100, 700, 500))
    orig = _image(tmp_path / "src" / "d.jpg", bg=(239, 239, 239))
    result, _calls, vdir = _run(
        tmp_path, lambda r: orig, name="d.jpg", detail=True,
        has_background=False, output=lambda n, original: original)
    assert result.failures == []
    assert calls == []
    with Image.open(vdir / "refined/细节图-1-成品图.jpg") as img:
        assert img.size == (1200, 1200)


def test_main_3x4_is_cropped_directly_from_original_ratio_not_from_1x1(tmp_path):
    def make(r):
        p = r / "m.jpg"
        p.parent.mkdir(parents=True, exist_ok=True)
        img = Image.new("RGB", (800, 600), "white")
        # 主体居中不贴边、四角纯白；左半红、右半蓝，两个裁切框都完整包含主体
        ImageDraw.Draw(img).rectangle((300, 150, 399, 449), fill=(255, 0, 0))
        ImageDraw.Draw(img).rectangle((400, 150, 499, 449), fill=(0, 0, 255))
        img.save(p)

    result, _, vdir = _run(
        tmp_path, make, name="m.jpg", main=True,
        crop_fn=lambda n: (0, '{"crop_1x1":[0.375,0.233333,0.4,0.533333],'
                              '"crop_3x4":[0.25,0.15,0.39375,0.7]}'))
    with Image.open(vdir / "refined/main3x4/主图-成品图.png") as tall:
        r, g, b, a = tall.convert("RGBA").getpixel((450, 600))
        assert r > 150 and b < 100 and a > 0


def test_upscale_runs_once_for_uncropped_and_only_on_small_crop_blocks(
        tmp_path, monkeypatch):
    from pipeline import single_pass as sp_mod
    calls = []

    def fake_up(img, min_long_edge):
        calls.append(img.size)
        if max(img.size) >= min_long_edge:
            return img
        scale = min_long_edge / max(img.size)
        return img.resize((max(1, round(img.width * scale)),
                           max(1, round(img.height * scale))),
                          Image.Resampling.LANCZOS)

    monkeypatch.setattr(sp_mod.upscale, "upscale", fake_up)
    # 3000×3000 原比例成品，裁切区域已大于目标尺寸：只有 uncropped 调用超分
    _run(tmp_path / "big", lambda r: _image(r / "m.jpg", size=(3000, 3000)),
         name="m.jpg", main=True,
         crop_fn=lambda n: (0, '{"crop_1x1":[0.1,0.1,0.7,0.7],"crop_3x4":[0.1,0.1,0.7,0.7]}'))
    assert calls == [(3000, 3000)]
    calls.clear()
    # 800×600 原比例成品：按 aspect 校正后 1:1 裁切块 600×600、3:4 裁切块 450×600，
    # 都小于目标尺寸，因此 uncropped + 两个裁切块各调用一次超分
    _run(tmp_path / "small", lambda r: _image(r / "m.jpg"),
         name="m.jpg", main=True,
         crop_fn=lambda n: (0, '{"crop_1x1":[0.1,0.1,0.8,0.8],"crop_3x4":[0.1,0.1,0.8,0.8]}'))
    assert calls == [(800, 600), (600, 600), (450, 600)]


def test_uncropped_verify_failure_still_crops_and_flags_uncropped(
        tmp_path, monkeypatch):
    from pipeline import single_pass as sp_mod
    monkeypatch.setattr(sp_mod.upscale, "upscale", lambda img, edge: img)
    result, calls, vdir = _run(tmp_path, lambda r: _image(r / "m.jpg"),
                               name="m.jpg", main=True,
                               check_fn=lambda p, n: (0, json.dumps(
                                   {"results": [{"file": "m.jpg", "passed": True,
                                                 "issues": []}]})))
    assert calls["gen"] == 1
    assert result.failures[0]["stage"] == "crop"
    assert result.failures[0].get("uncropped_failed") is True
    assert "原比例" in result.failures[0]["reason"]
    assert not (vdir / "uncropped/m.png").exists()
    assert (vdir / "refined/主图-成品图.png").is_file()
    assert (vdir / "refined/main3x4/主图-成品图.png").is_file()
    kinds = {a.kind for a in result.assets}
    assert {"main", "main3x4"} <= kinds and "uncropped" not in kinds
    assert dict(result.verdicts)["m.jpg"].passed is False


def test_crop_plan_failure_records_failed_verdict(tmp_path):
    result, _calls, vdir = _run(tmp_path, lambda r: _image(r / "m.jpg"),
                                name="m.jpg", main=True,
                                crop_fn=lambda n: (0, "bad"))
    assert (vdir / "uncropped/m.png").is_file()
    assert dict(result.verdicts)["m.jpg"].passed is False
    assert "crop" in dict(result.verdicts)["m.jpg"].failed


def test_detail_and_wash_paths_and_wash_skips_visual_check(tmp_path):
    res_d, calls_d, vdir_d = _run(tmp_path, lambda r: _image(r / "d.jpg", (239, 239, 239)),
                                  name="d.jpg", detail=True)
    assert [k for k, _ in calls_d["vision"]] == ["check", "crop"]
    assert res_d.failures == []
    with Image.open(vdir_d / "refined/细节图-1-成品图.jpg") as img:
        assert img.size == (1200, 1200)
    with Image.open(vdir_d / "detail3x4/细节图-1-成品图.jpg") as img:
        assert img.size == (900, 1200)

    res_w, calls_w, vdir_w = _run(tmp_path, lambda r: _image(r / "w.jpg", (240, 240, 240)),
                                  name="w.jpg", wash=True)
    assert [k for k, _ in calls_w["vision"]] == ["crop"]
    assert res_w.failures == []
    with Image.open(vdir_w / "refined/水洗标-1-成品图.jpg") as img:
        assert img.size == (1200, 1200)


def test_self_check_failure_regenerates_with_feedback(tmp_path):
    def check(prompt, n):
        if n == 1:
            return 0, json.dumps({"results": [{"file": "m.jpg", "passed": False,
                                               "issues": ["一只衣袖变成两只"]}]})
        return 0, json.dumps({"results": [{"file": "m.jpg", "passed": True, "issues": []}]})

    result, calls, vdir = _run(tmp_path, lambda r: _image(r / "m.jpg"),
                               name="m.jpg", main=True, check_fn=check)
    assert calls["gen"] == 2
    # 视觉调用顺序：check(a1)、check(a2)、crop；失败原因反馈给生图模型，但不回灌给自检模型
    assert "一只衣袖变成两只" in calls["prompts"][1]
    assert "一只衣袖变成两只" not in calls["vision"][1][1]
    assert result.failures == [] and (vdir / "refined/主图-成品图.png").is_file()


def test_four_failures_record_stage_generate_without_assets(tmp_path):
    fail = lambda p, n: (0, json.dumps({"results": [{"file": "m.jpg",
                                                      "passed": False, "issues": ["纹理错误"]}]}))
    result, calls, vdir = _run(tmp_path, lambda r: _image(r / "m.jpg"),
                               name="m.jpg", main=True, check_fn=fail)
    assert calls["gen"] == 4
    assert result.assets == []
    f = result.failures[0]
    assert (f["stage"], f["key"], f["attempts"]) == ("generate", "main", 4)
    assert "纹理错误" in f["reason"]
    data = json.loads((vdir / "failures.json").read_text(encoding="utf-8"))
    assert data == result.failures


def test_unparseable_self_check_retries_once_then_fails_without_regenerating(tmp_path):
    result, calls, _ = _run(tmp_path, lambda r: _image(r / "m.jpg"), name="m.jpg",
                            main=True, check_fn=lambda p, n: (0, "无法解析"))
    assert calls["gen"] == 1
    assert [k for k, _ in calls["vision"]] == ["check", "check"]
    assert result.assets == []
    assert result.failures[0]["reason"] == "自检结果无法解析"


def test_program_failure_regenerates_and_wash_tiny_image_fails_after_four(tmp_path):
    tiny = tmp_path / "tiny.jpg"
    Image.new("RGB", (40, 40), "white").save(tiny)
    result, calls, _ = _run(tmp_path, lambda r: _image(r / "w.jpg", (240, 240, 240)),
                            name="w.jpg", wash=True, output=tiny)
    assert calls["gen"] == 4 and calls["vision"] == []
    assert result.assets == [] and result.failures[0]["attempts"] == 4


def test_infrastructure_vision_error_aborts_without_burning_attempts(tmp_path):
    import pytest
    with pytest.raises(RuntimeError, match="code=3"):
        _run(tmp_path, lambda r: _image(r / "m.jpg"), name="m.jpg", main=True,
             check_fn=lambda p, n: (3, "service_unavailable"))
    # 只调用一次生图：不会对同一张图空跑 4 次


def test_crop_plan_retry_and_failure_keeps_uncropped_only(tmp_path):
    result, calls, vdir = _run(tmp_path, lambda r: _image(r / "m.jpg"),
                               name="m.jpg", main=True,
                               crop_fn=lambda n: (0, CROP if n == 2 else "bad"))
    assert result.failures == [] and (vdir / "refined/主图-成品图.png").is_file()

    result2, calls2, vdir2 = _run(tmp_path / "b", lambda r: _image(r / "m.jpg"),
                                  name="m.jpg", main=True,
                                  crop_fn=lambda n: (0, "bad"))
    assert [k for k, _ in calls2["vision"]].count("crop") == 2
    assert result2.failures[0]["stage"] == "crop"
    assert (vdir2 / "uncropped/m.png").is_file()
    assert not (vdir2 / "refined/主图-成品图.png").exists()
    assert result2.assets[0].kind == "uncropped"


def test_generate_failure_keeps_each_attempt_reason(tmp_path):
    orig = _image(tmp_path / "src" / "m.jpg")
    dark = tmp_path / "dark.jpg"
    Image.new("RGB", (800, 600), (10, 10, 10)).save(dark)
    good = _transparent(tmp_path / "good.png")

    def output(attempt, _original):
        return dark if attempt in (1, 3) else good

    def check(prompt, n):
        issue = "背景有涂抹色块" if n == 1 else "袖口复制"
        return 0, json.dumps({"results": [{"file": "m.jpg", "passed": False,
                                            "issues": [issue]}]})

    result, calls, _ = _run(tmp_path, lambda r: orig, name="m.jpg", main=True,
                            output=output, check_fn=check)

    assert calls["gen"] == 4
    f = result.failures[0]
    assert f["reason"] == "袖口复制"
    history = f["attempt_reasons"]
    assert len(history) == 4
    assert "整体亮度" in history[0]
    assert "背景有涂抹色块" in history[1]
    assert "整体亮度" in history[2]
    assert "袖口复制" in history[3]


def test_main_exposure_retry_feeds_back_transparency_requirement(tmp_path):
    orig = _image(tmp_path / "src" / "m.jpg")
    dark = tmp_path / "dark.jpg"
    Image.new("RGB", (800, 600), (10, 10, 10)).save(dark)

    result, calls, _ = _run(tmp_path, lambda r: orig, name="m.jpg", main=True,
                            output=dark)

    assert len(calls["prompts"]) == 4
    assert "主图透明背景必须为真实 alpha=0 透明" in calls["prompts"][1]
    assert "不得用黑色或深色不透明底填充" in calls["prompts"][1]
    assert "主图透明背景必须为真实 alpha=0 透明" not in calls["prompts"][0]
    assert result.failures and result.failures[0]["stage"] == "generate"


def test_seedream_service_unavailable_aborts_without_burning_attempts(tmp_path):
    from pipeline.seedream import SeedreamError

    def fail(_attempt, _original):
        raise SeedreamError("service_unavailable",
                            "service_unavailable: 连接共享服务超时，请稍后重试")

    with pytest.raises(SeedreamError, match="service_unavailable"):
        _run(tmp_path, lambda r: _image(r / "m.jpg"), name="m.jpg", main=True,
             output=fail)


def test_visual_failure_on_hat_triggers_local_repair_before_full_regen(tmp_path):
    def check(prompt, n):
        if n == 1:
            return 0, json.dumps({"results": [{"file": "m.jpg", "passed": False,
                                               "issues": ["帽子偏高，帽型不对"]}]})
        return 0, json.dumps({"results": [{"file": "m.jpg", "passed": True,
                                           "issues": []}]})

    result, calls, _ = _run(tmp_path, lambda r: _image(r / "m.jpg"),
                            name="m.jpg", main=True, check_fn=check)
    assert calls["gen"] == 2
    assert "局部修补" in calls["prompts"][1]
    assert "帽子偏高" in calls["prompts"][1]
    assert calls["shape"][1] is not None and Path(calls["shape"][1]).is_file()
    assert result.failures == []


def test_structure_failure_on_large_sides_skips_local_repair_and_regenerates_full(tmp_path):
    orig = _image(tmp_path / "src" / "m.jpg")
    narrow = tmp_path / "narrow.png"
    sg = Image.new("RGBA", (800, 600), (0, 0, 0, 0))
    ImageDraw.Draw(sg).rectangle((300, 150, 500, 450), fill=(30, 60, 200, 255))
    sg.save(narrow)
    good = _transparent(tmp_path / "good.png")

    def output(attempt, original):
        if attempt == 1:
            return narrow
        if attempt == 2:
            return original  # 整图重生成返回与原图轮廓一致的结果
        return good

    result, calls, _ = _run(tmp_path, lambda r: orig, name="m.jpg", main=True,
                            output=output)
    assert calls["gen"] == 2
    assert "局部修补" not in calls["prompts"][1]
    checks = [kind for kind, _ in calls["vision"] if kind == "check"]
    assert len(checks) == 1  # 第 1 次结构校验直接被拦，不浪费视觉自检
    assert result.failures == []


def test_misaligned_local_repair_is_discarded_and_full_regeneration_follows(tmp_path):
    orig = _image(tmp_path / "src" / "m.jpg")
    bad_patch = tmp_path / "mini.png"
    mini = Image.new("RGB", (800, 600), (255, 255, 255))
    ImageDraw.Draw(mini).rectangle((360, 270, 440, 330), fill=(220, 30, 30))
    mini.save(bad_patch)
    good = _transparent(tmp_path / "good.png")

    def output(attempt, original):
        if attempt == 1:
            return orig  # 轮廓比例正常，但视觉自检报帽子问题
        if attempt == 2:
            return bad_patch  # 局部修补返回缩小居中的整件小图，与裁切框不对齐
        return good

    def check(prompt, n):
        if n == 1:
            return 0, json.dumps({"results": [{"file": "m.jpg", "passed": False,
                                               "issues": ["帽子偏高，帽型不对"]}]})
        return 0, json.dumps({"results": [{"file": "m.jpg", "passed": True,
                                           "issues": []}]})

    result, calls, _ = _run(tmp_path, lambda r: orig, name="m.jpg", main=True,
                            output=output, check_fn=check)
    assert calls["gen"] == 3
    assert "局部修补" in calls["prompts"][1]
    assert "上次局部修补失败" in calls["prompts"][2]
    assert result.failures == []


def test_near_identical_candidate_ignores_contradicted_texture_and_tint_issues(tmp_path):
    orig = _image(tmp_path / "src" / "d.jpg", bg=(239, 239, 239),
                  shape=(230, 230, 228))
    issue = "竖向细罗纹被弱化，表面平滑发亮出现缎面高光，整体偏暖偏黄"
    result, calls, _ = _run(
        tmp_path, lambda r: orig, name="d.jpg", detail=True,
        output=lambda attempt, original: original,
        check_fn=lambda prompt, n: (0, json.dumps(
            {"results": [{"file": "d.jpg", "passed": False,
                          "issues": [issue]}]})))
    assert calls["gen"] == 1 and result.failures == []
    filtered = list((tmp_path / "work").rglob("filtered_issues.json"))
    assert filtered and issue in filtered[0].read_text(encoding="utf-8")


def test_local_edge_rib_change_keeps_visual_issue_and_retries(tmp_path):
    orig = _image(tmp_path / "src" / "d.jpg", bg=(239, 239, 239),
                  shape=(230, 230, 228))
    changed = tmp_path / "changed.jpg"
    img = Image.open(orig).copy()
    ImageDraw.Draw(img).rectangle((200, 150, 270, 190), fill=(160, 160, 158))
    img.save(changed)
    issue = "袖口边缘罗纹被抹平发亮，锁边针脚消失，改成了平滑折边"

    def output(attempt, original):
        return changed if attempt == 1 else original

    def check(prompt, n):
        passed = n > 1
        return 0, json.dumps({"results": [{"file": "d.jpg", "passed": passed,
                                           "issues": [] if passed else [issue]}]})

    result, calls, _ = _run(
        tmp_path, lambda r: orig, name="d.jpg", detail=True,
        output=output, check_fn=check)
    assert calls["gen"] == 2
    assert issue in calls["prompts"][1]
    assert result.failures == []
    assert not list((tmp_path / "work").rglob("filtered_issues.json"))


def test_knit_detail_prompt_includes_45_degree_fold_rule(tmp_path):
    result, calls, _ = _run(tmp_path, lambda r: _image(r / "d.jpg", (239, 239, 239)),
                            name="d.jpg", detail=True, material="knit")
    assert result.failures == []
    prompt = calls["prompts"][0]
    assert "斜45°" in prompt
    assert "针织/罗纹等竖向织纹" in prompt
    assert "织纹必须沿布面连续贯通" in prompt
