"""3:4 派生图：从 1:1 成品裁剪，按主体位置取窗口并保持主体完整。"""

from PIL import Image, ImageDraw

from pipeline import staging


def _detail(box, size=(1200, 1200), bg=(220, 219, 213), fg=(180, 60, 60)):
    img = Image.new("RGB", size, bg)
    ImageDraw.Draw(img).rectangle(box, fill=fg)
    return img


def _red_bbox(path):
    with Image.open(path) as img:
        assert img.size == (900, 1200)
        rgb = img.convert("RGB")
    points = [
        (x, y)
        for y in range(0, rgb.height, 5)
        for x in range(0, rgb.width, 5)
        if (lambda p: p[0] > 140 and p[1] < 120 and p[2] < 120)(rgb.getpixel((x, y)))
    ]
    return points


def test_crop_detail_3x4_keeps_off_center_right_subject_whole(tmp_path):
    """主体靠近右侧时窗口跟随主体，而不是固定居中把主体裁掉一半。"""
    path = tmp_path / "src.jpg"
    _detail((980, 200, 1140, 1000)).save(path)

    out = staging.crop_detail_3x4(path, tmp_path / "out.jpg")

    points = _red_bbox(out)
    xs = [x for x, _ in points]
    assert xs and max(xs) - min(xs) >= 150


def test_crop_detail_3x4_keeps_off_center_left_subject_whole(tmp_path):
    path = tmp_path / "src.jpg"
    _detail((60, 200, 220, 1000)).save(path)

    out = staging.crop_detail_3x4(path, tmp_path / "out.jpg")

    points = _red_bbox(out)
    xs = [x for x, _ in points]
    assert xs and max(xs) - min(xs) >= 150


def test_crop_detail_3x4_shrinks_wide_subject_instead_of_cutting_it(tmp_path):
    """主体比裁切窗口宽且四周留有空隙时，整图等比缩小，左右不切主体。"""
    path = tmp_path / "src.jpg"
    _detail((100, 300, 1100, 900)).save(path)

    out = staging.crop_detail_3x4(path, tmp_path / "out.jpg")

    points = _red_bbox(out)
    xs = [x for x, _ in points]
    ys = [y for _, y in points]
    assert xs and min(xs) <= 5 and max(xs) >= 895
    assert ys and min(ys) > 30  # 上下用背景色补齐，不是整图拉伸
    with Image.open(out) as img:
        r, g, b = img.convert("RGB").getpixel((0, 0))
    assert all(abs(actual - expected) <= 3
               for actual, expected in zip((r, g, b), (220, 219, 213)))


def test_crop_detail_3x4_keeps_full_frame_closeup_as_crop(tmp_path):
    """主体铺满画面（贴边特写）时保持全高居中裁切，不缩成小图加边框。"""
    path = tmp_path / "src.jpg"
    _detail((0, 100, 1199, 1100)).save(path)

    out = staging.crop_detail_3x4(path, tmp_path / "out.jpg")

    points = _red_bbox(out)
    ys = [y for _, y in points]
    assert ys and max(ys) - min(ys) >= 950


def test_crop_main_3x4_outputs_900x1200_from_1200_source(tmp_path):
    src = Image.new("RGBA", (1200, 1200), (0, 0, 0, 0))
    ImageDraw.Draw(src).rectangle((300, 150, 900, 1050), fill=(80, 140, 220, 255))
    path = tmp_path / "main.png"
    src.save(path)

    out = staging.crop_main_3x4(path, tmp_path / "out.png")

    with Image.open(out) as img:
        assert img.size == (900, 1200)
        assert img.convert("RGBA").getpixel((450, 600)) == (80, 140, 220, 255)
