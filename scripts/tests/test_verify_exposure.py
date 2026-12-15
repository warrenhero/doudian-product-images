from PIL import Image

from pipeline import verify


def _image(color, size=(800, 600)):
    return Image.new("RGB", size, color)


def _half_black(size=(800, 600), top=(200, 200, 200)):
    """上半亮、下半纯黑：模拟 Seedream 输出局部全黑。"""
    img = Image.new("RGB", size, top)
    img.paste(Image.new("RGB", (size[0], size[1] // 2), (0, 0, 0)),
              (0, size[1] // 2))
    return img


def test_near_black_output_from_bright_source_fails():
    result = verify._exposure_result(_image((20, 20, 20)), _image((170, 180, 200)))
    assert result.passed is False
    assert result.name == "exposure"


def test_normal_output_passes():
    result = verify._exposure_result(_image((180, 190, 210)), _image((170, 180, 200)))
    assert result.passed is True


def test_dark_source_with_dark_output_passes():
    """深色面料/暗部特写本身就该偏暗，不能因为绝对亮度被误判。"""
    result = verify._exposure_result(_image((55, 55, 60)), _image((60, 62, 70)))
    assert result.passed is True


def test_large_black_region_from_bright_source_fails():
    result = verify._exposure_result(_half_black(), _image((170, 180, 200)))
    assert result.passed is False


def test_black_region_in_origin_does_not_fail():
    result = verify._exposure_result(_half_black(), _half_black())
    assert result.passed is True


def test_exposure_failure_blocks_verdict():
    verdict = verify._verdict([verify.MetricResult("exposure", 20.0, False, "")])
    assert verdict.passed is False
    assert verdict.failed == ["exposure"]
