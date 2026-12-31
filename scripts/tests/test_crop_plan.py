from pathlib import Path

import pytest
from PIL import Image

from pipeline import crop_plan as cp

RAW = '{"crop_1x1":[0.2,0.2,0.5,0.2],"crop_3x4":[0.2,0.2,0.5,0.5]}'


def test_parse_plan_returns_exact_ratio_boxes_expanding_only():
    boxes = cp.parse_plan(RAW)
    sq, tall = boxes["crop_1x1"], boxes["crop_3x4"]
    assert (sq.x, sq.y, sq.w, sq.h) == pytest.approx((0.2, 1 / 12, 0.5, 0.5))
    assert tall.w == pytest.approx(tall.h * 0.75)
    assert tall.x == pytest.approx(0.2)
    assert tall.y == pytest.approx(0.0)
    assert tall.h == pytest.approx(0.5 / 0.75)


def test_parse_plan_unifies_1x1_and_3x4_at_same_focus_center():
    raw = ('{"crop_1x1":[0.05,0.55,0.36,0.36],'
           '"crop_3x4":[0.50,0.10,0.30,0.40]}')
    boxes = cp.parse_plan(raw, aspect=4 / 3)
    sq, tall = boxes["crop_1x1"], boxes["crop_3x4"]
    sq_center = (sq.x + sq.w / 2, sq.y + sq.h / 2)
    tall_center = (tall.x + tall.w / 2, tall.y + tall.h / 2)
    assert sq_center == pytest.approx((0.23, 0.73))
    assert tall_center == pytest.approx(sq_center)
    for box, ratio in ((sq, 1.0), (tall, 0.75)):
        assert (box.w / box.h) * (4 / 3) == pytest.approx(ratio)
        assert box.x >= 0 and box.y >= 0
        assert box.x + box.w <= 1 + 1e-9 and box.y + box.h <= 1 + 1e-9


def test_parse_plan_can_keep_main_crop_centers_independent():
    boxes = cp.parse_plan(RAW, align_3x4=False)
    sq, tall = boxes["crop_1x1"], boxes["crop_3x4"]
    assert (sq.x, sq.y) == pytest.approx((0.2, 0.05))
    assert tall.y == pytest.approx(0.45 - (0.5 / 0.75) / 2)


def test_parse_plan_scales_overflow_then_clamps_center():
    boxes = cp.parse_plan(
        '{"crop_1x1":[0.05,0.1,0.9,0.6],"crop_3x4":[0.05,0.1,0.9,0.6]}')
    tall = boxes["crop_3x4"]
    assert tall.h == pytest.approx(1.0)
    assert tall.w == pytest.approx(0.75)
    assert tall.y == pytest.approx(0.0)
    assert tall.x == pytest.approx(0.125)


@pytest.mark.parametrize("raw", [
    '不是JSON', '{}', '{"crop_1x1":[0.5,0.5,0.6,0.6],"crop_3x4":[0,0,0.5,0.5]}',
    '{"crop_1x1":[0,0,0.2,0.2],"crop_3x4":[0,0,0.5,0.5]}',
    '{"crop_1x1":[0,0,0.5,0.5],"crop_3x4":[0,0,0.5,0.5],"x":true}',
    '{"crop_1x1":[0,0,0.5,0.5]}',
])
def test_parse_plan_rejects_invalid(raw):
    with pytest.raises(cp.CropPlanError):
        cp.parse_plan(raw)


def test_parse_plan_allows_smaller_brand_avoid_zipper_segment_crop():
    raw = ('{"type":"session","session_id":"x"}\n'
           '{"crop_1x1":[0.330,0.272,0.250,0.375],'
           '"crop_3x4":[0.360,0.270,0.190,0.380]}')
    with pytest.raises(cp.CropPlanError):
        cp.parse_plan(raw, aspect=1.5)
    boxes = cp.parse_plan(raw, aspect=1.5,
                          min_area=cp.BRAND_AVOID_MIN_AREA)
    assert boxes["crop_1x1"].w == pytest.approx(0.25)
    assert boxes["crop_3x4"].w == pytest.approx(0.190)


def test_parse_plan_clamps_one_percent_edge_tolerance_and_wash_only_1x1():
    boxes = cp.parse_plan('{"crop_1x1":[-0.005,0,0.5,0.5]}', need_3x4=False)
    assert boxes["crop_1x1"].x == 0.0
    assert "crop_3x4" not in boxes


