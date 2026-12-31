"""Seedream 成品颜色锚定：主体颜色向原图稳健分位数靠拢，背景不动。"""

import numpy as np
from PIL import Image, ImageDraw

from pipeline import refine


def _gradient(base, size=(160, 160)):
    arr = np.zeros((size[1], size[0], 3), dtype=np.uint8)
    for y in range(size[1]):
        for x in range(size[0]):
            wave = int((x + y) / (size[0] + size[1]) * 60) - 30
            arr[y, x] = np.clip(np.array(base, dtype=int) + wave, 0, 255)
    return Image.fromarray(arr)


def test_anchor_color_corrects_cast_brightness_and_contrast_whole_image():
    reference = _gradient((170, 190, 220))
    product = _gradient((115, 135, 165))

    out = refine._anchor_color(
        product, reference, subject_only=False,
        tone={"anchor": True, "anchor_strength": 1.0},
    )

    ref_arr = np.asarray(reference, dtype=np.float32)
    out_arr = np.asarray(out, dtype=np.float32)
    assert np.abs(out_arr.mean(axis=(0, 1)) - ref_arr.mean(axis=(0, 1))).max() < 4
    for q in (5, 50, 95):
        diff = np.abs(np.percentile(out_arr, q, axis=(0, 1))
                      - np.percentile(ref_arr, q, axis=(0, 1)))
        assert diff.max() < 5, (q, diff)


def _cutout(color, size=(200, 200)):
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(img).rectangle((60, 50, 140, 150), fill=(*color, 255))
    return img


def test_anchor_color_uses_alpha_subject_and_keeps_transparent_background():
    reference = _cutout((170, 100, 80))
    product = _cutout((120, 100, 110))

    out = refine._anchor_color(
        product, reference, subject_only=True,
        tone={"anchor": True, "anchor_strength": 1.0},
    )

    assert out.mode == "RGBA"
    assert out.getpixel((10, 10))[3] == 0
    r, g, b, a = out.getpixel((100, 100))
    assert a == 255 and r > 150 and b < 105, (r, g, b, a)


def test_anchor_color_uses_product_alpha_on_opaque_reference():
    """原图是没有 alpha 的实拍图：用成品 alpha 主体掩膜对齐取原图主体颜色锚定。"""
    reference = Image.new("RGB", (200, 200), (230, 230, 230))
    ImageDraw.Draw(reference).rectangle((60, 50, 140, 150), fill=(170, 100, 80))
    product = _cutout((140, 100, 95))

    out = refine._anchor_color(
        product, reference, subject_only=True,
        tone={"anchor": True, "anchor_strength": 1.0},
    )

    assert out.mode == "RGBA"
    assert out.getpixel((10, 10))[3] == 0
    r, g, b, a = out.getpixel((100, 100))
    assert a == 255 and abs(r - 170) <= 3 and abs(g - 100) <= 3 and abs(b - 80) <= 3, (r, g, b, a)


def test_anchor_color_skips_opaque_product_without_alpha():
    """不透明成品不做颜色启发式分割，宁可跳过锚定也不误改主体颜色。"""
    reference = Image.new("RGB", (200, 200), (222, 222, 224))
    ImageDraw.Draw(reference).rectangle((30, 30, 190, 200), fill=(192, 183, 176))
    product = Image.new("RGB", (200, 200), (238, 238, 239))
    ImageDraw.Draw(product).rectangle((30, 30, 190, 200), fill=(190, 174, 163))

    out = refine._anchor_color(
        product, reference, subject_only=True,
        tone={"anchor": True, "anchor_strength": 1.0},
    )

    assert np.array_equal(np.asarray(out), np.asarray(product))


