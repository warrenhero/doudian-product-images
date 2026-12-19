"""细节图 1:1 落规格：非方形源图按主体位置裁方形，不把贴边展示部位裁掉。"""

from PIL import Image, ImageDraw

from pipeline import refine


def test_fit_detail_crops_square_around_subject_instead_of_center(tmp_path):
    """3:2 源图的主体靠右时，裁 1:1 窗口跟随主体，主体完整保留。"""
    src = Image.new("RGB", (1600, 1067), (220, 219, 213))
    ImageDraw.Draw(src).rectangle((1300, 300, 1550, 800), fill=(180, 60, 60))

    out = refine._fit_detail(src)

    assert out.size == (1200, 1200)
    xs = []
    for y in range(0, 1200, 10):
        for x in range(0, 1200, 2):
            r, g, b = out.getpixel((x, y))
            if r > 140 and g < 120 and b < 120:
                xs.append(x)
    assert xs and max(xs) - min(xs) >= 180
