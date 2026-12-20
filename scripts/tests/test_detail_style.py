"""细节图背景色与上下留白：配置默认值、渲染统一底色与留白边。"""

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import yaml
from PIL import Image, ImageDraw

from pipeline import layout
from pipeline.config import DetailConfig, load_config

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "assets" / "config.yaml"
WATERMARK = {"text": "", "font": "arialbd.ttf", "size": 40,
             "color": "#FFFFFF", "position_y": 0.5}
RULE = {"canvas": [1200, 1200], "dpi": 72}


def _detail_source(tmp_path, color=(220, 219, 213), subject=True):
    src = Image.new("RGB", (1200, 1200), color)
    if subject:
        ImageDraw.Draw(src).rectangle((420, 300, 780, 900), fill=(180, 60, 60))
    path = tmp_path / "detail.jpg"
    src.save(path)
    return path


def _close(actual, expected, tol=3):
    return all(abs(a - e) <= tol for a, e in zip(actual, expected))


def test_template_detail_defaults():
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    assert data["detail"] == {"background": "#EFEFEF",
                              "padding_top": 10, "padding_bottom": 10}


def test_missing_detail_section_uses_defaults(tmp_path):
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    data.pop("detail", None)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    assert load_config(path).detail == DetailConfig(
        background="#EFEFEF", padding_top=10, padding_bottom=10)


def test_invalid_detail_values_fall_back(tmp_path):
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    data["detail"] = {"background": "efefef", "padding_top": -1,
                      "padding_bottom": "abc"}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    assert load_config(path).detail == DetailConfig(
        background="#EFEFEF", padding_top=10, padding_bottom=10)


def test_valid_detail_values_are_normalized(tmp_path):
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    data["detail"] = {"background": "#c8d8e8", "padding_top": 30,
                      "padding_bottom": 0}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    detail = load_config(path).detail
    assert (detail.background, detail.padding_top, detail.padding_bottom) == (
        "#C8D8E8", 30, 0)


def test_render_detail_unifies_background_and_adds_padding(tmp_path):
    """源图旧灰底 #DCDBD5 统一成 #EFEFEF，上下各留 10px 纯白边。"""
    src = _detail_source(tmp_path)
    out = layout.render_detail(src, tmp_path / "out.jpg", "#EFEFEF",
                               WATERMARK, RULE, padding=(10, 10))

    with Image.open(out) as img:
        assert img.size == (1200, 1200)
        rgb = img.convert("RGB")
        for x in (0, 600, 1199):
            for y in (0, 5, 9, 1190, 1195, 1199):
                assert _close(rgb.getpixel((x, y)), (255, 255, 255)), (x, y)
        # 内容区主体外的背景统一成配置色，主体保持
        assert _close(rgb.getpixel((40, 600)), (239, 239, 239))
        assert rgb.getpixel((600, 600))[0] > 150 and rgb.getpixel((600, 600))[1] < 120


def test_render_detail_custom_background_and_asymmetric_padding(tmp_path):
    src = _detail_source(tmp_path)
    out = layout.render_detail(src, tmp_path / "out.jpg", "#C8D8E8",
                               WATERMARK, RULE, padding=(30, 5))

    with Image.open(out) as img:
        rgb = img.convert("RGB")
        target = (200, 216, 232)
        for x in (0, 600, 1199):
            for y in (0, 15, 29):
                assert _close(rgb.getpixel((x, y)), (255, 255, 255)), (x, y)
            # 底部仅 5px 纯白边，紧邻内容的一行受 JPEG 色度采样影响，放宽容差
            for y in (1195, 1199):
                assert _close(rgb.getpixel((x, y)), (255, 255, 255), tol=10), (x, y)
        assert _close(rgb.getpixel((40, 600)), target)
        assert rgb.getpixel((600, 600))[0] > 150 and rgb.getpixel((600, 600))[1] < 120


def test_render_detail_keeps_full_fabric_content(tmp_path):
    """满幅面料特写无背景可替换：内容像素原样保留，只在上下加纯白边。"""
    src = Image.new("RGB", (1200, 1200), (120, 80, 160))
    path = tmp_path / "fabric.jpg"
    src.save(path)
    out = layout.render_detail(path, tmp_path / "out.jpg", "#EFEFEF",
                               WATERMARK, RULE, padding=(10, 10))

    with Image.open(out) as img:
        rgb = img.convert("RGB")
        assert _close(rgb.getpixel((600, 0)), (255, 255, 255))
        assert _close(rgb.getpixel((600, 1199)), (255, 255, 255))
        assert _close(rgb.getpixel((600, 600)), (120, 80, 160))