def test_normalize_box_uses_image_aspect_ratio_for_pixel_ratio():
    # 800×600（aspect=4/3）原图里取 1:1 像素框：归一化 h 必须是 w*aspect
    box = cp.normalize_box([0.25, 0.25, 0.25, 0.25], 1.0, aspect=4 / 3)
    assert box.w == pytest.approx(0.25)
    assert box.h == pytest.approx(0.25 * 4 / 3)
    boxes = cp.parse_plan('{"crop_1x1":[0.1,0.1,0.5,0.5],"crop_3x4":[0.1,0.1,0.5,0.5]}',
                          aspect=4 / 3)
    for ratio, key in ((1.0, "crop_1x1"), (0.75, "crop_3x4")):
        b = boxes[key]
        assert (b.w / b.h) * (4 / 3) == pytest.approx(ratio)


def test_crop_to_returns_target_size_and_uses_pixel_box():
    img = Image.new("RGB", (400, 300), "red")
    out = cp.crop_to(img, cp.CropBox(0.25, 0.25, 0.5, 0.5 / 1.0), (100, 100))
    assert out.size == (100, 100)


def test_crop_to_downscales_large_crop_without_calling_upscaler():
    img = Image.new("RGB", (3000, 3000), "red")
    calls = []

    def fake_up(crop, long_edge):
        calls.append((crop.size, long_edge))
        return crop

    out = cp.crop_to(img, cp.CropBox(0.25, 0.25, 0.5, 0.5), (1200, 1200),
                     upscale_fn=fake_up)
    assert out.size == (1200, 1200)
    assert calls == []


def test_crop_to_upscales_only_the_crop_block_when_smaller_than_target():
    img = Image.new("RGB", (800, 800), "red")
    calls = []

    def fake_up(crop, long_edge):
        calls.append((crop.size, long_edge))
        return crop.resize((long_edge, long_edge), Image.Resampling.LANCZOS)

    out = cp.crop_to(img, cp.CropBox(0, 0, 0.25, 0.25), (1200, 1200),
                     upscale_fn=fake_up)
    assert out.size == (1200, 1200)
    assert calls == [((200, 200), 1200)]


def test_crop_prompt_prioritizes_visual_focus_and_keeps_parts_complete():
    root = Path(__file__).resolve().parents[2]
    text = (root / "assets/prompts/crop_plan.md").read_text(encoding="utf-8")
    for word in ("细节图视觉焦点优先（最高优先级）", "中间的拉链与拉头", "中间拉链及拉头一带",
                 "让拉链处于画面视觉中心", "不得把裁切框放在纯面料平面、侧边袖身、口袋一角",
                 "细节图关键部件必须完整（最高优先级）", "至少约画面 5% 的边距",
                 "不得让裁切框边缘切过、截断或只露出一部分领口/毛领、袖口/毛边",
                 "宁可画面里多留一些背景，也不要截断领口、毛领和袖口"):
        assert word in text, word


def test_crop_prompt_unifies_1x1_and_3x4_framing_and_keeps_subject_clear():
    root = Path(__file__).resolve().parents[2]
    text = (root / "assets/prompts/crop_plan.md").read_text(encoding="utf-8")
    for word in ("1:1 与 3:4 取景位置必须统一（最高优先级）", "同一个视觉焦点与中心点",
                 "不得把其中任一框移到不同部位、背景、空白或边角", "斜向拉链",
                 "主体清晰、画面美观"):
        assert word in text, word


def test_brand_avoid_note_keeps_visual_focus_and_complete_parts():
    note = cp.brand_avoid_note([(0.1, 0.1, 0.1, 0.1)])
    for word in ("构图美观、有视觉焦点", "以细节焦点和关键部件完整为先", "中间的拉链与拉头",
                 "不得为了避开商标把裁切框移到无特征的侧边、角落、纯面料平面或大片空白处",
                 "不得裁断领口/毛领、袖口等关键部件",
                 "只框中间拉链与拉头，避开两侧带商标的纽扣",
                 "让拉链等焦点仍处于画面中心",
                 "必须继续围绕拉链收紧取景，只框住两颗相邻纽扣之间的拉链段与少量两侧面料",
                 "不得放弃拉链改去框选口袋、侧身、袖身或纯面料平面",
                 "1:1 与 3:4 仍必须围绕同一视觉焦点与中心",
                 "同步平移或同步收紧", "不得让其中一个框移到纯面料、空白或边角"):
        assert word in note, word


