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
