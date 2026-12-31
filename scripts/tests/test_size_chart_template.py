"""尺码图 PSD 模板内嵌化：字段/字体/间距、动态尺码与整体居中留白。"""

import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from pipeline import size_chart
from pipeline.rules import load_rule

ROOT = Path(__file__).resolve().parents[2]
RULE = load_rule("size", ROOT / "assets" / "rules")


def _table(sizes=("S", "M", "L")):
    values = list(range(61, 61 + len(sizes)))
    return size_chart.SizeTable(
        sku="W26607",
        sizes=list(sizes),
        rows=[
            size_chart.SizeRow("衣长", "衣长", values),
            size_chart.SizeRow("胸围", "胸围", [80 + i * 4 for i in range(len(sizes))]),
            size_chart.SizeRow("肩宽", "肩宽", [35 + i for i in range(len(sizes))]),
            size_chart.SizeRow("袖长", "袖长", [14.5 + i * 0.5 for i in range(len(sizes))]),
        ],
        trial_size="S",
        confidence=1.0,
    )


def _bbox(img: Image.Image, threshold: int = 245):
    rgb = np.asarray(img.convert("RGB"))
    mask = rgb.min(axis=2) < threshold
    ys, xs = np.where(mask)
    assert len(xs), "画面不应为空白"
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def test_embedded_template_is_small_and_complete():
    data = json.dumps(size_chart.TEMPLATE, ensure_ascii=False)
    assert len(data.encode("utf-8")) < 3400
    assert "psd" not in data.lower()
    texts = size_chart.TEMPLATE["texts"]
    assert texts["title_latin"] == "MODEL"
    assert texts["title_cn"] == "模特信息"
    assert texts["select_title"] == "【选择尺码】"
    assert texts["note"] == "(温馨提示:平铺测量尺寸数据可能存在1-3cm的误差,敬请谅解~)"
    assert texts["info_line1"] == (
        "身高: {height}cm   体重: {weight}kg   胸围: {bust}cm    臀围: {hip}cm")
    assert texts["info_line2"] == "腰围: {waist}cm    本款试穿: {trial}码"
    assert size_chart.TEMPLATE["colors"]["title"] == "#080500"
    assert size_chart.TEMPLATE["colors"]["note"] == "#1B1B1B"
    assert RULE["note"] == texts["note"]
    assert RULE["colors"]["note"] == "#1B1B1B"


def test_fonts_match_customer_psd_title_times_regular_and_note_puhuiti_light():
    """客户 PSD：MODEL 是 Times 常规体（非粗体），备注是阿里巴巴普惠体 Light 带字距。"""
    layout = size_chart.TEMPLATE["layout"]
    title = next(e for e in layout["elements"] if e["field"] == "title_latin")
    assert title["font"] == "latin"
    assert size_chart.TEMPLATE["fonts"]["latin"][0] == "C:/Windows/Fonts/times.ttf"
    assert RULE["fonts"]["latin"][0] == "C:/Windows/Fonts/times.ttf"
    assert layout["note"]["font"] == "chinese_light"
    assert layout["note"]["tracking"] == 1.5
    builtin = next(c for c in RULE["fonts"]["chinese_light"] if c.startswith("builtin:"))
    assert size_chart.TEMPLATE["fonts"]["chinese_light"][0] == builtin
    font_path = size_chart.BUILTIN_FONTS[builtin.split(":", 1)[1]]
    assert font_path.is_file() and font_path.stat().st_size < 30_000

    note = RULE["note"]
    chosen = size_chart._font(RULE["fonts"]["chinese_light"], 21.75, note)
    assert Path(chosen.path) == font_path
    # 备注改成内置子集缺少的字时回退到系统字体，不出现缺字方框
    fallback = size_chart._font(RULE["fonts"]["chinese_light"], 21.75, "自定义文案")
    assert Path(fallback.path) != font_path


def test_render_matches_psd_centering_and_spacing(tmp_path):
    outputs = size_chart.render(_table(), RULE, tmp_path)
    assert [p.name for p in outputs] == ["尺码图.jpg", "尺码图_方图.jpg"]

    # 方图 1000x1000 接近 PSD 版式：左右 64px 表格边距、内容上下居中
    square = Image.open(outputs[1])
    assert square.size == (1000, 1000)
    x0, y0, x1, y1 = _bbox(square)
    assert abs((x0) - (1000 - x1)) <= 1
    assert abs(y0 - (1000 - y1)) <= 1
    assert 60 <= x0 <= 67
    assert 118 <= y0 <= 124
    assert 875 <= y1 <= 882

    # 长图 750x1000 为同一版式等比 0.75 后垂直居中
    tall = Image.open(outputs[0])
    assert tall.size == (750, 1000)
    tx0, ty0, tx1, ty1 = _bbox(tall)
    assert abs(tx0 - (750 - tx1)) <= 1
    assert abs(ty0 - (1000 - ty1)) <= 1
    assert 44 <= tx0 <= 50
    assert 212 <= ty0 <= 219
    assert 781 <= ty1 <= 788


