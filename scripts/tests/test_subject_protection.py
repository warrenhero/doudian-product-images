"""抠图/去底前的主体保护掩膜：识别后主体像素不再被去底、阴影清理或调色改动。"""

import numpy as np
from PIL import Image, ImageDraw

from pipeline import layout, softkey


def _product_with_edge_highlight_and_shadow():
    """白底商品：主体边缘带浅色高光过渡带，内部带深色褶皱阴影。"""
    img = Image.new("RGB", (400, 400), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    # 主体边缘 4px 过渡带：接近白底但仍带主体色（alpha 约 0.58）
    draw.rectangle((96, 96, 304, 304), fill=(230, 180, 160))
    draw.rectangle((100, 100, 300, 300), fill=(200, 120, 90))
    # 主体内部高光与阴影
    draw.rectangle((180, 120, 230, 160), fill=(252, 252, 252))
    draw.rectangle((120, 180, 160, 280), fill=(70, 50, 45))
    return np.asarray(img).astype(np.float32)


def test_subject_protect_mask_is_binary_and_covers_highlights_and_shadows():
    rgb = _product_with_edge_highlight_and_shadow()
    mask = softkey.subject_protect_mask(rgb)

    assert set(np.unique(mask).tolist()) <= {False, True}, "保护掩膜必须是二值、不含半透明"
    assert mask[120, 200], "主体内部高光应受保护"
    assert mask[230, 140], "主体内部阴影应受保护"
    assert mask[100, 100], "主体边界过渡带应受保护"
    assert not mask[10, 10], "白色背景不应受保护"


def test_softkey_leaves_protected_subject_rgb_and_opacity_untouched():
    rgb = _product_with_edge_highlight_and_shadow()
    mask = softkey.subject_protect_mask(rgb)

    clean, alpha = softkey.soft_key(rgb)

    assert np.array_equal(clean[mask], rgb[mask]), "保护掩膜内的主体被改色"
    assert np.all(alpha[mask] == 1.0), "保护掩膜内的主体不能有透明度"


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
