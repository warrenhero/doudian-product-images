from PIL import Image, ImageDraw
import numpy as np

from pipeline import imaging


def _scene(bg, shape=(38, 40, 53), size=(400, 300), box=(100, 60, 300, 240)):
    img = Image.new("RGB", size, bg)
    ImageDraw.Draw(img).rectangle(box, fill=shape)
    return img


def test_key_plain_background_removes_black_background():
    keyed = imaging.key_plain_background(_scene((0, 0, 0), shape=(38, 40, 53)))
    assert keyed is not None and keyed.mode == "RGBA"
    arr = np.asarray(keyed)
    assert arr[0, 0, 3] == 0 and arr[10, 10, 3] == 0
    assert arr[150, 200, 3] == 255
    assert tuple(arr[150, 200, :3]) == (38, 40, 53)


def test_key_plain_background_removes_white_background():
    keyed = imaging.key_plain_background(_scene((254, 254, 254), shape=(30, 40, 220)))
    assert keyed is not None
    arr = np.asarray(keyed)
    assert arr[0, 0, 3] == 0 and arr[150, 200, 3] == 255
    assert tuple(arr[150, 200, :3]) == (30, 40, 220)


def test_key_plain_background_tolerates_sparse_noise():
    img = _scene((0, 0, 0))
    draw = ImageDraw.Draw(img)
    for index in range(20):
        draw.point((10 + index * 15, 10 + (index % 3) * 8), fill=(120, 120, 120))
    keyed = imaging.key_plain_background(img)
    assert keyed is not None
    arr = np.asarray(keyed)
    assert arr[10, 10, 3] == 0 and arr[150, 200, 3] == 255


def test_key_plain_background_rejects_varied_background():
    arr = np.zeros((300, 400, 3), dtype=np.uint8)
    arr[:, :, 0] = np.linspace(0, 255, 400, dtype=np.uint8)[None, :]
    arr[:, :, 1] = np.linspace(0, 255, 300, dtype=np.uint8)[:, None]
    arr[60:240, 100:300] = (30, 40, 220)
    keyed = imaging.key_plain_background(Image.fromarray(arr, "RGB"))
    assert keyed is None


def test_key_plain_background_skips_image_with_real_alpha():
    rgba = Image.new("RGBA", (400, 300), (0, 0, 0, 0))
    ImageDraw.Draw(rgba).rectangle((100, 60, 300, 240), fill=(30, 40, 220, 255))
    assert imaging.key_plain_background(rgba) is None
    assert imaging.has_real_alpha(rgba) is True
    assert imaging.has_real_alpha(_scene((0, 0, 0))) is False


def test_key_plain_background_rejects_same_color_subject_as_background():
    keyed = imaging.key_plain_background(_scene((0, 0, 0), shape=(0, 0, 0)))
    assert keyed is None


def test_foreground_bbox_detects_subject_on_plain_background():
    img = _scene((239, 239, 239), shape=(30, 60, 200))
    assert imaging.foreground_bbox(img) == (100, 60, 301, 241)


def test_foreground_bbox_uses_given_background_color_when_border_not_plain():
    # 主体贴左/右/下边时边缘不是纯背景，按传入背景色估计前景
    img = Image.new("RGB", (400, 300), (239, 239, 239))
    ImageDraw.Draw(img).rectangle((0, 60, 399, 299), fill=(30, 60, 200))
    assert imaging.foreground_bbox(img, bg_color=(239, 239, 239)) == (0, 60, 400, 300)


def test_foreground_bbox_returns_none_when_foreground_fills_image():
    img = Image.new("RGB", (400, 300), (255, 255, 255))
    ImageDraw.Draw(img).rectangle((1, 1, 398, 298), fill=(30, 60, 200))
    assert imaging.foreground_bbox(img, bg_color=(255, 255, 255)) is None


def test_foreground_bbox_uses_real_alpha_subject():
    rgba = Image.new("RGBA", (400, 300), (0, 0, 0, 0))
    ImageDraw.Draw(rgba).rectangle((100, 60, 300, 240), fill=(30, 40, 220, 255))
    assert imaging.foreground_bbox(rgba) == imaging.subject_bbox(rgba)


def test_sharpen_alpha_edges_reduces_soft_halo_and_keeps_antialias():
    rgba = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    ImageDraw.Draw(rgba).ellipse((40, 40, 160, 160), fill=(30, 60, 200, 255))
    from PIL import ImageFilter
    a = rgba.getchannel("A").filter(ImageFilter.GaussianBlur(3))
    rgba.putalpha(a)
    before = np.asarray(rgba)[:, :, 3]
    out = imaging.sharpen_alpha_edges(rgba)
    after = np.asarray(out)[:, :, 3]
    mid_before = int(((before > 8) & (before < 247)).sum())
    mid_after = int(((after > 8) & (after < 247)).sum())
    assert mid_after < mid_before * 0.6
    assert mid_after > 20  # 仍保留 1~2px 抗锯齿过渡，不是硬锯齿
    assert imaging.sharpen_alpha_edges(_scene((255, 255, 255))).mode == "RGB"


def test_foreground_bbox_ignores_soft_table_shadow_within_tolerance():
    img = _scene((239, 239, 239), bg=None) if False else Image.new("RGB", (400, 300), (239, 239, 239))
    d = ImageDraw.Draw(img)
    d.rectangle((0, 60, 399, 259), fill=(30, 60, 200))  # 衣物
    d.rectangle((0, 260, 399, 290), fill=(205, 205, 205))  # 浅阴影，差 34
    bbox = imaging.foreground_bbox(img, bg_color=(239, 239, 239))
    assert bbox is not None
    assert bbox[3] <= 261
