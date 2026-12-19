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


def test_anchor_color_keeps_background_when_subject_masks_are_reliable():
    background = (230, 230, 230)
    reference = Image.new("RGB", (200, 200), background)
    product = Image.new("RGB", (200, 200), background)
    ImageDraw.Draw(reference).rectangle((60, 50, 140, 150), fill=(170, 100, 80))
    ImageDraw.Draw(product).rectangle((60, 50, 140, 150), fill=(120, 100, 110))

    out = refine._anchor_color(
        product, reference, subject_only=True,
        tone={"anchor": True, "anchor_strength": 1.0},
    )

    assert out.getpixel((10, 10)) == background
    r, g, b = out.getpixel((100, 100))
    assert r > 150 and b < 105, (r, g, b)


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


def test_anchor_color_skips_when_reference_subject_mask_is_unreliable():
    """参考图四角不统一（例如衣身占住右侧两角）时跳过锚定，不把背景混入主体统计。"""
    reference = Image.new("RGB", (200, 200), (198, 198, 198))
    draw = ImageDraw.Draw(reference)
    draw.rectangle((100, 0, 199, 199), fill=(150, 170, 200))
    product = Image.new("RGB", (200, 200), (239, 239, 239))
    ImageDraw.Draw(product).rectangle((50, 40, 150, 160), fill=(175, 195, 225))

    out = refine._anchor_color(
        product, reference, subject_only=True,
        tone={"anchor": True, "anchor_strength": 1.0},
    )

    assert np.array_equal(np.asarray(out), np.asarray(product))


def test_anchor_color_skips_when_product_subject_mask_is_unreliable():
    """成品主体掩膜不可信时也不做整图拉色，保留 Seedream 原样输出。"""
    reference = Image.new("RGB", (200, 200), (225, 225, 225))
    ImageDraw.Draw(reference).rectangle((50, 40, 150, 160), fill=(150, 170, 200))
    product = Image.new("RGB", (200, 200), (239, 239, 239))  # 无主体，掩膜为空

    out = refine._anchor_color(
        product, reference, subject_only=True,
        tone={"anchor": True, "anchor_strength": 1.0},
    )

    assert np.array_equal(np.asarray(out), np.asarray(product))
