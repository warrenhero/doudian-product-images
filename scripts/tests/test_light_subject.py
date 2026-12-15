import numpy as np
from PIL import Image, ImageDraw

from pipeline import refine, softkey


def _light_product(rgb=(232, 230, 224)) -> np.ndarray:
    """白底 + 米白主体 + 一圈淡灰投影：色差极小，靠暖色掩膜判定会整图落空。"""
    img = Image.new("RGB", (400, 400), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.ellipse((60, 60, 340, 340), fill=(238, 237, 235))  # 投影
    draw.rectangle((120, 100, 280, 320), fill=rgb)
    return np.asarray(img).astype(np.float32)


def test_softkey_light_subject_is_kept():
    """浅色主体不能用色差掩膜判定，否则 solid 为空 → 整图被判背景清成透明。"""
    _clean, alpha = softkey.soft_key(_light_product())

    center = alpha[200, 200]
    corner = alpha[5, 5]
    assert center > 0.5, f"浅色主体被清掉：alpha={center}"
    assert corner < 0.05, f"白底没有清掉：alpha={corner}"


def test_normalize_composition_keeps_opaque_subject_alpha():
    """不透明输入只借掩膜定位 bbox，不得按颜色距离把浅色主体 alpha 清零。"""
    img = Image.fromarray(_light_product().astype(np.uint8), "RGB").convert("RGBA")

    out = refine.normalize_composition(img, (400, 400), (0.75, 0.80))

    arr = np.asarray(out)
    center = arr[out.height // 2, out.width // 2]
    assert center[3] == 255, "不透明输入的主体 alpha 被清掉了"
    assert tuple(center[:3]) != (0, 0, 0)
