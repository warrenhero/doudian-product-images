"""细节图色差口径：直接比较成品主体与原图主体，不再用旧调色公式预测。"""

from PIL import Image, ImageDraw

from pipeline import verify


def test_delta_e_passes_when_product_matches_original():
    product = Image.new("RGB", (200, 200), (160, 185, 215))
    original = Image.new("RGB", (200, 200), (160, 185, 215))
    result = verify._delta_e_result(product, original, {"delta_e_max": 8}, {})
    assert result.passed is True
    assert result.value < 1.0
    assert "原图" in result.detail


def test_delta_e_fails_on_color_cast():
    product = Image.new("RGB", (200, 200), (120, 135, 160))
    original = Image.new("RGB", (200, 200), (160, 185, 215))
    result = verify._delta_e_result(product, original, {"delta_e_max": 8}, {})
    assert result.passed is False
    assert result.value > 8


def test_delta_e_ignores_tone_gains_and_uses_actual_colors():
    """即使传入旧 tone 参数，也不应改变直接比较画面的结果。"""
    product = Image.new("RGB", (200, 200), (160, 185, 215))
    original = Image.new("RGB", (200, 200), (160, 185, 215))
    result = verify._delta_e_result(
        product, original, {"delta_e_max": 8},
        {"brightness_gain": 0.5, "contrast_gain": 0.5, "gray_world": True},
    )
    assert result.passed is True
    assert result.value < 1.0


def test_highlight_overexposure_fails_when_source_is_not_clipped():
    product = Image.new("RGB", (200, 200), (255, 255, 255))
    original = Image.new("RGB", (200, 200), (150, 170, 200))
    result = verify._highlight_result(product, original)
    assert result.passed is False
    assert result.name == "highlight"


def test_highlight_white_background_from_white_source_passes():
    product = Image.new("RGB", (200, 200), (255, 255, 255))
    original = Image.new("RGB", (200, 200), (250, 250, 250))
    result = verify._highlight_result(product, original)
    assert result.passed is True


def _subject_scene(bg, subject, size=(200, 200), box=(40, 40, 180, 180)):
    img = Image.new("RGB", size, bg)
    ImageDraw.Draw(img).rectangle(box, fill=subject)
    return img


def _transparent_scene(subject, size=(200, 200), box=(40, 40, 180, 180)):
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(img).rectangle(box, fill=(*subject, 255))
    return img


def test_subject_color_passes_when_subject_matches_despite_background_shift():
    original = _subject_scene((222, 222, 224), (192, 183, 176))
    product = _transparent_scene((192, 183, 176))
    result = verify._subject_color_result(product, original, {})
    assert result.name == "color"
    assert result.passed is True
    assert result.value < 1.0


def test_subject_color_fails_on_warm_yellow_shift():
    original = _subject_scene((222, 222, 224), (192, 183, 176))
    product = _transparent_scene((196, 158, 105))
    result = verify._subject_color_result(product, original, {})
    assert result.passed is False
    assert result.value > 4.0
    assert "ΔE" in result.detail


def test_subject_color_uses_transparent_product_subject():
    original = _subject_scene((222, 222, 224), (192, 183, 176))
    product = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    ImageDraw.Draw(product).rectangle((40, 40, 180, 180), fill=(196, 158, 105, 255))
    result = verify._subject_color_result(product, original, {})
    assert result.passed is False and result.value > 4.0
    good = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    ImageDraw.Draw(good).rectangle((40, 40, 180, 180), fill=(192, 183, 176, 255))
    assert verify._subject_color_result(good, original, {}).passed is True


def test_subject_color_skips_opaque_product_without_alpha():
    original = _subject_scene((222, 222, 224), (192, 183, 176))
    product = _subject_scene((238, 238, 239), (196, 158, 105))
    result = verify._subject_color_result(product, original, {})
    assert result.name == "color"
    assert result.passed is None
    assert "跳过" in result.detail


def test_subject_color_whole_image_for_material_closeup():
    original = Image.new("RGB", (200, 200), (160, 185, 215))
    product = Image.new("RGB", (200, 200), (150, 140, 110))
    result = verify._subject_color_result(product, original, {}, whole_image=True)
    assert result.passed is False and result.value > 4.0


def test_verify_original_paths_block_color_shift(tmp_path):
    original = _subject_scene((222, 222, 224), (192, 183, 176))
    warm = _transparent_scene((196, 158, 105))
    orig = tmp_path / "orig.jpg"
    prod = tmp_path / "prod.png"
    original.save(orig)
    warm.save(prod)
    main = verify.verify_main_original(prod, orig, {}, "coat")
    assert main.passed is False and "color" in main.failed
    # 无背景材质特写：整图口径同样拦截色偏
    detail = verify.verify_detail_original(prod, orig, {}, whole_image=True)
    assert detail.passed is False and "color" in detail.failed


def _room_reference(size=(400, 400)):
    original = Image.new("RGB", size, (215, 215, 217))
    draw = ImageDraw.Draw(original)
    width, height = size
    draw.rectangle((0, 0, int(width * 0.15), height), fill=(95, 72, 58))
    draw.rectangle((int(width * 0.3), int(height * 0.2),
                    int(width * 0.75), int(height * 0.8)),
                   fill=(86, 71, 64))
    return original


def test_subject_color_uses_original_subject_mask_for_zoomed_product():
    original = _room_reference()
    product = Image.new("RGBA", (400, 400), (0, 0, 0, 0))
    ImageDraw.Draw(product).rectangle(
        (60, 40, 340, 360), fill=(86, 71, 64, 255))
    result = verify._subject_color_result(product, original, {})
    assert result.passed is True, result.detail
    assert result.value < 1.0


def test_subject_color_still_fails_when_zoomed_product_has_color_cast():
    original = _room_reference()
    product = Image.new("RGBA", (400, 400), (0, 0, 0, 0))
    ImageDraw.Draw(product).rectangle(
        (60, 40, 340, 360), fill=(130, 100, 70, 255))
    result = verify._subject_color_result(product, original, {})
    assert result.passed is False and result.value > 4.0
