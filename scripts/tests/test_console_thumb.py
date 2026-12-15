from PIL import Image, ImageDraw

from pipeline import staging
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


def test_crop_main_3x4_keeps_transparency_with_white_rgb(tmp_path):
    """主图 3:4 仍保留透明背景（PNG），新增画布区必须带白色 RGB，丢 alpha 的查看器才不显黑。"""
    src = Image.new("RGBA", (2000, 2000), (0, 0, 0, 0))
    ImageDraw.Draw(src).rectangle((100, 100, 1900, 1900), fill=(80, 140, 220, 255))
    path = tmp_path / "main.png"
    src.save(path)

    out = staging.crop_main_3x4(path, tmp_path / "out.png")

    with Image.open(out) as img:
        rgba = img.convert("RGBA")
    # 主体宽 1800 > crop_w 1500，走缩放到新画布分支；左上角是新增的透明画布
    assert rgba.getpixel((0, 0)) == (255, 255, 255, 0)
    assert rgba.getpixel((rgba.width // 2, 1000)) == (80, 140, 220, 255)
