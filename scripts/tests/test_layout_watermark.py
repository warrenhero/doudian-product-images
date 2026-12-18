"""水印渲染：空文案不画、按配置位置/颜色、长文案缩宽、白底主图不画字。"""

from types import SimpleNamespace

from PIL import Image

from pipeline import layout

RULE = {
    "canvas": [400, 400],
    "dpi": 72,
    "backgrounds": {
        "light": "#DCDBD5",
        "dark": "#FDFDFB",
        "regular": "#EFEFEF",
        "white": "#FFFFFF",
    },
}


def _font():
    fonts = layout.common_fonts()
    assert fonts, "当前系统应有可用字体"
    return fonts[0]["value"]


def _red_pixels(path):
    with Image.open(path) as img:
        rgb = img.convert("RGB")
        return [(x, y) for y in range(rgb.height) for x in range(rgb.width)
                if rgb.getpixel((x, y))[0] > 180 and rgb.getpixel((x, y))[1] < 100]


def test_empty_or_blank_text_draws_nothing(tmp_path):
    src = Image.new("RGB", (400, 400), (128, 128, 128))
    path = tmp_path / "src.jpg"
    src.save(path)
    for text in ("", "   "):
        wm = {"text": text, "font": _font(), "size": 80,
              "color": "#FF0000", "position_y": 0.5}
        out = layout.render_detail(path, tmp_path / "out.jpg", "#808080", wm, RULE)
        assert _red_pixels(out) == []


def test_text_rendered_at_configured_position_and_color(tmp_path):
    src = Image.new("RGB", (400, 400), (128, 128, 128))
    path = tmp_path / "src.jpg"
    src.save(path)
    wm = {"text": "BRAND", "font": _font(), "size": 40,
          "color": "#FF0000", "position_y": 0.25}
    out = layout.render_detail(path, tmp_path / "out.jpg", "#808080", wm, RULE)
    pts = _red_pixels(out)
    assert pts and sum(y for _, y in pts) / len(pts) < 200


def test_long_text_shrinks_inside_margins(tmp_path):
    src = Image.new("RGB", (400, 400), (128, 128, 128))
    path = tmp_path / "src.jpg"
    src.save(path)
    wm = {"text": "VERY LONG WATERMARK TEXT " * 3, "font": _font(), "size": 300,
          "color": "#FF0000", "position_y": 0.5}
    out = layout.render_detail(path, tmp_path / "out.jpg", "#808080", wm, RULE)
    pts = _red_pixels(out)
    assert pts and all(40 <= x < 360 for x, _ in pts)


def test_white_main_has_no_watermark(tmp_path):
    detail = Image.new("RGB", (400, 400), (220, 220, 220))
    detail_path = tmp_path / "d.jpg"
    detail.save(detail_path)
    main = Image.new("RGBA", (400, 400), (200, 200, 200, 255))
    main_path = tmp_path / "m.png"
    main.save(main_path)
    refined = SimpleNamespace(assets=[], detail_jpgs=[detail_path], main_png=main_path)
    wm = {"text": "BRAND", "font": _font(), "size": 60,
          "color": "#FF0000", "position_y": 0.5}
    outs = layout.render_all(refined, tmp_path / "out", "top", "", RULE, wm)
    assert any(_red_pixels(p) for p in outs[:-1])
    assert _red_pixels(outs[-1]) == []