def test_build_prompt_replaces_placeholders():
    text = cp.build_prompt("{{kind}}|{{image}}|crop_1x1", "主图", "in/a.jpg")
    assert text == "主图|in/a.jpg|crop_1x1"


def test_build_prompt_inserts_brand_avoid_note_only_when_hit():
    template = "{{kind}}|{{brand_avoid}}"
    plain = cp.build_prompt(template, "细节图", "in/a.jpg")
    assert plain == "细节图|"
    text = cp.build_prompt(template, "细节图", "in/a.jpg",
                           brand_boxes=[(0.828, 0.125, 0.076, 0.082)])
    assert "商标避让" in text
    assert "[0.828,0.125,0.076,0.082]" in text
    assert "移动裁切框或收紧取景" in text
    assert "红色矩形框" in text
    assert "构图美观、有视觉焦点" in text
    assert "不得要求擦除" in text
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "assets" / "prompts"
    assert "{{brand_avoid}}" in (root / "crop_plan.md").read_text(encoding="utf-8")


def test_mark_brand_boxes_outlines_avoid_regions_and_ignores_invalid():
    img = Image.new("RGB", (400, 300), (255, 255, 255))
    marked = cp.mark_brand_boxes(
        img, [(0.25, 0.25, 0.5, 0.5), (0.9, 0.9, 0, 0), ("bad",)])
    assert img.getpixel((200, 150)) == (255, 255, 255)
    assert marked.getpixel((200, 150)) == (255, 255, 255)
    assert marked.getpixel((100, 150)) == (255, 0, 0)
    assert marked.getpixel((200, 75)) == (255, 0, 0)
    assert cp.mark_brand_boxes(img, []) is img


def test_box_contains_subject():
    size = (800, 600)
    subject = (200, 150, 600, 450)
    inside = cp.CropBox(0.2, 0.2, 0.6, 0.6)
    assert cp.box_contains_subject(size, inside, subject) is True
    clipped = cp.CropBox(0.2, 0.2, 0.3, 0.6)
    assert cp.box_contains_subject(size, clipped, subject) is False


def test_expand_box_for_subject_covers_subject_with_exact_ratio():
    size = (1000, 800)
    subject = (350, 150, 650, 600)  # 宽 300、高 450 竖长主体
    tiny = cp.CropBox(0.45, 0.45, 0.1, 0.1)
    for ratio in (1.0, 0.75):
        box = cp.expand_box_for_subject(size, tiny, subject, ratio)
        assert box is not None
        assert cp.box_contains_subject(size, box, subject)
        left, top, right, bottom = box.pixel_box(*size)
        assert (right - left) / (bottom - top) == pytest.approx(ratio, abs=0.01)
        assert left >= 0 and top >= 0 and right <= size[0] and bottom <= size[1]


def test_expand_box_for_subject_returns_none_when_source_cannot_fit():
    # 真实案例比例：1881×1254 的宽体衣物宽 1109、高 890，3:4 无法在原图范围内容纳
    size = (1881, 1254)
    subject = (366, 187, 1475, 1077)
    box = cp.CropBox(0.25, 0.1, 0.5, 0.8)
    assert cp.expand_box_for_subject(size, box, subject, 0.75) is None


def test_extend_main_canvas_places_complete_subject_on_transparent_canvas():
    img = Image.new("RGBA", (1000, 600), (0, 0, 0, 0))
    subject = (100, 100, 900, 560)
    img.paste((30, 40, 60, 255), subject)
    out = cp.extend_main_canvas(img, subject, (900, 1200))
    assert out.size == (900, 1200) and out.mode == "RGBA"
    arr = out.getchannel("A")
    bbox = arr.getbbox()
    assert bbox is not None
    left, top, right, bottom = bbox
    assert left > 0 and top > 0 and right < 900 and bottom < 1200
    # 宽体主体按宽度受限，保持原始 800:460 比例完整缩入
    assert right - left == pytest.approx(900 * 0.92, abs=12)
    assert (right - left) / (bottom - top) == pytest.approx(800 / 460, abs=0.05)
    assert out.getpixel((0, 0))[3] == 0
    assert out.getpixel((450, 600))[3] == 255


