import tracemalloc

import numpy as np
from PIL import Image, ImageDraw

from pipeline import segment


def test_large_image_segmentation_uses_bounded_memory():
    """6000×4000 原图不能整图转 float64（单数组约 549 MiB），否则容易 MemoryError。"""
    img = Image.new("RGB", (6000, 4000), (220, 219, 213))
    ImageDraw.Draw(img).rectangle((5600, 1200, 5900, 2800), fill=(180, 60, 60))

    tracemalloc.start()
    try:
        mask = segment.segment_subject(img)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 300 * 1024 * 1024, f"峰值内存过高: {peak / 1024 / 1024:.1f} MiB"
    rows = np.flatnonzero(mask.any(axis=1))
    cols = np.flatnonzero(mask.any(axis=0))
    assert rows.size and cols.size
    assert cols[-1] >= 5900 and cols[0] >= 5500


def test_light_subject_falls_back_to_luma_mask():
    """白底上的米白主体颜色距离过不了阈值，要用明度差兜底抓到整块主体。"""
    img = Image.new("RGB", (400, 400), (255, 255, 255))
    ImageDraw.Draw(img).rectangle((120, 100, 280, 320), fill=(232, 230, 224))

    mask = segment.segment_subject(img)

    assert mask.any()
    rows = np.flatnonzero(mask.any(axis=1))
    cols = np.flatnonzero(mask.any(axis=0))
    # 主体四边都没有贴到画面边界
    assert rows[0] > 0 and cols[0] > 0
    assert rows[-1] < mask.shape[0] - 1 and cols[-1] < mask.shape[1] - 1


def test_full_bleed_texture_is_not_treated_as_subject():
    """面料微距那种满幅纹理贴到四边，兜底不能把它当成一块主体。"""
    rng = np.random.default_rng(0)
    arr = rng.integers(200, 256, size=(300, 300, 3), dtype=np.uint8)
    img = Image.fromarray(arr, "RGB")

    mask = segment.segment_subject(img)

    assert not mask.any()
