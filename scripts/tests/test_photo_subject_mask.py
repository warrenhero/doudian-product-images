"""不透明实拍图主体分割：边框主背景簇优先，避免相似色道具/人台干扰。"""

from PIL import Image, ImageDraw


def _room_scene(size=(400, 300)):
    """白墙 + 左侧相似棕色木制道具（触边）+ 中间棕色服装主体。"""
    img = Image.new("RGB", size, (215, 215, 217))
    draw = ImageDraw.Draw(img)
    width, height = size
    draw.rectangle((0, 0, int(width * 0.15), height), fill=(95, 72, 58))
    draw.rectangle((int(width * 0.25), int(height * 0.17),
                    int(width * 0.75), int(height * 0.87)),
                   fill=(86, 71, 64))
    return img


def test_photo_subject_mask_uses_dominant_border_background_over_similar_prop():
    from pipeline import imaging

    img = _room_scene()
    mask = imaging.photo_subject_mask(img)
    assert mask is not None
    height, width = mask.shape
    ys, xs = mask.nonzero()
    assert xs.min() > width * 0.2
    assert xs.max() < width * 0.8
    assert not mask[height // 2, 5]
    rgb = img.convert("RGB")
    values = rgb.load()
    assert values[int(width * 0.5), int(height * 0.5)] == (86, 71, 64)
    assert mask[int(height * 0.5), int(width * 0.5)]


def test_photo_subject_mask_returns_none_when_foreground_touches_border():
    from pipeline import imaging

    img = Image.new("RGB", (400, 300), (215, 215, 217))
    ImageDraw.Draw(img).rectangle((0, 40, 200, 260), fill=(86, 71, 64))
    assert imaging.photo_subject_mask(img) is None
