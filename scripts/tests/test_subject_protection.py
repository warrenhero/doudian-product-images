"""透明 PNG 排版取主体：只沿用真实 alpha，不再按颜色距离二次抠图。"""

import numpy as np
from PIL import Image, ImageDraw

from pipeline import layout


def test_subject_rgba_keeps_existing_cutout_alpha_for_protected_subject(tmp_path):
    """已抠图 PNG 再排版时不得按颜色距离重算掩膜把浅色高光从 alpha 里清掉。"""
    rgba = Image.new("RGBA", (200, 200), (255, 255, 255, 0))
    draw = ImageDraw.Draw(rgba)
    draw.rectangle((40, 40, 160, 160), fill=(150, 50, 40, 255))
    # 贴着主体上边缘的浅色高光：与白底颜色距离不足，旧逻辑会把它 alpha 清 0
    draw.rectangle((110, 40, 130, 60), fill=(252, 250, 248, 255))
    path = tmp_path / "main.png"
    rgba.save(path)

    out = layout._subject_rgba(path)

    expected = int((np.asarray(rgba)[:, :, 3] > 0).sum())
    assert int((np.asarray(out)[:, :, 3] > 0).sum()) == expected
    assert any(
        tuple(pixel[:3]) == (252, 250, 248) and pixel[3] == 255
        for pixel in np.asarray(out).reshape(-1, 4)
    ), "受保护的高光像素被再次抠掉了"


def test_subject_rgba_opaque_image_stays_whole_without_segmentation(tmp_path):
    img = Image.new("RGB", (120, 80), (240, 240, 240))
    ImageDraw.Draw(img).rectangle((40, 20, 80, 60), fill=(170, 60, 40))
    path = tmp_path / "opaque.png"
    img.save(path)
    out = layout._subject_rgba(path)
    assert out.size == (120, 80)
    assert all(pixel[3] == 255 for pixel in np.asarray(out).reshape(-1, 4))
