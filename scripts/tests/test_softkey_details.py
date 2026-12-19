"""白底软键：深色中性部件（拉链/内衬/扣子）不得被当成阴影抠掉。"""

import numpy as np
from PIL import Image, ImageDraw

from pipeline import softkey


def _jacket_with_zipper() -> np.ndarray:
    """棕色衣身 + 浅灰投影 + 一条伸出领口轮廓的深色中性拉链。"""
    img = Image.new("RGB", (400, 400), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle((70, 70, 330, 350), fill=(214, 214, 214))  # 浅中性灰投影
    draw.rectangle((90, 90, 310, 330), fill=(120, 80, 55))    # 棕色衣身
    draw.rectangle((192, 50, 208, 120), fill=(34, 38, 44))    # 深色中性拉链
    return np.asarray(img).astype(np.float32)


def test_softkey_keeps_dark_neutral_parts_connected_to_background():
    _clean, alpha = softkey.soft_key(_jacket_with_zipper())

    assert alpha[70, 200] > 0.9, f"拉链伸出领口的部分被抠掉：alpha={alpha[70, 200]}"
    assert alpha[200, 200] > 0.9, "拉链在衣身上的部分被抠掉"


def test_softkey_still_removes_light_neutral_shadow():
    _clean, alpha = softkey.soft_key(_jacket_with_zipper())

    assert alpha[200, 75] < 0.05, f"浅灰投影没有清掉：alpha={alpha[200, 75]}"


def test_softkey_keeps_light_garment_with_dark_logo():
    """浅色衣身只带一块深色 logo 时仍要认成整件衣服，不能只剩 logo。"""
    img = Image.new("RGB", (400, 400), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle((80, 80, 320, 320), fill=(240, 238, 234))
    draw.rectangle((180, 180, 220, 220), fill=(30, 30, 30))
    _clean, alpha = softkey.soft_key(np.asarray(img).astype(np.float32))

    assert alpha[120, 120] > 0.5, f"浅色衣身被当成背景：alpha={alpha[120, 120]}"
    assert alpha[200, 200] > 0.9, f"深色 logo 被抠掉：alpha={alpha[200, 200]}"
    assert alpha[5, 5] < 0.05
