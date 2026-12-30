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


def test_extend_main_canvas_keeps_touching_edges_without_extra_blank():
    # 现实案例：主体贴左/右/下边，仅顶部有空白；扩 3:4 只补顶部，不补其他方向
    size = (1881, 1254)
    subject = (0, 119, 1881, 1254)
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    img.paste((30, 40, 60, 255), subject)
    out = cp.extend_main_canvas(img, subject, (900, 1200))
    left, top, right, bottom = out.getchannel("A").getbbox()
    assert (left, right, bottom) == (0, 900, 1200)
    assert top > 0
    assert (right - left) / (bottom - top) == pytest.approx(
        1881 / 1135, abs=0.05)
    assert out.getpixel((450, 0))[3] == 0
    assert out.getpixel((450, 1199))[3] == 255


def test_extend_main_canvas_only_pads_non_touching_sides():
    # 仅底部贴边：左右按常规留白、顶部仍保留，底部保持贴边
    img = Image.new("RGBA", (1000, 600), (0, 0, 0, 0))
    subject = (100, 100, 900, 600)
    img.paste((30, 40, 60, 255), subject)
    out = cp.extend_main_canvas(img, subject, (900, 1200))
    left, top, right, bottom = out.getchannel("A").getbbox()
    assert bottom == 1200 and top > 0
    assert left > 0 and right < 900
    assert (right - left) / (bottom - top) == pytest.approx(
        800 / 500, abs=0.05)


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