def test_render_all_uses_detail_settings_for_all_details(tmp_path):
    src = _detail_source(tmp_path)
    detail = {"background": "#C8D8E8", "padding_top": 30, "padding_bottom": 5}
    refined = SimpleNamespace(assets=[], detail_jpgs=[src], main_png=None)
    rule = {"canvas": [400, 400], "dpi": 72}

    outs = layout.render_all(refined, tmp_path / "out", "top", "", rule,
                             WATERMARK, detail=detail)

    with Image.open(outs[0]) as img:
        rgb = img.convert("RGB")
        assert img.size == (400, 400)
        assert _close(rgb.getpixel((200, 0)), (255, 255, 255))
        assert _close(rgb.getpixel((200, 399)), (255, 255, 255))
        assert _close(rgb.getpixel((40, 200)), (200, 216, 232))
        assert rgb.getpixel((200, 200))[0] > 150 and rgb.getpixel((200, 200))[1] < 120


def test_render_detail_keeps_non_uniform_fabric_colors(tmp_path):
    """紧裁衣身/面料细节图边缘颜色不均匀：不能把主体外误当纯色背景漂白。"""
    src = Image.new("RGB", (1200, 1200), (150, 176, 216))
    draw = ImageDraw.Draw(src)
    # 模拟真实紧裁商品图：四角是衣身/阴影的不同颜色，中间有一条深色折痕
    draw.rectangle((0, 0, 280, 280), fill=(156, 183, 222))
    draw.rectangle((920, 0, 1200, 280), fill=(229, 229, 228))
    draw.rectangle((0, 920, 280, 1200), fill=(146, 172, 212))
    draw.rectangle((920, 920, 1200, 1200), fill=(143, 169, 208))
    draw.line((0, 820, 1200, 300), fill=(70, 90, 135), width=90)
    path = tmp_path / "fabric.jpg"
    src.save(path, "JPEG", quality=95)
    before = Image.open(path).convert("RGB").getpixel((200, 620))

    out = layout.render_detail(path, tmp_path / "out.png", "#EFEFEF",
                               WATERMARK, RULE, padding=(0, 0))

    with Image.open(out) as img:
        after = img.convert("RGB").getpixel((200, 620))
    assert _close(after, before, tol=6), (before, after)
    assert not _close(after, (239, 239, 239), tol=20)


def test_render_detail_samples_background_outside_subject_mask(tmp_path):
    """背景取色以主体掩膜外的实际背景为准，不能只看四角/边缘色。"""
    src = Image.new("RGB", (1200, 1200), (210, 210, 210))
    draw = ImageDraw.Draw(src)
    # 四角和外圈偏暗，主体周围的大面积背景是 (210,210,210)
    draw.rectangle((0, 0, 1199, 47), fill=(180, 180, 180))
    draw.rectangle((0, 1152, 1199, 1199), fill=(180, 180, 180))
    draw.rectangle((0, 0, 47, 1199), fill=(180, 180, 180))
    draw.rectangle((1152, 0, 1199, 1199), fill=(180, 180, 180))
    draw.rectangle((400, 300, 800, 900), fill=(180, 60, 60))
    path = tmp_path / "detail.png"
    src.save(path)

    out = layout.render_detail(path, tmp_path / "out.png", "#EFEFEF",
                               WATERMARK, RULE, padding=(0, 0))

    with Image.open(out) as img:
        rgb = img.convert("RGB")
        # 以主体外主要背景 (210) 为基准：210 + (239-210) = 239
        assert _close(rgb.getpixel((200, 600)), (239, 239, 239), tol=2)
        assert rgb.getpixel((200, 600))[0] < 250
        assert rgb.getpixel((600, 600))[0] > 150 and rgb.getpixel((600, 600))[1] < 120


def test_background_outside_subject_excludes_subject_edge_halo():
    """主体边缘过渡色不能混入背景色统计。"""
    rgb = np.full((30, 30, 3), 200, dtype=np.uint8)
    mask = np.zeros((30, 30), dtype=bool)
    mask[5:25, 5:25] = True
    rgb[2:28, 2:28] = 40  # 掩膜外 3px 抗锯齿/光晕过渡带
    rgb[5:25, 5:25] = 120

    current = layout._background_outside_subject(rgb, mask)

    assert current is not None
    assert _close(current, (200, 200, 200), tol=1)


def test_render_all_skips_background_unify_for_material_detail(tmp_path):
    """无背景材质特写（has_background=False）即使四角均匀也不做背景改色。"""
    from pipeline.refine import RefinedAsset

    src = _detail_source(tmp_path)  # 均匀 #DCDBD5 底 + 红矩形，若统一会被改成 #EFEFEF
    refined = SimpleNamespace(assets=[
        RefinedAsset("detail", "iron", src, "mat.jpg", "", 1, has_background=False)])
    rule = {"canvas": [1200, 1200], "dpi": 72}

    outs = layout.render_all(refined, tmp_path / "out", "top", "", rule,
                             WATERMARK, detail={"background": "#EFEFEF",
                                                "padding_top": 0, "padding_bottom": 0})

    with Image.open(outs[0]) as img:
        rgb = img.convert("RGB")
        assert _close(rgb.getpixel((40, 600)), (220, 219, 213), tol=6)
