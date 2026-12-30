from PIL import Image, ImageDraw

from pipeline import verify


def _scene(path, bg, shape=(30, 40, 220), size=(800, 600), box=(200, 150, 500, 450)):
    img = Image.new("RGB", size, bg)
    ImageDraw.Draw(img).rectangle(box, fill=shape)
    img.save(path)
    return path


def test_verify_static_non_square_wash_original_allowed(tmp_path):
    p = tmp_path / "wash.jpg"
    Image.new("RGB", (800, 600), (240, 240, 240)).save(p)
    assert verify.verify_static(p).passed is False      # 默认仍是方形检查
    assert verify.verify_static(p, square=False).passed is True


def test_verify_main_original_checks_exposure_without_background_gate(tmp_path):
    orig = _scene(tmp_path / "orig.jpg", (255, 255, 255))
    transparent = tmp_path / "good.png"
    rgba = Image.new("RGBA", (800, 600), (0, 0, 0, 0))
    ImageDraw.Draw(rgba).rectangle((200, 150, 500, 450), fill=(30, 40, 220, 255))
    rgba.save(transparent)
    opaque = _scene(tmp_path / "opaque.jpg", (255, 255, 255))
    bad = _scene(tmp_path / "bad.jpg", (10, 10, 10), shape=(10, 10, 10))
    rules = {}
    v = verify.verify_main_original(transparent, orig, rules, "shirt")
    names = {m.name for m in v.results}
    assert "background" not in names and "iou" not in names and "parts" not in names
    assert {"exposure", "highlight"} <= names
    assert v.passed is True
    # 模型返回不透明图也照常通过，不因缺少透明通道拦截
    assert verify.verify_main_original(opaque, orig, rules, "shirt").passed is True
    assert verify.verify_main_original(bad, orig, rules, "shirt").passed is False


def _transparent(path, color=(30, 40, 220, 255), size=(800, 600),
                 box=(200, 150, 500, 450)):
    rgba = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(rgba).rectangle(box, fill=color)
    rgba.save(path)
    return path


def test_verify_main_original_ignores_transparent_area_in_highlight(tmp_path):
    orig = _scene(tmp_path / "orig.jpg", (200, 200, 200))
    product = _transparent(tmp_path / "good.png")
    v = verify.verify_main_original(product, orig, {}, "shirt")
    assert v.passed is True


def test_verify_main_original_rejects_fully_transparent_product(tmp_path):
    orig = _scene(tmp_path / "orig.jpg", (200, 200, 200))
    empty = tmp_path / "empty.png"
    Image.new("RGBA", (800, 600), (0, 0, 0, 0)).save(empty)
    v = verify.verify_main_original(empty, orig, {}, "shirt")
    assert v.passed is False
    assert v.failed == ["exposure"]
    assert any("全透明" in r.detail for r in v.results)


def test_verify_main_original_checks_exposure_on_visible_pixels_only(tmp_path):
    orig = _scene(tmp_path / "orig.jpg", (220, 220, 220))
    dark = _transparent(tmp_path / "dark.png", color=(20, 20, 20, 255))
    v = verify.verify_main_original(dark, orig, {}, "shirt")
    assert v.passed is False
    assert "exposure" in v.failed


def test_verify_main_original_accepts_transparent_dark_subject(tmp_path):
    # 白底深藏蓝衣物：透明成品只看主体亮度，不能拿原图整图（含白底）均值把深色衣物判成废片
    orig = _scene(tmp_path / "orig.jpg", (232, 232, 235), shape=(38, 40, 53))
    dark = _transparent(tmp_path / "dark.png", color=(38, 40, 53, 255))
    v = verify.verify_main_original(dark, orig, {}, "shirt")
    assert v.passed is True, [r.detail for r in v.results]


def test_verify_main_original_rejects_transparent_black_when_source_is_dark(tmp_path):
    orig = _scene(tmp_path / "orig.jpg", (232, 232, 235), shape=(38, 40, 53))
    black = _transparent(tmp_path / "black.png", color=(5, 5, 5, 255))
    v = verify.verify_main_original(black, orig, {}, "shirt")
    assert v.passed is False and "exposure" in v.failed


def test_verify_main_original_rejects_black_opaque_background(tmp_path):
    orig = _scene(tmp_path / "orig.jpg", (232, 232, 235), shape=(38, 40, 53))
    black_bg = _scene(tmp_path / "black_bg.jpg", (0, 0, 0), shape=(38, 40, 53))
    v = verify.verify_main_original(black_bg, orig, {}, "shirt")
    assert v.passed is False and "exposure" in v.failed


def test_verify_detail_original_has_no_size_gate(tmp_path):
    orig = _scene(tmp_path / "orig.jpg", (239, 239, 239))
    prod = _scene(tmp_path / "prod.jpg", (239, 239, 239), size=(600, 800))
    v = verify.verify_detail_original(prod, orig, {})
    names = {m.name for m in v.results}
    assert {"exposure", "highlight", "corner", "ab", "delta_e", "texture"} <= names
    assert "parts" not in names and "iou" not in names
    assert "size" not in names


def test_verify_format_checks_size_suffix_and_alpha(tmp_path):
    png = tmp_path / "主图.png"
    Image.new("RGBA", (1200, 1200), (0, 0, 0, 0)).save(png)
    assert verify.verify_format(png, (1200, 1200), (".png",), alpha=True).passed is True
    jpg = tmp_path / "x.jpg"
    Image.new("RGB", (1199, 1200), "white").save(jpg)
    assert verify.verify_format(jpg, (1200, 1200), (".jpg",)).passed is False
    rgb_png = tmp_path / "rgb.png"
    Image.new("RGB", (1200, 1200), "white").save(rgb_png)
    assert verify.verify_format(rgb_png, (1200, 1200), (".png",), alpha=True).passed is False


def test_near_identical_detects_near_copy_and_rejects_changed_scene(tmp_path):
    orig = _scene(tmp_path / "orig.jpg", (255, 255, 255))
    copy = tmp_path / "copy.png"
    Image.open(orig).resize((900, 675), Image.Resampling.LANCZOS).save(copy)
    assert verify.near_identical(copy, orig) is True
    changed = _scene(tmp_path / "changed.png", (255, 255, 255),
                     box=(320, 150, 620, 450))
    assert verify.near_identical(changed, orig) is False


def test_near_identical_rejects_local_edge_change_despite_low_global_mean(tmp_path):
    orig = _scene(tmp_path / "orig.jpg", (239, 239, 239), shape=(230, 230, 228))
    img = Image.open(orig).copy()
    # 仅在边缘局部改动一小块：全图平均差仍小于 4，但局部像素差异明显
    ImageDraw.Draw(img).rectangle((200, 150, 270, 190), fill=(150, 150, 148))
    changed = tmp_path / "changed.jpg"
    img.save(changed)
    assert verify.near_identical(changed, orig) is False