def test_extend_main_canvas_keeps_touching_edges_and_caps_blank_at_one_third():
    # 主体贴左/右/下边：不补其他方向，顶部空白不超过画幅 1/3，超出时放大并裁贴边侧
    size = (1881, 1254)
    subject = (0, 119, 1881, 1254)
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    img.paste((30, 40, 60, 255), subject)
    out = cp.extend_main_canvas(img, subject, (900, 1200))
    left, top, right, bottom = out.getchannel("A").getbbox()
    assert (left, right, bottom) == (0, 900, 1200)
    assert 395 <= top <= 405
    assert out.getpixel((450, 0))[3] == 0
    assert out.getpixel((450, 1199))[3] == 255


def test_extend_main_canvas_only_pads_non_touching_sides():
    # 仅底部贴边：顶部空白不超过 1/3，底部保持贴边；放大后溢出部分裁掉，不补侧边空白
    img = Image.new("RGBA", (1000, 600), (0, 0, 0, 0))
    subject = (100, 100, 900, 600)
    img.paste((30, 40, 60, 255), subject)
    out = cp.extend_main_canvas(img, subject, (900, 1200))
    left, top, right, bottom = out.getchannel("A").getbbox()
    assert bottom == 1200 and 395 <= top <= 405
    assert (left, right) == (0, 900)


def test_extend_main_canvas_fills_canvas_when_all_edges_touch():
    # 四边贴边且比例不同：无法无损完整容纳，铺满裁切而不额外补空白
    img = Image.new("RGBA", (1000, 600), (30, 40, 60, 255))
    out = cp.extend_main_canvas(img, (0, 0, 1000, 600), (900, 1200))
    assert out.getchannel("A").getbbox() == (0, 0, 900, 1200)


def test_parse_plan_skips_cli_session_metadata_before_crop_json():
    """豆包 CLI 会在正文前输出 session 元数据行，必须跳到真正的裁切 JSON。"""
    raw = ('{"type":"session","session_id":"38461813241403906"}\n'
           '```json\n' + RAW + '\n```\n')
    boxes = cp.parse_plan(raw)
    assert boxes["crop_1x1"].w == pytest.approx(0.5)
    assert boxes["crop_3x4"].w == pytest.approx(0.5)


def test_parse_plan_ignores_cli_metadata_inside_crop_json():
    raw = ('{"type":"session","session_id":"123","status":"ok",'
           '"crop_1x1":[0.1,0.1,0.5,0.5],"crop_3x4":[0.1,0.1,0.5,0.5]}')
    boxes = cp.parse_plan(raw)
    assert boxes["crop_1x1"].w == pytest.approx(0.5)
    assert boxes["crop_1x1"].h == pytest.approx(0.5)


def test_fit_box_covering_req_crops_touching_side_but_keeps_non_touching_edges():
    # 模拟 _DSC0199：左/上贴边，右/下未贴边；方形框覆盖右边与底部，左侧允许裁掉
    size = (4096, 2731)
    req = (0.0, 0.0, 3740.0, 2532.0)
    box = cp.fit_box_covering_req(size, req, 1.0, (True, True, False, False))
    assert box is not None
    l, t, r, b = box.pixel_box(*size)
    assert (r - l) == pytest.approx(b - t, abs=1)
    assert r >= 3740 - 1 and b >= 2532 - 1
    assert l > 0  # 左侧原本贴边，放大取景时允许继续裁掉，不留空白


def test_fit_box_covering_req_returns_none_when_non_touching_sides_cannot_fit():
    box = cp.fit_box_covering_req(
        (1000, 600), (100.0, 100.0, 900.0, 500.0), 0.75,
        (False, False, False, False))
    assert box is None


def test_grow_box_to_fit_keeps_center_and_reaches_target_pixels():
    small = cp.CropBox(0.45, 0.45, 0.1, 0.1)
    out = cp.grow_box_to_fit(small, (4096, 2731), 1.0, 1200, 1200)
    l, t, r, b = out.pixel_box(4096, 2731)
    assert r - l >= 1200 and b - t >= 1199
    assert r - l == pytest.approx(b - t, abs=1)
    assert (l + r) / 2 == pytest.approx((0.45 + 0.05) * 4096, abs=1.5)
    assert (t + b) / 2 == pytest.approx((0.45 + 0.05) * 2731, abs=1.5)


