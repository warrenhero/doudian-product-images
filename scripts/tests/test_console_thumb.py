from PIL import Image, ImageDraw

from pipeline.console_server import _flatten_to_rgb


def test_transparent_canvas_flattens_to_white():
    """透明 PNG 的 RGB 底可能是黑色，控制台缩略图必须先合白底再转 RGB。"""
    img = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
    ImageDraw.Draw(img).ellipse((20, 20, 80, 80), fill=(80, 140, 220, 255))

    rgb = _flatten_to_rgb(img)

    assert rgb.mode == "RGB"
    assert rgb.getpixel((0, 0)) == (255, 255, 255)
    assert rgb.getpixel((50, 50)) == (80, 140, 220)


def test_opaque_image_is_converted_directly():
    img = Image.new("RGB", (10, 10), (12, 34, 56))
    assert _flatten_to_rgb(img).getpixel((0, 0)) == (12, 34, 56)