def test_dynamic_sizes_keep_spacing_fonts_and_centering(tmp_path):
    three = size_chart._render(_table(("S", "M", "L")), RULE, 1000, 1000)
    four = size_chart._render(_table(("XS", "S", "M", "L")), RULE, 1000, 1000)
    b3 = _bbox(three)
    b4 = _bbox(four)
    # 多一个尺码：内容只增加一个固定行高（约 69.6px），整体仍上下左右居中
    row_delta = (b4[3] - b4[1]) - (b3[3] - b3[1])
    assert 67 <= row_delta <= 72
    assert abs(b4[0] - (1000 - b4[2])) <= 1
    assert abs(b4[1] - (1000 - b4[3])) <= 1

    # 长图同样支持动态尺码，行高按 0.75 等比
    tall3 = size_chart._render(_table(("S", "M", "L")), RULE, 750, 1000)
    tall4 = size_chart._render(_table(("XS", "S", "M", "L")), RULE, 750, 1000)
    t3, t4 = _bbox(tall3), _bbox(tall4)
    tall_delta = (t4[3] - t4[1]) - (t3[3] - t3[1])
    assert 50 <= tall_delta <= 54
    assert abs(t4[0] - (750 - t4[2])) <= 1
    assert abs(t4[1] - (1000 - t4[3])) <= 1


def test_render_uses_psd_colors_and_weight_column():
    img = size_chart._render(_table(("S", "M", "L")), RULE, 1000, 1000)
    a = np.asarray(img)
    flat = a.reshape(-1, 3)
    assert ((flat == [0, 0, 0]).all(axis=1)).sum() > 20000  # 黑色表头
    assert ((flat == [242, 242, 242]).all(axis=1)).sum() > 20000  # 灰底隔行
    assert ((flat == [255, 255, 255]).all(axis=1)).sum() > 400000
    # 标题色 #080500（PSD 标题与选择尺码）
    assert ((flat == [8, 5, 0]).all(axis=1)).sum() > 2000
    # 备注色 #1B1B1B
    assert ((flat == [27, 27, 27]).all(axis=1)).sum() > 20


def test_render_handles_two_to_six_sizes_without_overflow():
    for sizes in (["S", "M"], ["XS", "S", "M", "L"], ["XS", "S", "M", "L", "XL", "XXL"]):
        img = size_chart._render(_table(sizes), RULE, 1000, 1000)
        assert img.size == (1000, 1000)
        x0, y0, x1, y1 = _bbox(img)
        assert abs(x0 - (1000 - x1)) <= 1
        assert abs(y0 - (1000 - y1)) <= 1
        assert y0 > 0 and y1 < 1000


def test_size_cache_signature_includes_embedded_template(tmp_path):
    from types import SimpleNamespace
    from pipeline.orchestrator import Orchestrator
    from pipeline.select import Selection

    product = tmp_path / "p1"
    product.mkdir()
    Image.new("RGB", (20, 20), (1, 2, 3)).save(product / "size.png")
    orch = Orchestrator(SimpleNamespace(input_dir="", fonts=None), None, None, rules_fp="r1")
    selection = Selection("m.png", [], purposes={"size.png": "model_size"})
    before = orch._size_signature(product, selection)
    table = size_chart.TEMPLATE["layout"]["table"]
    table["width"] = 871
    try:
        after = orch._size_signature(product, selection)
    finally:
        table["width"] = 872
    assert before != after


def test_model_name_is_italic_and_pill_edge_is_antialiased(tmp_path):
    layout = size_chart.TEMPLATE["layout"]
    model = next(e for e in layout["elements"] if e["field"] == "model_name")
    assert model.get("italic") is True
    img = size_chart._render(_table(("S", "M", "L")), RULE, 1000, 1000)
    arr = np.asarray(img)
    # 定位上半部黑色椭圆徽标（表头在下方），检查其边界存在平滑灰度过渡
    dark = (arr[:500, :, :].max(axis=2) < 40)
    ys, xs = np.where(dark)
    assert len(xs) > 1000
    # 椭圆顶部弧线附近扫描：存在抗锯齿中间灰度而非纯黑/纯白二值台阶
    top = ys.min()
    region = arr[max(0, top - 2):top + 6, 420:580]
    gray = ((region.min(axis=2) > 30) & (region.max(axis=2) < 225))
    assert int(gray.sum()) >= 12


def test_shear_mask_leans_top_to_the_right():
    mask = np.zeros((100, 60), dtype=np.uint8)
    mask[20:80, 25:35] = 255
    out = size_chart._shear_mask(mask, 0.22)
    top_x = np.where(out[20:35].max(axis=0) > 0)[0].mean()
    bottom_x = np.where(out[65:80].max(axis=0) > 0)[0].mean()
    assert top_x > bottom_x + 5