def test_extend_main_canvas_gradient_background_keeps_natural_tone_transition():
    import numpy as np

    width, height = 1000, 600
    arr = np.zeros((height, width, 3), dtype=np.uint8)
    for y in range(height):
        tone = int(round(225 + 20 * y / (height - 1)))
        arr[y, :, :] = tone
    arr[60:, :, :] = 40
    img = Image.fromarray(arr, "RGB")
    out = cp.extend_main_canvas(img, (0, 60, 1000, 600), (900, 1200),
                                background=(239, 239, 239))
    top = out.getpixel((450, 5))[:3]
    mid = out.getpixel((450, 300))[:3]
    assert all(220 <= v <= 255 for v in top)
    # 扩展出的空白不是一刀切的纯色条，具有与桌面一致的连续明暗渐变
    assert abs(top[0] - mid[0]) >= 3


def test_extend_main_canvas_blank_area_never_exceeds_one_third():
    img = Image.new("RGB", (1000, 600), (239, 239, 239))
    img.paste((30, 60, 200), (0, 60, 1000, 600))
    out = cp.extend_main_canvas(img, (0, 60, 1000, 600), (900, 1200),
                                background=(239, 239, 239))
    import numpy as np
    a = np.asarray(out)
    fg = np.abs(a[:, :, :3].astype(int) - np.array([239, 239, 239])).max(axis=2) > 12
    blank_ratio = 1.0 - float(fg.mean())
    assert blank_ratio <= cp.MAX_BLANK_RATIO + 0.01


def test_maximize_box_keeps_center_and_uses_max_ratio_area():
    box = cp.CropBox(0.45, 0.3, 0.2, 0.2)
    out = cp.maximize_box(box, (4096, 2731), 1.0)
    l, t, r, b = out.pixel_box(4096, 2731)
    assert r - l == pytest.approx(b - t, abs=1)
    assert (r - l) == pytest.approx(2731, abs=2)
    assert (l + r) / 2 == pytest.approx((0.45 + 0.1) * 4096, abs=2)
    tall = cp.maximize_box(box, (4096, 2731), 0.75)
    assert tall.h == pytest.approx(1.0, abs=1e-6)
    assert tall.w * 4096 / (tall.h * 2731) == pytest.approx(0.75, abs=1e-3)


def test_key_band_box_returns_top_part_span_only_when_sides_have_background():
    img = Image.new("RGB", (1000, 600), (239, 239, 239))
    from PIL import ImageDraw
    draw = ImageDraw.Draw(img)
    draw.rectangle((250, 40, 749, 299), fill=(30, 60, 200))
    draw.rectangle((0, 300, 999, 599), fill=(30, 60, 200))
    key = cp.key_band_box(img, (0, 40, 1000, 600), (239, 239, 239), 0.45)
    assert key == (250, 40, 750, 600)
    # 顶部带一直贴到左右边缘时没有可扩展空间，返回 None
    full = Image.new("RGB", (1000, 600), (239, 239, 239))
    ImageDraw.Draw(full).rectangle((0, 40, 999, 599), fill=(30, 60, 200))
    assert cp.key_band_box(full, (0, 40, 1000, 600), (239, 239, 239), 0.45) is None
    # 顶部带与主体同宽的矩形主体不是帽檐/领口，不触发关键带保护
    rect = Image.new("RGB", (1000, 600), (239, 239, 239))
    ImageDraw.Draw(rect).rectangle((100, 70, 899, 529), fill=(30, 60, 200))
    assert cp.key_band_box(rect, (100, 70, 900, 530), (239, 239, 239), 0.25) is None


def test_extend_for_required_keeps_key_complete_and_extends_upward_smoothly():
    import numpy as np
    from PIL import ImageDraw
    width, height = 1000, 600
    arr = np.zeros((height, width, 3), dtype=np.uint8)
    for y in range(height):
        tone = int(round(225 + 20 * y / (height - 1)))
        arr[y, :, :] = tone
    img = Image.fromarray(arr, "RGB")
    draw = ImageDraw.Draw(img)
    draw.rectangle((250, 40, 749, 599), fill=(30, 60, 200))
    required = (250, 40, 750, 600)
    out = cp.extend_for_required(img, required, (900, 1200),
                                 margin=0.03, background=(239, 239, 239))
    assert out.size == (900, 1200)
    rgb = out.convert("RGB")
    # 帽檐/领口完整出现在画面内，左右边缘离画布边界有留白
    row = [rgb.getpixel((x, 400))[0] for x in range(900)]
    xs = [x for x, v in enumerate(row) if v < 120]
    assert xs and xs[0] >= 15 and xs[-1] <= 885
    # 向上扩展的空白与原图背景同为渐变衔接，不是突兀纯色条
    top = rgb.getpixel((450, 5))
    lower = rgb.getpixel((450, 150))
    assert all(215 <= v <= 255 for v in top)
    assert abs(top[0] - lower[0]) >= 1
    # 底部贴原图底边保持贴底
    assert rgb.getpixel((450, 1199))[0] < 120


