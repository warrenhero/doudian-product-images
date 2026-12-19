"""细节图色差口径：直接比较成品主体与原图主体，不再用旧调色公式预测。"""

from PIL import Image, ImageDraw

from pipeline import verify


def _pair(product_color, original_color=(160, 185, 215)):
    original = Image.new("RGB", (200, 200), (230, 230, 230))
    product = Image.new("RGB", (200, 200), (230, 230, 230))
    ImageDraw.Draw(original).rectangle((50, 40, 150, 160), fill=original_color)
    ImageDraw.Draw(product).rectangle((50, 40, 150, 160), fill=product_color)
    return product, original


def test_delta_e_passes_when_product_subject_matches_original():
    product, original = _pair((160, 185, 215))
    result = verify._delta_e_result(product, original, {"delta_e_max": 8}, {})
    assert result.passed is True
    assert result.value < 1.0
    assert "原图主体" in result.detail


def test_delta_e_fails_on_subject_color_cast():
    product, original = _pair((120, 135, 160))
    result = verify._delta_e_result(product, original, {"delta_e_max": 8}, {})
    assert result.passed is False
    assert result.value > 8
    assert "原图主体" in result.detail


def test_delta_e_ignores_tone_gains_and_uses_actual_colors():
    """即使传入旧 tone 参数，也不应改变直接比较原图主体的结果。"""
    product, original = _pair((160, 185, 215))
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
