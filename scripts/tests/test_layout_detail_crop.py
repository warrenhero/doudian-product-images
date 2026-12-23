from PIL import Image, ImageDraw

from pipeline import layout

WATERMARK = {
    "text": "TEST",
    "font": "arialbd.ttf",
    "size": 40,
    "color": "#FFFFFF",
    "position_y": 0.5,
}

RULE = {
    "canvas": [400, 400],
    "dpi": 72,
}


def test_detail_crop_uses_image_center_without_subject_segmentation(tmp_path):
    """不再做主体分割：非方形源图按画面中心裁 1:1。"""
    src = Image.new("RGB", (6000, 4000), (220, 219, 213))
    ImageDraw.Draw(src).rectangle((5600, 1200, 5900, 2800), fill=(180, 60, 60))
    path = tmp_path / "detail.jpg"
    src.save(path)

    out = layout.render_detail(path, tmp_path / "out.jpg", "#DCDBD5",
                               WATERMARK, RULE)

    with Image.open(out) as img:
        arr = img.convert("RGB")
    reds = [(x, y) for y in range(0, 400, 20) for x in range(0, 400, 20)
            if arr.getpixel((x, y))[0] > 150 and arr.getpixel((x, y))[1] < 120]
    assert reds == [], "应只按画面中心裁切，不再按主体掩膜偏移取景"