def test_extend_for_required_transparent_canvas_pads_transparent():
    from PIL import ImageDraw
    img = Image.new("RGBA", (1000, 600), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rectangle((250, 40, 749, 599), fill=(30, 60, 200, 255))
    out = cp.extend_for_required(img, (250, 40, 750, 600), (900, 1200),
                                 margin=0.03, background=None)
    assert out.size == (900, 1200)
    assert out.getpixel((10, 10))[3] == 0
    assert out.getpixel((450, 1190))[3] == 255


def test_parse_crop_check_reads_ok_issues_and_fix_boxes():
    raw = ('{"ok": false, "issues": ["袖口被裁切"],'
           ' "fix_1x1": [0.0, 0.0, 0.75, 1.0],'
           ' "fix_3x4": [0.0, 0.0, 0.5, 0.666667]}')
    ok, issues, fixes = cp.parse_crop_check(raw, aspect=800 / 600)
    assert ok is False and issues == ["袖口被裁切"]
    assert set(fixes) == {cp.CROP_1X1, cp.CROP_3X4}
    sq, tall = fixes[cp.CROP_1X1], fixes[cp.CROP_3X4]
    assert sq.w * 800 / (sq.h * 600) == pytest.approx(1.0, abs=1e-3)
    assert tall.w * 800 / (tall.h * 600) == pytest.approx(0.75, abs=1e-3)
    ok2, issues2, fixes2 = cp.parse_crop_check(
        '日志\n{"ok": true, "issues": [], "fix_1x1": "bad"}')
    assert ok2 is True and issues2 == [] and fixes2 == {}
    with pytest.raises(cp.CropPlanError):
        cp.parse_crop_check('{"issues": []}')


def test_crop_check_prompt_and_rule_assertions():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "assets/prompts"
    prompt = (root / "crop_check.md").read_text(encoding="utf-8")
    for word in ("裁切质检", "{{source}}", "{{preview_1x1}}", "{{preview_3x4}}",
                 "袖口", "帽檐", "领口", "缺角", "过度放大", "fix_1x1", "fix_3x4",
                 "完全退出画面"):
        assert word in prompt, word
    plan = (root / "crop_plan.md").read_text(encoding="utf-8")
    for word in ("尽量多保留原图内容", "避免过度放大", "不要出现缺角",
                 "向上方空白处适当扩大画幅", "关键部件完整优先", "不扩画幅"):
        assert word in plan, word


def test_snap_box_to_key_moves_partially_cut_cuff_into_frame():
    size = (1000, 667)
    key = (170, 475, 400, 633)
    box = cp.CropBox(0.36, 0.475, 0.35, 0.525)
    snapped = cp.snap_box_to_key(size, box, key)
    l, t, r, b = snapped.pixel_box(*size)
    assert l <= key[0] + 0.5 and r >= key[2] - 0.5
    assert t <= key[1] + 0.5 and b >= key[3] - 0.5
    # 框与关键带不相交时保持原取景
    other = cp.CropBox(0.6, 0.0, 0.3, 0.3)
    assert cp.snap_box_to_key(size, other, key) == other


def test_fit_box_to_ratio_keeping_key_expands_away_from_key_edge():
    # 3:4 满高框（2048×2731）在略宽的 3:4 内容区比例下外扩，袖口贴左边时向右扩
    size = (4096, 2731)
    key = (685, 1944, 2178, 2592)
    box = cp.CropBox(685 / 4096, 0.0, 2048 / 4096, 1.0)
    ratio = 900 / 1180
    out = cp.fit_box_to_ratio_keeping_key(size, box, key, ratio)
    l, t, r, b = out.pixel_box(*size)
    assert l == pytest.approx(685, abs=1)
    assert r == pytest.approx(685 + 2731 * ratio, abs=1.5)
    assert t == pytest.approx(0, abs=1) and b == pytest.approx(2731, abs=1)
    # 框未完整包含关键带时不改动
    partial = cp.CropBox(1365 / 4096, 0.0, 0.5, 1.0)
    assert cp.fit_box_to_ratio_keeping_key(size, partial, key, ratio) == partial