def test_anchor_color_protects_highlights_and_alpha():
    """alpha 主体锚定只做中位色偏校正：高光不被拉暖/拉亮，透明背景与 alpha 原样保留。"""
    reference = Image.new("RGB", (200, 200), (222, 222, 224))
    ImageDraw.Draw(reference).rectangle((40, 40, 160, 160), fill=(150, 100, 80))
    ImageDraw.Draw(reference).rectangle((80, 80, 120, 110), fill=(250, 250, 250))
    product = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    ImageDraw.Draw(product).rectangle((40, 40, 160, 160), fill=(120, 100, 110, 255))
    ImageDraw.Draw(product).rectangle((80, 80, 120, 110), fill=(245, 244, 242, 255))
    original_bg = product.getpixel((10, 10))
    original_highlight = product.getpixel((100, 90))

    out = refine._anchor_color(
        product, reference, subject_only=True,
        tone={"anchor": True, "anchor_strength": 1.0},
    )

    assert out.mode == "RGBA"
    assert out.getpixel((10, 10)) == original_bg
    r, g, b, a = out.getpixel((60, 60))
    assert a == 255 and abs(r - 150) <= 3 and abs(g - 100) <= 3 and abs(b - 80) <= 3
    hr, hg, hb, ha = out.getpixel((100, 90))
    assert ha == 255
    assert abs(hr - original_highlight[0]) <= 1
    assert abs(hg - original_highlight[1]) <= 1
    assert abs(hb - original_highlight[2]) <= 1


def test_anchor_color_keeps_blue_hue_in_alpha_subject():
    reference = Image.new("RGB", (200, 200), (230, 230, 230))
    ImageDraw.Draw(reference).rectangle((40, 40, 160, 160), fill=(40, 80, 180))
    product = _cutout((55, 85, 160))

    out = refine._anchor_color(
        product, reference, subject_only=True,
        tone={"anchor": True, "anchor_strength": 1.0},
    )

    r, g, b, a = out.getpixel((100, 100))
    assert a == 255 and b > g > r
    assert abs(r - 40) <= 3 and abs(g - 80) <= 3 and abs(b - 180) <= 3


def test_anchor_color_skips_subject_only_when_product_has_no_subject_mask():
    """成品整张均为单一背景色、找不到主体掩膜时原样返回，避免误改整图。"""
    reference = _cutout((170, 100, 80))
    product = Image.new("RGB", (200, 200), (239, 239, 239))

    out = refine._anchor_color(
        product, reference, subject_only=True,
        tone={"anchor": True, "anchor_strength": 1.0},
    )

    assert np.array_equal(np.asarray(out), np.asarray(product))


def test_anchor_color_can_be_disabled_by_tone_rule():
    reference = _gradient((170, 190, 220))
    product = _gradient((115, 135, 165))

    out = refine._anchor_color(
        product, reference, subject_only=False,
        tone={"anchor": False, "anchor_strength": 1.0},
    )

    assert np.array_equal(np.asarray(out), np.asarray(product))


def test_anchor_color_clamps_shift_and_handles_missing_reference(tmp_path):
    reference = Image.new("RGB", (80, 80), (250, 250, 250))
    product = Image.new("RGB", (80, 80), (40, 40, 40))

    out = refine._anchor_color(
        product, reference, subject_only=False,
        tone={"anchor": True, "anchor_strength": 1.0},
    )
    arr = np.asarray(out)
    assert int(arr.min()) >= 0 and int(arr.max()) <= 255
    # 单通道单像素最大偏移受限，不会一次拉到纯白
    assert 40 < float(arr.mean()) < 160

    missing = tmp_path / "missing.jpg"
    same = refine._anchor_color(product, missing, subject_only=False, tone={})
    assert np.array_equal(np.asarray(same), np.asarray(product))


def test_anchor_color_uses_real_photo_subject_mask_not_zoomed_product_mask():
    """原图带相似色木制道具且成品放大居中时，仍应锚定到原图真实服装颜色。"""
    reference = Image.new("RGB", (400, 400), (215, 215, 217))
    draw = ImageDraw.Draw(reference)
    draw.rectangle((0, 0, 60, 400), fill=(95, 72, 58))
    draw.rectangle((120, 80, 300, 320), fill=(86, 71, 64))
    product = Image.new("RGBA", (400, 400), (0, 0, 0, 0))
    ImageDraw.Draw(product).rectangle(
        (60, 40, 340, 360), fill=(111, 96, 88, 255))

    out = refine._anchor_color(
        product, reference, subject_only=True,
        tone={"anchor": True, "anchor_strength": 1.0},
    )

    r, g, b, a = out.getpixel((200, 200))
    assert a == 255
    assert abs(r - 86) <= 4 and abs(g - 71) <= 4 and abs(b - 64) <= 4, (r, g, b)
    assert out.getpixel((10, 10))[3] == 0
