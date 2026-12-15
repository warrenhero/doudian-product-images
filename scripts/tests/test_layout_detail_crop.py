from PIL import Image, ImageDraw

from pipeline import layout

RULE = {
    "canvas": [400, 400],
    "dpi": 72,
    "logo_text": "ANGE SUNNY",
    "logo_width": 120,
    "logo_color": "#FFFFFF",
    "logo_y_default": 200,
}


def test_detail_crop_follows_subject_instead_of_image_center(tmp_path):
    """6000×4000 裁 1:1 时按主体 bbox 取窗口：贴近右侧的展示部位不能被居中裁掉。"""
    src = Image.new("RGB", (6000, 4000), (220, 219, 213))
    ImageDraw.Draw(src).rectangle((5600, 1200, 5900, 2800), fill=(180, 60, 60))
    path = tmp_path / "detail.jpg"
    src.save(path)

    out = layout.render_detail(path, tmp_path / "out.jpg", "#DCDBD5",
                               RULE["logo_text"], RULE)

    with Image.open(out) as img:
        arr = img.convert("RGB")
    reds = [(x, y) for y in range(0, 400, 20) for x in range(0, 400, 20)
            if arr.getpixel((x, y))[0] > 150 and arr.getpixel((x, y))[1] < 120]
    assert reds, "主体被居中裁掉了"
